# Corvana member export: v1 → v2

| v1 | v2 | Note |
|---|---|---|
| mbr_id | member_id | same values |
| first_name / last_name | name.given / name.family | nested |
| birth_year (int) | dob_year (string) | type change |
| preferred_language | lang | ISO codes (en, es) |
| phone | contact.phone | E.164 format |
| care_manager | assigned_cm | same values |
| risk_level | risk_tier | integer 1–4 |
| open_gaps | gaps[] | objects with measure + state |
| outreach_consent | consent.outreach | now nested, with consent.updated_at |
| enrollment_status | status | same vocabulary |
| — | source_updated_at | new, record-level timestamp |

v1 is deprecated 2026-12-17. During the overlap both exports may contain the same member.