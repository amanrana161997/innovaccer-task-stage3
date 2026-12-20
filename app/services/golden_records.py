"""Builds one golden record per person from the stored source records."""
from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.core.config import v2_enabled
from app.services.matching import (
    MatchFields,
    find_unclear_pairs,
    group_records,
    normalize_name,
    normalize_phone,
)
from app.services.schema_v2 import from_v2

COLUMNS = (
    "first_name",
    "last_name",
    "sex",
    "birth_year",
    "phone",
    "preferred_language",
    "care_manager",
    "risk_level",
    "last_contact_at",
    "last_contact_outcome",
    "outreach_consent",
    "enrollment_status",
    "hold_reason",
)
# Most restrictive first.
CONSENT_ORDER = ("revoked", "unknown", "granted")
HOLD_REASON = "v1 and v2 details do not match; confirm identity before calling"
NEVER = datetime.min.replace(tzinfo=timezone.utc)


@dataclass
class Claim:
    id: int
    mbr_id: str
    care_type: str
    service_date: date
    received_date: date
    content_hash: str


@dataclass
class Outcome:
    id: int
    mbr_id: str
    outcome: str
    contacted_at: datetime


@dataclass
class SourceRecord:
    id: int
    mbr_id: str
    data: dict
    event_at: datetime | None
    snapshot_date: date
    schema_version: str
    match: MatchFields

    @property
    def recency(self):
        return (self.event_at or NEVER, self.snapshot_date)


def lock_tenant(conn, tenant_id: int):
    """One import or review decision at a time per tenant."""
    conn.execute("SELECT pg_advisory_xact_lock(727002, %s::int)", (tenant_id,))


def rebuild(conn, tenant_id: int):
    """Recompute golden records and write only what changed.

    Working from all source records, not just the latest file, keeps the result
    the same whatever order files arrive in.
    """
    versions = load_versions(conn, tenant_id)
    current = {mbr_id: max(v, key=version_order) for mbr_id, v in versions.items()}
    claims = load_closing_claims(conn, tenant_id)
    outcomes = load_outcomes(conn, tenant_id)
    v2_limits = load_v2_limits(conn, tenant_id)
    same, different = load_decisions(conn, tenant_id)
    fields = [r.match for r in current.values()]
    groups = group_records(fields, same, different)

    golden = {}
    gaps = {}
    for group in groups:
        golden[group[0]] = merge_fields(group, current, versions, outcomes, v2_limits)
        gaps[group[0]] = merge_gaps(group, current, versions, claims)

    save_history(conn, tenant_id, groups, same, different)
    golden_ids = save_golden_records(conn, tenant_id, golden)
    save_member_ids(conn, tenant_id, groups, golden_ids)
    delete_stale_golden_records(conn, tenant_id, golden)
    save_gaps(conn, tenant_id, gaps, golden_ids)
    save_reviews(conn, tenant_id, find_unclear_pairs(fields, groups))


def refresh_contact(conn, tenant_id: int, golden_id: int):
    """Update one person after a call, without rebuilding the whole tenant."""
    group = [
        mbr_id
        for (mbr_id,) in conn.execute(
            "SELECT mbr_id FROM member_ids WHERE tenant_id = %s AND golden_record_id = %s"
            " ORDER BY mbr_id",
            (tenant_id, golden_id),
        )
    ]
    versions = load_versions(conn, tenant_id, group)
    current = {mbr_id: max(v, key=version_order) for mbr_id, v in versions.items()}
    outcomes = load_outcomes(conn, tenant_id, group)
    v2_limits = load_v2_limits(conn, tenant_id)
    values = merge_fields(group, current, versions, outcomes, v2_limits)
    update_golden_record(conn, tenant_id, golden_id, values)


def version_order(record: SourceRecord):
    """Versions of one member ID. If the dates tie, the one received last wins."""
    return (*record.recency, record.id)


def load_versions(conn, tenant_id, mbr_ids=None) -> dict[str, list[SourceRecord]]:
    versions = {}
    for row in conn.execute(
        "SELECT id, mbr_id, record_data, event_at, snapshot_date, schema_version"
        " FROM source_records WHERE tenant_id = %s"
        " AND (%s::text[] IS NULL OR mbr_id = ANY(%s))"
        " AND (%s OR schema_version = 'v1') ORDER BY mbr_id",
        (tenant_id, mbr_ids, mbr_ids, v2_enabled()),
    ):
        record_id, mbr_id, data, event_at, snapshot_date, schema_version = row
        if schema_version == "v2":
            data = from_v2(data)
        match = MatchFields(
            mbr_id=mbr_id,
            first_name=data.get("first_name") or "",
            last_name=normalize_name(data["last_name"]),
            birth_year=data["birth_year"],
            phone=normalize_phone(data.get("phone")),
        )
        versions.setdefault(mbr_id, []).append(
            SourceRecord(record_id, mbr_id, data, event_at, snapshot_date, schema_version, match)
        )
    return versions


def load_v2_limits(conn, tenant_id) -> dict[str, dict]:
    """With v2 switched off, its consent and deaths still decide who must not be called."""
    if v2_enabled():
        return {}
    return {
        mbr_id: from_v2(data)
        for mbr_id, data in conn.execute(
            "SELECT DISTINCT ON (mbr_id) mbr_id, record_data FROM source_records"
            " WHERE tenant_id = %s AND schema_version = 'v2'"
            " ORDER BY mbr_id, event_at DESC, id DESC",
            (tenant_id,),
        )
    }


def load_closing_claims(conn, tenant_id) -> dict[str, list[Claim]]:
    claims = {}
    for row in conn.execute(
        "SELECT id, mbr_id, care_type, service_date, received_date, content_hash FROM claims"
        " WHERE tenant_id = %s AND note = 'closes_gap'",
        (tenant_id,),
    ):
        claim = Claim(*row)
        claims.setdefault(claim.mbr_id, []).append(claim)
    return claims


def load_outcomes(conn, tenant_id, mbr_ids=None) -> dict[str, list[Outcome]]:
    outcomes = {}
    for row in conn.execute(
        "SELECT id, mbr_id, outcome, contacted_at FROM outreach_outcomes"
        " WHERE tenant_id = %s AND (%s::text[] IS NULL OR mbr_id = ANY(%s))",
        (tenant_id, mbr_ids, mbr_ids),
    ):
        outcome = Outcome(*row)
        outcomes.setdefault(outcome.mbr_id, []).append(outcome)
    return outcomes


def load_decisions(conn, tenant_id) -> tuple[set, set]:
    same, different = set(), set()
    for a, b, status in conn.execute(
        "SELECT mbr_id_a, mbr_id_b, status FROM merge_reviews"
        " WHERE tenant_id = %s AND status <> 'pending'",
        (tenant_id,),
    ):
        (same if status == "same_person" else different).add((a, b))
    return same, different


def pick_winner(group, current) -> SourceRecord:
    """Latest event time wins, then newest snapshot, then active, then lowest ID."""
    latest = max(current[m].recency for m in group)
    tied = [current[m] for m in group if current[m].recency == latest]
    return min(tied, key=lambda r: (r.data["enrollment_status"] != "active", r.mbr_id))


def merge_fields(group, current, versions, outcomes, v2_limits) -> tuple:
    winner = pick_winner(group, current)
    values = {column: winner.data.get(column) for column in COLUMNS}
    values["phone"] = winner.match.phone

    # v2 has no contact history or sex, and its event time is not a call.
    history = latest_v1(group, versions) if winner.schema_version == "v2" else winner
    values["sex"] = history.data.get("sex") if history else None
    values["last_contact_at"] = history.event_at if history else None
    values["last_contact_outcome"] = history.data.get("last_contact_outcome") if history else None

    calls = sorted(
        (o for m in group for o in outcomes.get(m, [])), key=lambda o: (o.contacted_at, o.id)
    )
    if calls and calls[-1].contacted_at >= (values["last_contact_at"] or NEVER):
        values["last_contact_at"] = calls[-1].contacted_at
        values["last_contact_outcome"] = calls[-1].outcome

    # The strictest consent and a death apply to the person, whichever record is newer.
    latest = [r.data for m in group for r in latest_per_format(versions[m])]
    latest += [v2_limits[m] for m in group if m in v2_limits]
    values["outreach_consent"] = min(
        (d["outreach_consent"] for d in latest), key=CONSENT_ORDER.index
    )
    if any(d["enrollment_status"] == "deceased" for d in latest):
        values["enrollment_status"] = "deceased"
    if any(identity_changed(versions[m]) for m in group):
        values["hold_reason"] = HOLD_REASON
    return tuple(values[column] for column in COLUMNS)


def latest_v1(group, versions) -> SourceRecord | None:
    found = {}
    for mbr_id in group:
        records = [r for r in versions[mbr_id] if r.schema_version == "v1"]
        if records:
            found[mbr_id] = max(records, key=version_order)
    return pick_winner(list(found), found) if found else None


def latest_per_format(records: list[SourceRecord]) -> list[SourceRecord]:
    """For v1 and for v2, the newest record by event time and by snapshot."""
    found = []
    for version in ("v1", "v2"):
        same_format = [r for r in records if r.schema_version == version]
        if same_format:
            found.append(max(same_format, key=version_order))
            found.append(max(same_format, key=lambda r: (r.snapshot_date, r.id)))
    return found


def identity_changed(records: list[SourceRecord]) -> bool:
    """True when fewer than two of last name, birth year and phone agree between v1 and v2."""
    latest = {}
    for record in sorted(records, key=version_order):
        latest[record.schema_version] = record.match
    if len(latest) < 2:
        return False
    old, new = latest["v1"], latest["v2"]
    agreeing = [
        old.last_name == new.last_name,
        old.birth_year == new.birth_year,
        old.phone is not None and old.phone == new.phone,
    ]
    return sum(agreeing) < 2


def reports_on(record: SourceRecord, gap: str) -> bool:
    """v1 lists every open gap, so leaving one out means it is not open. v2 is a delta."""
    if record.schema_version == "v1":
        return True
    return gap in record.data["open_gaps"] or gap in record.data["closed_gaps"]


def latest_reports(group, versions, gap: str) -> list[SourceRecord]:
    """The newest records that say whether the gap is open, more than one if they tie."""
    found = []
    for mbr_id in group:
        records = [r for r in versions[mbr_id] if reports_on(r, gap)]
        if records:
            found.append(max(records, key=version_order))
    newest = max(r.recency for r in found)
    return [r for r in found if r.recency == newest]


def merge_gaps(group, current, versions, claims) -> dict[str, tuple]:
    """Measure -> (status, closed_on, claim_id, unconfirmed).

    Records tied for latest pool their open gaps. A claim closes a gap if the plan
    received it after the last record that reports the gap as open. A gap that the
    newest v2 record leaves out keeps its last known state and is marked unconfirmed.
    """
    winner = pick_winner(group, current)
    everything = [r for m in group for r in versions[m]]
    known = {gap for r in everything for gap in r.data["open_gaps"]}
    known |= {gap for r in everything for gap in r.data.get("closed_gaps", [])}

    gaps = {}
    for gap in sorted(known):
        reports = latest_reports(group, versions, gap)
        if not any(gap in r.data["open_gaps"] for r in reports):
            gaps[gap] = ("closed", reports[0].snapshot_date, None, False)
            continue
        matching = sorted(
            (c for m in group for c in claims.get(m, []) if c.care_type == gap),
            key=lambda c: (c.service_date, c.received_date, c.content_hash),
        )
        last_open = max(r.snapshot_date for r in everything if gap in r.data["open_gaps"])
        closing = [c for c in matching if c.received_date > last_open]
        if closing:
            gaps[gap] = ("closed", closing[0].service_date, closing[0].id, False)
        else:
            unconfirmed = reports[0].recency != winner.recency
            gaps[gap] = ("open", None, matching[0].id if matching else None, unconfirmed)
    return gaps


def save_history(conn, tenant_id, groups, same, different):
    before = dict(
        conn.execute(
            "SELECT m.mbr_id, g.primary_mbr_id FROM member_ids m"
            " JOIN golden_records g ON g.tenant_id = m.tenant_id AND g.id = m.golden_record_id"
            " WHERE m.tenant_id = %s",
            (tenant_id,),
        ).fetchall()
    )
    after = {mbr_id: group[0] for group in groups for mbr_id in group}
    decided = {mbr_id for decision in same | different for mbr_id in decision}

    changes = []
    for mbr_id, primary in after.items():
        old = before.get(mbr_id, mbr_id)
        by_review = mbr_id in decided
        if after.get(old) != primary:
            reason = "review decision" if by_review else "match values changed"
            changes.append((old, mbr_id, "split", reason))
        if mbr_id != primary and before.get(primary, primary) != old:
            reason = "review decision" if by_review else "last name, birth year and phone match"
            changes.append((primary, mbr_id, "merged", reason))
    for change in changes:
        conn.execute(
            "INSERT INTO merge_history (tenant_id, primary_mbr_id, mbr_id, action, reason)"
            " VALUES (%s, %s, %s, %s, %s)",
            (tenant_id, *change),
        )


def save_golden_records(conn, tenant_id, golden) -> dict[str, int]:
    columns = ", ".join(COLUMNS)
    existing = {
        primary: (golden_id, tuple(values))
        for golden_id, primary, *values in conn.execute(
            f"SELECT id, primary_mbr_id, {columns} FROM golden_records WHERE tenant_id = %s",
            (tenant_id,),
        )
    }
    ids = {}
    for primary, values in golden.items():
        if primary not in existing:
            placeholders = ", ".join(["%s"] * (len(COLUMNS) + 2))
            ids[primary] = conn.execute(
                f"INSERT INTO golden_records (tenant_id, primary_mbr_id, {columns})"
                f" VALUES ({placeholders}) RETURNING id",
                (tenant_id, primary, *values),
            ).fetchone()[0]
            continue
        ids[primary], old_values = existing[primary]
        if old_values != values:
            update_golden_record(conn, tenant_id, ids[primary], values)
    return ids


def update_golden_record(conn, tenant_id, golden_id, values):
    assignments = ", ".join(f"{column} = %s" for column in COLUMNS)
    conn.execute(
        f"UPDATE golden_records SET {assignments}, updated_at = now()"
        " WHERE tenant_id = %s AND id = %s",
        (*values, tenant_id, golden_id),
    )


def save_member_ids(conn, tenant_id, groups, golden_ids):
    existing = dict(
        conn.execute(
            "SELECT mbr_id, golden_record_id FROM member_ids WHERE tenant_id = %s", (tenant_id,)
        ).fetchall()
    )
    for group in groups:
        golden_id = golden_ids[group[0]]
        for mbr_id in group:
            if mbr_id not in existing:
                conn.execute(
                    "INSERT INTO member_ids (tenant_id, mbr_id, golden_record_id)"
                    " VALUES (%s, %s, %s)",
                    (tenant_id, mbr_id, golden_id),
                )
            elif existing[mbr_id] != golden_id:
                conn.execute(
                    "UPDATE member_ids SET golden_record_id = %s"
                    " WHERE tenant_id = %s AND mbr_id = %s",
                    (golden_id, tenant_id, mbr_id),
                )
    # Only happens when v2 is switched off: IDs that only v2 knew are hidden again.
    current = [mbr_id for group in groups for mbr_id in group]
    conn.execute(
        "DELETE FROM member_ids WHERE tenant_id = %s AND mbr_id <> ALL(%s)", (tenant_id, current)
    )


def delete_stale_golden_records(conn, tenant_id, golden):
    conn.execute(
        "DELETE FROM golden_records WHERE tenant_id = %s AND primary_mbr_id <> ALL(%s)",
        (tenant_id, list(golden)),
    )


def save_gaps(conn, tenant_id, gaps, golden_ids):
    existing = {
        (golden_id, measure): tuple(state)
        for golden_id, measure, *state in conn.execute(
            "SELECT golden_record_id, measure, status, closed_on, claim_id, unconfirmed"
            " FROM member_gaps"
            " WHERE tenant_id = %s",
            (tenant_id,),
        )
    }
    wanted = {
        (golden_ids[primary], measure): state
        for primary, measures in gaps.items()
        for measure, state in measures.items()
    }
    for (golden_id, measure), state in wanted.items():
        if (golden_id, measure) not in existing:
            conn.execute(
                "INSERT INTO member_gaps"
                " (tenant_id, golden_record_id, measure, status, closed_on, claim_id, unconfirmed)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, golden_id, measure, *state),
            )
        elif existing[golden_id, measure] != state:
            conn.execute(
                "UPDATE member_gaps SET status = %s, closed_on = %s, claim_id = %s, unconfirmed = %s"
                " WHERE tenant_id = %s AND golden_record_id = %s AND measure = %s",
                (*state, tenant_id, golden_id, measure),
            )
    for golden_id, measure in existing.keys() - wanted.keys():
        conn.execute(
            "DELETE FROM member_gaps"
            " WHERE tenant_id = %s AND golden_record_id = %s AND measure = %s",
            (tenant_id, golden_id, measure),
        )


def save_reviews(conn, tenant_id, unclear):
    existing = {
        (a, b): status
        for a, b, status in conn.execute(
            "SELECT mbr_id_a, mbr_id_b, status FROM merge_reviews WHERE tenant_id = %s",
            (tenant_id,),
        )
    }
    for (a, b), reason in sorted(unclear.items()):
        if (a, b) not in existing:
            conn.execute(
                "INSERT INTO merge_reviews (tenant_id, mbr_id_a, mbr_id_b, reason, status)"
                " VALUES (%s, %s, %s, %s, 'pending')",
                (tenant_id, a, b, reason),
            )
    for (a, b), status in existing.items():
        if status == "pending" and (a, b) not in unclear:
            conn.execute(
                "DELETE FROM merge_reviews"
                " WHERE tenant_id = %s AND mbr_id_a = %s AND mbr_id_b = %s",
                (tenant_id, a, b),
            )
