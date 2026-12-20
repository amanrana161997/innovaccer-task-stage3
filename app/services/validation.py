from datetime import date, datetime, timedelta

RISK_LEVELS = {"Low", "Moderate", "High", "Very High"}
CONSENT = {"granted", "revoked", "unknown"}
ENROLLMENT = {"active", "pending", "deceased"}


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return parsed


def has_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def member_error(record, snapshot_date: date) -> str | None:
    """Why a record can't be used, or None if it can.

    A bad phone is not an error: the member still needs a call.
    """
    if not isinstance(record, dict):
        return "record is not an object"
    for field in ("mbr_id", "last_name"):
        if not has_text(record.get(field)):
            return f"missing {field}"

    birth_year = record.get("birth_year")
    if birth_year is None:
        return "missing birth_year"
    if type(birth_year) is not int or not 1900 <= birth_year <= snapshot_date.year:
        return "invalid birth_year"

    for field, allowed in (
        ("risk_level", RISK_LEVELS),
        ("outreach_consent", CONSENT),
        ("enrollment_status", ENROLLMENT),
    ):
        value = record.get(field)
        if not isinstance(value, str) or value not in allowed:
            return f"unknown {field}"

    gaps = record.get("open_gaps")
    if not isinstance(gaps, list) or not all(has_text(gap) for gap in gaps):
        return "invalid open_gaps"

    last_contact = record.get("last_contact_at")
    if last_contact is not None:
        try:
            contacted_on = parse_timestamp(last_contact).date()
        except (TypeError, ValueError):
            return "invalid last_contact_at"
        # A future date would win every merge. One day of slack for timezones.
        if contacted_on > snapshot_date + timedelta(days=1):
            return "last_contact_at is after the snapshot"
    return None


def v2_error(record: dict, exported_on: date) -> str | None:
    """Extra checks for the two timestamps that only v2 has."""
    if record["closed_gaps"] and not all(has_text(gap) for gap in record["closed_gaps"]):
        return "invalid gaps"
    for field in ("source_updated_at", "consent_updated_at"):
        value = record[field]
        if value is None and field == "consent_updated_at":
            continue
        try:
            updated_on = parse_timestamp(value).date()
        except (TypeError, ValueError):
            return f"invalid {field}"
        if updated_on > exported_on + timedelta(days=1):
            return f"{field} is after the export"
    return None


def claim_error(record) -> str | None:
    if not isinstance(record, dict):
        return "record is not an object"
    for field in ("mbr_id", "code"):
        if not has_text(record.get(field)):
            return f"missing {field}"

    dates = []
    for field in ("service_date", "received_date"):
        try:
            dates.append(date.fromisoformat(record.get(field)))
        except (TypeError, ValueError):
            return f"invalid {field}"
    if dates[0] > dates[1]:
        return "service_date is after received_date"

    if not isinstance(record.get("note"), (str, type(None))):
        return "invalid note"
    return None
