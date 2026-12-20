"""Turns a v2 member record into the v1 field names the rest of the app uses."""

RISK_TIERS = {1: "Low", 2: "Moderate", 3: "High", 4: "Very High"}


def from_v2(record):
    """Bad values are passed on or left empty, so the usual validation reports them."""
    if not isinstance(record, dict):
        return record
    name = section(record, "name")
    consent = section(record, "consent")
    tier = record.get("risk_tier")
    return {
        "mbr_id": record.get("member_id"),
        "first_name": name.get("given"),
        "last_name": name.get("family"),
        "birth_year": parse_year(record.get("dob_year")),
        "preferred_language": record.get("lang"),
        "phone": section(record, "contact").get("phone"),
        "care_manager": record.get("assigned_cm"),
        "risk_level": RISK_TIERS.get(tier) if type(tier) is int else None,
        "open_gaps": measures(record.get("gaps"), "open"),
        "closed_gaps": measures(record.get("gaps"), "closed"),
        "outreach_consent": consent.get("outreach"),
        "consent_updated_at": consent.get("updated_at"),
        "enrollment_status": record.get("status"),
        "source_updated_at": record.get("source_updated_at"),
    }


def section(record: dict, key: str) -> dict:
    value = record.get(key)
    return value if isinstance(value, dict) else {}


def parse_year(value):
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return value


def measures(gaps, state: str) -> list | None:
    """Measures in the given state, or None if the list can't be read."""
    if not isinstance(gaps, list):
        return None
    for gap in gaps:
        if not isinstance(gap, dict) or gap.get("state") not in ("open", "closed"):
            return None
    return [gap.get("measure") for gap in gaps if gap["state"] == state]
