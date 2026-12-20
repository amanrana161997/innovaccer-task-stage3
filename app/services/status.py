from datetime import datetime, timezone

from psycopg.rows import dict_row

from app.core.config import v2_enabled
from app.db.pool import tenant_tx
from app.services.worklist import MAX_WEEKS, WORKLIST

TOTALS = """
    SELECT
        (SELECT count(*) FROM source_records WHERE tenant_id = %(t)s) AS source_record_versions,
        (SELECT count(DISTINCT mbr_id) FROM source_records WHERE tenant_id = %(t)s
          AND (%(v2)s OR schema_version = 'v1')) AS member_ids,
        (SELECT count(*) FROM golden_records WHERE tenant_id = %(t)s) AS golden_records,
        (SELECT count(*) FROM member_ids m JOIN golden_records g ON g.id = m.golden_record_id
          WHERE m.tenant_id = %(t)s AND m.mbr_id <> g.primary_mbr_id) AS merged_into_another,
        (SELECT count(*) FROM merge_reviews
          WHERE tenant_id = %(t)s AND status = 'pending') AS pairs_waiting_for_review,
        (SELECT count(*) FROM golden_records WHERE tenant_id = %(t)s
          AND (outreach_consent = 'revoked' OR enrollment_status = 'deceased')) AS do_not_contact,
        (SELECT count(*) FROM golden_records
          WHERE tenant_id = %(t)s AND hold_reason IS NOT NULL) AS identity_unconfirmed,
        (SELECT count(*) FROM member_gaps
          WHERE tenant_id = %(t)s AND status = 'open') AS open_gaps,
        (SELECT count(*) FROM member_gaps
          WHERE tenant_id = %(t)s AND status = 'closed') AS closed_gaps,
        (SELECT count(*) FROM claims WHERE tenant_id = %(t)s) AS claims,
        (SELECT count(*) FROM claims c WHERE tenant_id = %(t)s AND NOT EXISTS (
            SELECT 1 FROM member_ids m WHERE m.tenant_id = c.tenant_id AND m.mbr_id = c.mbr_id
        )) AS claims_for_unknown_members,
        (SELECT count(*) FROM rejected_records WHERE tenant_id = %(t)s) AS rejected_records,
        (SELECT count(*) FROM outreach_outcomes WHERE tenant_id = %(t)s) AS outcomes
"""


def get_status(pool, tenant_id: int) -> dict:
    with tenant_tx(pool, tenant_id) as conn:
        cursor = conn.cursor(row_factory=dict_row)
        totals = cursor.execute(TOTALS, {"t": tenant_id, "v2": v2_enabled()}).fetchone()
        everyone = {
            "tenant_id": tenant_id,
            "care_manager": None,
            "measure": None,
            "as_of": datetime.now(timezone.utc).date(),
            "max_weeks": MAX_WEEKS,
            "fetch": None,
            "offset": 0,
        }
        totals["call_list"] = cursor.execute(
            f"SELECT count(*) AS n FROM ({WORKLIST}) w", everyone
        ).fetchone()["n"]
        rejected = cursor.execute(
            "SELECT kind, reason, count(*) FROM rejected_records WHERE tenant_id = %s"
            " GROUP BY kind, reason ORDER BY count(*) DESC, reason",
            (tenant_id,),
        ).fetchall()
        runs = cursor.execute(
            "SELECT id, kind, file_name, status, counts, error, created_at, finished_at"
            " FROM file_imports WHERE tenant_id = %s ORDER BY id DESC LIMIT 50",
            (tenant_id,),
        ).fetchall()
    balanced = totals["member_ids"] == totals["golden_records"] + totals["merged_into_another"]
    return {
        "totals": totals,
        "member_ids_equal_golden_plus_merged": balanced,
        "rejected_by_reason": rejected,
        "ingest_runs": runs,
    }
