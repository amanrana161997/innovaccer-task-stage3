from tests.conftest import auth
from tests.test_claims import claim, post_claims
from tests.test_imports import DATA, load_pages, member, page, post


def status(api, tenant="harborview"):
    return api.get("/v1/admin/status", headers=auth(tenant)).json()


def test_status_reconciles(api):
    load_pages(api)
    post_claims(api, raw=(DATA / "recent_claims.json").read_bytes())
    body = status(api)
    assert body["totals"] == {
        "source_record_versions": 115,
        "member_ids": 115,
        "golden_records": 112,
        "merged_into_another": 3,
        "pairs_waiting_for_review": 1,
        "do_not_contact": 13,
        "identity_unconfirmed": 0,
        "open_gaps": 156,
        "closed_gaps": 4,
        "claims": 8,
        "claims_for_unknown_members": 0,
        "rejected_records": 0,
        "outcomes": 0,
        "call_list": 98,
    }
    assert body["member_ids_equal_golden_plus_merged"] is True
    load_pages(api)
    again = status(api)
    assert again["totals"] == body["totals"]
    assert len(again["ingest_runs"]) == 7


def test_status_shows_problems_without_member_details(api):
    post(api, page(member(risk_level="Purple")))
    post(api, b"junk")
    post_claims(api, claim(mbr_id="NOBODY"))
    body = status(api)
    assert body["rejected_by_reason"] == [
        {"kind": "members", "reason": "unknown risk_level", "count": 1}
    ]
    assert body["totals"]["claims_for_unknown_members"] == 1
    assert [r["status"] for r in body["ingest_runs"]] == ["succeeded", "failed", "succeeded"]
    assert "Person" not in str(body)
    assert status(api, "otherplan")["ingest_runs"] == []


def test_status_needs_a_token(api):
    assert api.get("/v1/admin/status").status_code == 401
    assert "API token" in api.get("/admin").text


def test_merge_history(api):
    load_pages(api)
    history = api.get("/v1/merge-reviews/history", headers=auth()).json()["history"]
    assert [h["mbr_id"] for h in history] == ["SYN-M-604468", "SYN-M-964374", "SYN-M-338089"]


def test_metrics_use_route_names_only(api):
    post(api, page(member(mbr_id="SECRET-1")))
    api.get("/v1/members/SECRET-1", headers=auth())
    text = api.get("/metrics").text
    assert 'route="/v1/members/{mbr_id}"' in text
    assert "SECRET" not in text
