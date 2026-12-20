import hashlib
import json
from dataclasses import dataclass
from datetime import date, timezone

from psycopg.types.json import Jsonb

from app.core.config import v2_enabled
from app.db.pool import tenant_tx
from app.services.golden_records import lock_tenant, rebuild
from app.services.schema_v2 import from_v2
from app.services.validation import claim_error, member_error, parse_timestamp, v2_error


class InvalidFile(Exception):
    pass


@dataclass
class MemberPage:
    schema_version: str
    records: list
    exported_on: date


def content_hash(value) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def import_members(pool, tenant_id: int, file_name: str, raw: bytes) -> dict:
    def save(conn, import_id):
        return save_members(conn, tenant_id, import_id, parse_member_page(raw))

    return run_import(pool, tenant_id, "members", file_name, raw, save)


def import_claims(pool, tenant_id: int, file_name: str, raw: bytes) -> dict:
    def save(conn, import_id):
        return save_claims(conn, tenant_id, import_id, get_list(parse_json(raw), "data"))

    return run_import(pool, tenant_id, "claims", file_name, raw, save)


def run_import(pool, tenant_id: int, kind: str, file_name: str, raw: bytes, save) -> dict:
    """Save a file and update golden records in one transaction, or keep nothing."""
    import_id = start_import(pool, tenant_id, kind, file_name, raw)
    try:
        with tenant_tx(pool, tenant_id) as conn:
            lock_tenant(conn, tenant_id)
            counts = save(conn, import_id)
            rebuild(conn, tenant_id)
            conn.execute(
                "UPDATE file_imports SET status = 'succeeded', counts = %s, finished_at = now()"
                " WHERE id = %s",
                (Jsonb(counts), import_id),
            )
    except Exception as exc:
        fail_import(pool, tenant_id, import_id, type(exc).__name__)
        raise
    return {"id": import_id, "file_name": file_name, "status": "succeeded", "counts": counts}


def start_import(pool, tenant_id: int, kind: str, file_name: str, raw: bytes) -> int:
    with tenant_tx(pool, tenant_id) as conn:
        return conn.execute(
            "INSERT INTO file_imports (tenant_id, kind, file_name, file_hash, status)"
            " VALUES (%s, %s, %s, %s, 'running') RETURNING id",
            (tenant_id, kind, file_name, hashlib.sha256(raw).hexdigest()),
        ).fetchone()[0]


def fail_import(pool, tenant_id: int, import_id: int, error: str):
    with tenant_tx(pool, tenant_id) as conn:
        conn.execute(
            "UPDATE file_imports SET status = 'failed', error = %s, finished_at = now()"
            " WHERE id = %s",
            (error, import_id),
        )


def parse_json(raw: bytes) -> dict:
    try:
        page = json.loads(raw)
    except ValueError as exc:
        raise InvalidFile("not valid JSON") from exc
    if not isinstance(page, dict):
        raise InvalidFile("expected an object")
    return page


def get_list(page: dict, key: str) -> list:
    if not isinstance(page.get(key), list):
        raise InvalidFile(f"expected an object with a {key} list")
    return page[key]


def parse_member_page(raw: bytes) -> MemberPage:
    """v1 files carry no schema_version."""
    page = parse_json(raw)
    version = page.get("schema_version")
    if version is None:
        records = get_list(page, "data")
        try:
            return MemberPage("v1", records, date.fromisoformat(page.get("snapshot_date")))
        except (TypeError, ValueError) as exc:
            raise InvalidFile("missing or invalid snapshot_date") from exc
    if version != "2.0":
        raise InvalidFile("unsupported schema_version")
    if not v2_enabled():
        raise InvalidFile("schema v2 is switched off")
    records = get_list(page, "records")
    try:
        return MemberPage("v2", records, parse_timestamp(page.get("generated_at")).date())
    except (TypeError, ValueError) as exc:
        raise InvalidFile("missing or invalid generated_at") from exc


def read_member(page: MemberPage, record) -> tuple:
    """Returns (error, event_at, snapshot_date, content_hash) for one record."""
    if page.schema_version == "v2":
        member = from_v2(record)
        error = member_error(member, page.exported_on) or v2_error(member, page.exported_on)
        if error:
            return error, None, None, None
        updated_at = parse_timestamp(member["source_updated_at"])
        # A delta file can carry old records, so each one is dated by its own timestamp.
        updated_on = updated_at.astimezone(timezone.utc).date()
        return None, updated_at, updated_on, content_hash(["v2", record])

    error = member_error(record, page.exported_on)
    if error:
        return error, None, None, None
    last_contact = record.get("last_contact_at")
    event_at = parse_timestamp(last_contact) if last_contact else None
    # The snapshot date is part of the version, so a member who changes
    # and later changes back still gets a new row.
    version_hash = content_hash([page.exported_on.isoformat(), record])
    return None, event_at, page.exported_on, version_hash


def save_members(conn, tenant_id, import_id, page: MemberPage) -> dict:
    counts = {"received": len(page.records), "new": 0, "duplicate": 0, "rejected": 0}
    for record in page.records:
        reason, event_at, snapshot_date, version_hash = read_member(page, record)
        if reason:
            reject(conn, tenant_id, import_id, "members", reason, record)
            counts["rejected"] += 1
            continue

        inserted = conn.execute(
            "INSERT INTO source_records (tenant_id, file_import_id, mbr_id, content_hash,"
            " schema_version, record_data, event_at, snapshot_date)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (tenant_id, mbr_id, content_hash) DO NOTHING",
            (
                tenant_id,
                import_id,
                record["member_id" if page.schema_version == "v2" else "mbr_id"],
                version_hash,
                page.schema_version,
                Jsonb(record),
                event_at,
                snapshot_date,
            ),
        ).rowcount
        counts["new" if inserted else "duplicate"] += 1
    return counts


def save_claims(conn, tenant_id, import_id, records) -> dict:
    counts = {"received": len(records), "new": 0, "duplicate": 0, "rejected": 0}
    for record in records:
        reason = claim_error(record)
        if reason:
            reject(conn, tenant_id, import_id, "claims", reason, record)
            counts["rejected"] += 1
            continue

        # The feed has no claim ID, so the whole claim is its identity.
        inserted = conn.execute(
            "INSERT INTO claims (tenant_id, file_import_id, mbr_id, care_type, service_date,"
            " received_date, note, content_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (tenant_id, content_hash) DO NOTHING",
            (
                tenant_id,
                import_id,
                record["mbr_id"],
                record["code"],
                record["service_date"],
                record["received_date"],
                record.get("note"),
                content_hash(record),
            ),
        ).rowcount
        counts["new" if inserted else "duplicate"] += 1
    return counts


def reject(conn, tenant_id, import_id, kind, reason, record):
    conn.execute(
        "INSERT INTO rejected_records (tenant_id, file_import_id, kind, content_hash,"
        " reason, record_data) VALUES (%s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (tenant_id, kind, content_hash) DO NOTHING",
        (tenant_id, import_id, kind, content_hash(record), reason, Jsonb(record)),
    )
