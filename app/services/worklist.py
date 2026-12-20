from datetime import date

from psycopg.rows import dict_row

from app.db.pool import tenant_tx

MAX_WEEKS = 12

# Opted-out and deceased members are excluded here, with no parameter to bring them back.
WORKLIST = """
    SELECT *, risk_tier * open_gap_count + weeks_since_contact AS priority
    FROM (
        SELECT g.primary_mbr_id AS mbr_id, g.first_name, g.last_name, g.birth_year, g.phone,
               g.preferred_language, g.care_manager, g.risk_level, g.last_contact_at,
               g.last_contact_outcome, g.outreach_consent, g.enrollment_status,
               gaps.open_gaps, gaps.open_gap_count, gaps.any_unconfirmed,
               CASE g.risk_level
                   WHEN 'Low' THEN 1 WHEN 'Moderate' THEN 2 WHEN 'High' THEN 3 ELSE 4
               END AS risk_tier,
               CASE WHEN g.last_contact_at IS NULL THEN %(max_weeks)s
                    ELSE least(%(max_weeks)s, greatest(0,
                        (%(as_of)s::date - (g.last_contact_at AT TIME ZONE 'UTC')::date) / 7))
               END AS weeks_since_contact,
               EXISTS (
                   SELECT 1 FROM merge_reviews r JOIN member_ids m
                     ON m.tenant_id = r.tenant_id AND m.mbr_id IN (r.mbr_id_a, r.mbr_id_b)
                   WHERE r.tenant_id = g.tenant_id AND r.status = 'pending'
                     AND m.golden_record_id = g.id
               ) AS possible_duplicate
        FROM golden_records g
        JOIN LATERAL (
            SELECT array_agg(p.measure ORDER BY p.measure) AS open_gaps,
                   count(*) AS open_gap_count, bool_or(p.unconfirmed) AS any_unconfirmed
            FROM member_gaps p
            WHERE p.tenant_id = g.tenant_id AND p.golden_record_id = g.id AND p.status = 'open'
        ) gaps ON gaps.open_gap_count > 0
        WHERE g.tenant_id = %(tenant_id)s
          AND g.outreach_consent <> 'revoked'
          AND g.enrollment_status <> 'deceased'
          AND g.hold_reason IS NULL
          AND (%(care_manager)s::text IS NULL OR g.care_manager = %(care_manager)s)
          AND (%(measure)s::text IS NULL OR %(measure)s = ANY (gaps.open_gaps))
    ) w
    ORDER BY priority DESC, risk_tier DESC, last_contact_at NULLS FIRST, mbr_id
    LIMIT %(fetch)s OFFSET %(offset)s
"""

# Members who would be on the list if their identity were confirmed. No phone or gaps:
# nobody should call them yet.
ON_HOLD = """
    SELECT g.primary_mbr_id AS mbr_id, g.first_name, g.last_name, g.care_manager,
           g.hold_reason AS reason
    FROM golden_records g
    WHERE g.tenant_id = %(tenant_id)s
      AND g.care_manager = %(care_manager)s
      AND g.hold_reason IS NOT NULL
      AND g.outreach_consent <> 'revoked'
      AND g.enrollment_status <> 'deceased'
      AND EXISTS (
          SELECT 1 FROM member_gaps p
          WHERE p.tenant_id = g.tenant_id AND p.golden_record_id = g.id AND p.status = 'open'
            AND (%(measure)s::text IS NULL OR p.measure = %(measure)s)
      )
    ORDER BY g.primary_mbr_id
"""


def get_worklist(
    pool,
    tenant_id: int,
    care_manager: str,
    measure: str | None,
    as_of: date,
    limit: int,
    offset: int,
) -> dict:
    with tenant_tx(pool, tenant_id) as conn:
        rows = conn.cursor(row_factory=dict_row).execute(
            WORKLIST,
            {
                "tenant_id": tenant_id,
                "care_manager": care_manager,
                "measure": measure,
                "as_of": as_of,
                "max_weeks": MAX_WEEKS,
                "fetch": limit + 1,
                "offset": offset,
            },
        ).fetchall()
        on_hold = conn.cursor(row_factory=dict_row).execute(
            ON_HOLD,
            {"tenant_id": tenant_id, "care_manager": care_manager, "measure": measure},
        ).fetchall()
    return {
        "as_of": as_of,
        "members": [to_item(row) for row in rows[:limit]],
        "on_hold": on_hold,
        "next_offset": offset + limit if len(rows) > limit else None,
    }


def to_item(row: dict) -> dict:
    return {
        "priority": row["priority"],
        "priority_parts": {
            "risk_tier": row["risk_tier"],
            "open_gaps": row["open_gap_count"],
            "weeks_since_contact": row["weeks_since_contact"],
        },
        **{
            field: row[field]
            for field in (
                "mbr_id",
                "first_name",
                "last_name",
                "birth_year",
                "phone",
                "preferred_language",
                "care_manager",
                "risk_level",
                "open_gaps",
                "last_contact_at",
                "last_contact_outcome",
            )
        },
        "warnings": warnings(row),
    }


def warnings(row: dict) -> list[str]:
    checks = (
        ("ask_for_consent_first", row["outreach_consent"] == "unknown"),
        ("enrollment_pending", row["enrollment_status"] == "pending"),
        ("no_usable_phone", row["phone"] is None),
        ("last_call_was_wrong_number", row["last_contact_outcome"] == "wrong_number"),
        ("possible_duplicate_under_review", row["possible_duplicate"]),
        ("gap_missing_from_v2", row["any_unconfirmed"]),
    )
    return [name for name, applies in checks if applies]
