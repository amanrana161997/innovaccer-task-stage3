from psycopg.rows import dict_row

from app.db.pool import tenant_tx
from app.services.matching import normalize_name, normalize_phone

SELECT_MEMBER = """
    SELECT g.id, g.primary_mbr_id, g.first_name, g.last_name, g.sex, g.birth_year, g.phone,
           g.preferred_language, g.care_manager, g.risk_level, g.last_contact_at,
           g.last_contact_outcome, g.outreach_consent, g.enrollment_status,
           (g.outreach_consent = 'revoked' OR g.enrollment_status = 'deceased') AS do_not_contact,
           g.hold_reason,
           ARRAY(
               SELECT m.mbr_id FROM member_ids m
               WHERE m.tenant_id = g.tenant_id AND m.golden_record_id = g.id ORDER BY m.mbr_id
           ) AS mbr_ids,
           ARRAY(
               SELECT jsonb_build_object(
                   'measure', p.measure, 'status', p.status, 'closed_on', p.closed_on)
               FROM member_gaps p
               WHERE p.tenant_id = g.tenant_id AND p.golden_record_id = g.id ORDER BY p.measure
           ) AS gaps,
           ARRAY(
               SELECT p.measure FROM member_gaps p
               WHERE p.tenant_id = g.tenant_id AND p.golden_record_id = g.id AND p.unconfirmed
               ORDER BY p.measure
           ) AS unconfirmed_gaps
    FROM golden_records g
"""


def get_member(pool, tenant_id: int, mbr_id: str) -> dict | None:
    """Find a person by any ID a plan has used for them."""
    with tenant_tx(pool, tenant_id) as conn:
        return conn.cursor(row_factory=dict_row).execute(
            SELECT_MEMBER + " WHERE g.tenant_id = %(tenant_id)s AND g.id ="
            " (SELECT golden_record_id FROM member_ids"
            "  WHERE tenant_id = %(tenant_id)s AND mbr_id = %(mbr_id)s)",
            {"tenant_id": tenant_id, "mbr_id": mbr_id},
        ).fetchone()


def list_members(
    pool,
    tenant_id: int,
    care_manager: str | None,
    risk_level: str | None,
    measure: str | None,
    gap_status: str | None,
    after: int,
    limit: int,
) -> dict:
    where = ["g.tenant_id = %(tenant_id)s", "g.id > %(after)s"]
    if care_manager:
        where.append("g.care_manager = %(care_manager)s")
    if risk_level:
        where.append("g.risk_level = %(risk_level)s")
    if measure or gap_status:
        gap = ["p.tenant_id = g.tenant_id", "p.golden_record_id = g.id"]
        if measure:
            gap.append("p.measure = %(measure)s")
        if gap_status:
            gap.append("p.status = %(gap_status)s")
        where.append(f"EXISTS (SELECT 1 FROM member_gaps p WHERE {' AND '.join(gap)})")

    with tenant_tx(pool, tenant_id) as conn:
        rows = conn.cursor(row_factory=dict_row).execute(
            f"{SELECT_MEMBER} WHERE {' AND '.join(where)} ORDER BY g.id LIMIT %(fetch)s",
            {
                "tenant_id": tenant_id,
                "after": after,
                "care_manager": care_manager,
                "risk_level": risk_level,
                "measure": measure,
                "gap_status": gap_status,
                "fetch": limit + 1,
            },
        ).fetchall()
    members = rows[:limit]
    return {"members": members, "next_after": members[-1]["id"] if len(rows) > limit else None}


def search_by_phone(pool, tenant_id: int, phone: str) -> list[dict]:
    return search(pool, tenant_id, "g.phone = %s", normalize_phone(phone))


def search_by_name(pool, tenant_id: int, last_name: str, first_name: str | None) -> list[dict]:
    found = search(pool, tenant_id, "g.last_name_search = %s", normalize_name(last_name))
    if first_name:
        wanted = normalize_name(first_name)
        found = [m for m in found if normalize_name(m["first_name"] or "") == wanted]
    return found


def search(pool, tenant_id: int, condition: str, value: str) -> list[dict]:
    with tenant_tx(pool, tenant_id) as conn:
        return conn.cursor(row_factory=dict_row).execute(
            f"{SELECT_MEMBER} WHERE g.tenant_id = %s AND {condition} ORDER BY g.id LIMIT 200",
            (tenant_id, value),
        ).fetchall()
