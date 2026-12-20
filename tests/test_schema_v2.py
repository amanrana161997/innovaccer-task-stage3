import json
from datetime import datetime, timezone

import pytest

from app.db.migrate import rebuild_all
from app.services.schema_v2 import from_v2
from tests.conftest import DB, auth
from tests.test_admin import status
from tests.test_claims import claim, post_claims
from tests.test_golden_records import golden
from tests.test_imports import DATA, PAGES, load_pages, member, page, post, rows, total
from tests.test_outcomes import record
from tests.test_worklist import fixed_date, worklist  # noqa: F401

V2_FILE = (DATA / "members_v2_delta.json").read_bytes()
MANAGERS = ("Brooks T.", "Farouk S.", "Gomez L.", "Huang J.", "Ito M.", "Jackson D.")
PEOPLE = (
    "SELECT primary_mbr_id, first_name, last_name, birth_year, phone, risk_level, sex,"
    " last_contact_at, last_contact_outcome, outreach_consent, enrollment_status"
    " FROM golden_records ORDER BY 1"
)
GAPS = (
    "SELECT m.mbr_id, p.measure, p.status FROM member_gaps p"
    " JOIN member_ids m USING (golden_record_id) ORDER BY 1, 2"
)


def v2(consent="granted", consent_at="2026-12-12T00:00:00Z", **changes):
    """The v2 form of the v1 record made by member()."""
    return {
        "member_id": "T-1",
        "name": {"given": "Test", "family": "Person"},
        "dob_year": "1960",
        "lang": "en",
        "contact": {"phone": "+12015550100"},
        "assigned_cm": "Brooks T.",
        "risk_tier": 3,
        "gaps": [{"measure": "CBP", "state": "open"}],
        "consent": {"outreach": consent, "updated_at": consent_at},
        "status": "active",
        "source_updated_at": "2026-12-12T00:00:00Z",
    } | changes


def v2_page(*records, **changes):
    body = {"schema_version": "2.0", "generated_at": "2026-12-16T18:00:00Z", "records": records}
    return json.dumps(body | changes)


def load_everything(api):
    load_pages(api)
    post_claims(api, raw=(DATA / "recent_claims.json").read_bytes())
    return post(api, V2_FILE)


def call_list(api):
    return {i["mbr_id"]: i for m in MANAGERS for i in worklist(api, care_manager=m)["members"]}


def test_every_field_is_mapped():
    assert from_v2(v2()) == {
        "mbr_id": "T-1",
        "first_name": "Test",
        "last_name": "Person",
        "birth_year": 1960,
        "preferred_language": "en",
        "phone": "+12015550100",
        "care_manager": "Brooks T.",
        "risk_level": "High",
        "open_gaps": ["CBP"],
        "closed_gaps": [],
        "outreach_consent": "granted",
        "consent_updated_at": "2026-12-12T00:00:00Z",
        "enrollment_status": "active",
        "source_updated_at": "2026-12-12T00:00:00Z",
    }


def test_harborview_delta(api):
    load_pages(api)
    post_claims(api, raw=(DATA / "recent_claims.json").read_bytes())
    before = call_list(api)
    assert post(api, V2_FILE).json()["counts"] == {
        "received": 6, "new": 6, "duplicate": 0, "rejected": 0
    }
    assert (total("source_records"), total("member_ids"), total("golden_records")) == (121, 117, 114)
    assert (total("merge_reviews"), total("merge_history")) == (1, 3)

    columns = "first_name, last_name, birth_year, phone, risk_level, outreach_consent"
    assert golden("SYN-M-117387", columns) == (
        "Delia", "Marchand", 1951, "5045550143", "High", "revoked"
    )
    assert golden("SYN-M-124594", "enrollment_status") == ("deceased",)
    assert golden("SYN-M-990042", "phone, last_contact_at") == (None, None)

    after = call_list(api)
    assert (len(before), len(after)) == (98, 98)
    assert before.keys() - after.keys() == {"SYN-M-117387", "SYN-M-124594"}
    assert after.keys() - before.keys() == {"SYN-M-990041", "SYN-M-990042"}
    # The claim arrived after both exports last reported Leon's gap as open.
    assert after["SYN-M-082060"]["open_gaps"] == ["COL-E"]
    assert "ask_for_consent_first" in after["SYN-M-990041"]["warnings"]
    assert "no_usable_phone" in after["SYN-M-990042"]["warnings"]


def test_v2_update_is_not_counted_as_a_call(api):
    load_everything(api)
    otis = call_list(api)["SYN-M-600724"]
    last_contact = datetime.fromisoformat(otis["last_contact_at"])
    assert last_contact == datetime(2026, 9, 12, 22, 1, tzinfo=timezone.utc)
    assert otis["last_contact_outcome"] == "reached"
    assert otis["priority_parts"]["weeks_since_contact"] == 12


def test_originals_are_kept(api):
    load_everything(api)
    stored = rows(
        "SELECT schema_version, record_data FROM source_records"
        " WHERE mbr_id = 'SYN-M-117387' ORDER BY id"
    )
    assert [version for version, _ in stored] == ["v1", "v2"]
    assert stored[0][1]["last_name"] == "Kowalczyk"
    assert stored[1][1] == json.loads(V2_FILE)["records"][0]


def test_replay_changes_nothing(api):
    load_everything(api)
    tables = ("source_records", "golden_records", "member_ids", "member_gaps", "merge_history")
    before = [rows(f"SELECT * FROM {t} ORDER BY id") for t in tables]
    assert load_everything(api).json()["counts"]["duplicate"] == 6
    assert [rows(f"SELECT * FROM {t} ORDER BY id") for t in tables] == before


def test_file_order_does_not_matter(api):
    files = [(DATA / name).read_bytes() for name in PAGES] + [V2_FILE]
    results = []
    for tenant, tenant_id, order in (("harborview", 1, files), ("otherplan", 2, files[::-1])):
        for raw in order:
            assert post(api, raw, tenant=tenant).status_code == 201
        results.append((rows(PEOPLE, tenant_id), rows(GAPS, tenant_id)))
    assert results[0] == results[1]


def test_same_person_under_a_new_v2_id_still_merges(api):
    post(api, page(member()))
    post(api, v2_page(v2(member_id="T-2", name={"given": "Tess", "family": "PERSON"})))
    assert (total("golden_records"), total("member_ids")) == (1, 2)


def test_newest_record_wins_across_formats(api):
    post(api, v2_page(v2(risk_tier=1)))
    post(api, page(member(last_contact_at="2026-11-01T10:00:00Z", risk_level="High")))
    assert golden("T-1", "risk_level") == ("Low",)
    late_call = member(last_contact_at="2026-12-15T10:00:00Z", risk_level="Very High")
    post(api, page(late_call, snapshot="2026-12-17"))
    assert golden("T-1", "risk_level") == ("Very High",)


V1_GRANT = member(last_contact_at="2026-12-15T10:00:00Z")
V1_OPT_OUT = member(outreach_consent="revoked")


@pytest.mark.parametrize(
    "v1_record, snapshot, v2_record, expected",
    [
        # a newer v1 file has no consent date, so it can't cancel the opt-out
        (V1_GRANT, "2026-12-17", v2("revoked"), "revoked"),
        # granted again after the v1 snapshot
        (V1_OPT_OUT, "2026-12-10", v2("granted", "2026-12-12T00:00:00Z"), "granted"),
        # an old grant in a newer record
        (V1_OPT_OUT, "2026-12-10", v2("granted", "2026-06-01T00:00:00Z"), "revoked"),
        (V1_OPT_OUT, "2026-12-10", v2("granted", None), "revoked"),
        (V1_OPT_OUT, "2026-12-10", v2("unknown", None), "revoked"),
    ],
)
@pytest.mark.parametrize("v2_first", [True, False])
def test_opt_outs_survive_the_overlap(api, v1_record, snapshot, v2_record, expected, v2_first):
    files = [page(v1_record, snapshot=snapshot), v2_page(v2_record)]
    for raw in reversed(files) if v2_first else files:
        post(api, raw)
    assert golden("T-1", "outreach_consent") == (expected,)


def test_later_v2_grant_replaces_a_v2_opt_out(api):
    post(api, v2_page(v2("revoked")))
    later = "2026-12-15T00:00:00Z"
    post(api, v2_page(v2("granted", later, source_updated_at=later)))
    assert golden("T-1", "outreach_consent") == ("granted",)


def test_gap_states(api):
    gaps = [{"measure": "CBP", "state": "closed"}, {"measure": "COL-E", "state": "open"}]
    post(api, v2_page(v2(gaps=gaps)))
    assert rows(GAPS) == [("T-1", "CBP", "closed"), ("T-1", "COL-E", "open")]


@pytest.mark.parametrize("received, status", [("2026-12-10", "open"), ("2026-12-14", "closed")])
def test_old_v2_record_does_not_hide_what_v1_knew(api, received, status):
    post(api, page(member(last_contact_at=None)))
    post(api, v2_page(v2(source_updated_at="2026-09-01T00:00:00Z")))
    post_claims(api, claim(service_date="2026-12-09", received_date=received))
    assert rows(GAPS) == [("T-1", "CBP", status)]


def test_call_before_a_v2_update_still_counts(api):
    post(api, page(member()))
    record(api, contacted_at="2026-12-11T10:00:00Z", outcome="voicemail")
    post(api, v2_page(v2()))
    assert golden("T-1", "last_contact_outcome") == ("voicemail",)


@pytest.mark.parametrize(
    "bad, reason",
    [
        (v2(member_id=None), "missing mbr_id"),
        (v2(name="Test Person"), "missing last_name"),
        (v2(dob_year="unknown"), "invalid birth_year"),
        (v2(risk_tier=5), "unknown risk_level"),
        (v2(risk_tier=True), "unknown risk_level"),
        (v2(consent=None), "unknown outreach_consent"),
        (v2(status="left"), "unknown enrollment_status"),
        (v2(gaps=["CBP"]), "invalid open_gaps"),
        (v2(gaps=[{"measure": "CBP", "state": "maybe"}]), "invalid open_gaps"),
        (v2(gaps=[{"state": "closed"}]), "invalid gaps"),
        (v2(source_updated_at=None), "invalid source_updated_at"),
        (v2(source_updated_at="2027-01-01T00:00:00Z"), "source_updated_at is after the export"),
        (v2(consent_at="yesterday"), "invalid consent_updated_at"),
        ("not a record", "record is not an object"),
    ],
)
def test_bad_v2_record_is_set_aside(api, bad, reason):
    counts = post(api, v2_page(bad, v2(member_id="T-2"))).json()["counts"]
    assert (counts["new"], counts["rejected"]) == (1, 1)
    assert rows("SELECT reason, record_data FROM rejected_records") == [(reason, bad)]


@pytest.mark.parametrize(
    "changes, detail",
    [
        ({"schema_version": "3.0"}, "unsupported schema_version"),
        ({"schema_version": 2}, "unsupported schema_version"),
        ({"generated_at": None}, "missing or invalid generated_at"),
        ({"records": None}, "expected an object with a records list"),
    ],
)
def test_unreadable_v2_file_is_refused(api, changes, detail):
    response = post(api, v2_page(v2(), **changes))
    assert (response.status_code, response.json()["detail"]) == (422, detail)
    assert total("source_records") == 0


def test_v2_can_be_switched_off_and_on_again(api, monkeypatch):
    load_pages(api)
    post_claims(api, raw=(DATA / "recent_claims.json").read_bytes())
    v1_only = (rows(PEOPLE), rows(GAPS))
    post(api, V2_FILE)
    record(api, mbr_id="SYN-M-990041")
    with_v2 = (rows(PEOPLE), rows(GAPS))
    assert with_v2 != v1_only

    monkeypatch.setenv("SCHEMA_V2_ENABLED", "false")
    rebuild_all(DB)
    assert (rows(PEOPLE), rows(GAPS)) == v1_only
    assert total("source_records") == 121
    assert status(api)["totals"]["member_ids"] == 115
    assert status(api)["member_ids_equal_golden_plus_merged"] is True
    assert post(api, V2_FILE).json()["detail"] == "schema v2 is switched off"
    assert api.get("/v1/members/SYN-M-990041", headers=auth()).status_code == 404
    load_pages(api)
    assert (rows(PEOPLE), rows(GAPS)) == v1_only

    monkeypatch.setenv("SCHEMA_V2_ENABLED", "true")
    rebuild_all(DB)
    assert (rows(PEOPLE), rows(GAPS)) == with_v2
