# Member golden-record service

Loads member exports and claims, merges duplicates into one golden record per person,
and gives each care manager a prioritised list of who to call about open care gaps.
All data in this repo is synthetic.

Python, FastAPI and Postgres. The scaling design is in [docs/architecture.md](docs/architecture.md).

## Try it live

- API: https://innovaccer-task-stage3.onrender.com/docs. Click **Authorize** and paste the token below.
- Status page: https://innovaccer-task-stage3.onrender.com/admin, with the same token.

The sample files are already loaded. Good first calls are `GET /v1/worklist` with care manager `Huang J.`,
and `GET /v1/members/SYN-M-338089`, a duplicate ID that returns the merged person. The free host sleeps when
idle, so the first load can take a minute.

### Note

Token for the live demo:

```
db9e5a03ee69426171c20ef69134cde52c9557629adaf46a
```

It is public only because this is a demo with synthetic data. A real deployment would never publish a token.

## Run it locally

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

createuser members_app   # must not be a superuser: superusers bypass row-level security
createdb -O members_app members && createdb -O members_app members_test

export DATABASE_URL=postgresql://members_app@localhost:5432/members
export TENANT_TOKENS=harborview:replace-with-a-long-random-token
.venv/bin/python -m app.db.migrate
.venv/bin/uvicorn app.main:app --no-access-log
```

Load the sample files, then open `/docs` to try the API or `/admin` for the status page:

```sh
BASE_URL=http://localhost:8000 TOKEN=replace-with-a-long-random-token sh scripts/load_sample.sh
```

Run the tests with `.venv/bin/python -m pytest`. They wipe and rebuild `members_test`
(override with `TEST_DATABASE_URL`).

## Deploy

Set two environment variables: `DATABASE_URL` and `TENANT_TOKENS`. `SCHEMA_V2_ENABLED` is optional (see
[Schema v2 cutover](#schema-v2-cutover)). The live service runs on Render's Python
runtime with a Postgres database and this start command:

```sh
python -m app.db.migrate && uvicorn app.main:app --host 0.0.0.0 --port $PORT --no-access-log
```

The migration step must run first: it creates the tables and saves the tokens. The Dockerfile runs the same
two steps for hosts that use containers.

**Giving someone access.** Make a token with `openssl rand -hex 24`, add it to `TENANT_TOKENS` after a comma
(`harborview:token1,harborview:token2`) and redeploy. Remove it and redeploy to take access away.

## API

Everything under `/v1` needs `Authorization: Bearer <token>`.

| Request | What it does |
|---|---|
| `POST /v1/imports/members?file_name=` | Load one page of the member export, v1 or v2 |
| `POST /v1/imports/claims?file_name=` | Load a claims file |
| `GET /v1/members/{mbr_id}` | One person, by any ID a plan has used for them |
| `GET /v1/members` | Filter by `care_manager`, `risk_level`, `measure`, `gap_status` |
| `POST /v1/members/search` | Find by `phone`, or by `last_name` and optional `first_name`, spelled as on record |
| `GET /v1/worklist?care_manager=` | Who to call, most urgent first. Optional `measure` |
| `POST /v1/outcomes` | Record a call. Needs an `Idempotency-Key` header |
| `GET /v1/merge-reviews` | Pairs waiting for a person to decide |
| `POST /v1/merge-reviews/decisions` | Merge or split two member IDs |
| `GET /v1/merge-reviews/history` | Every merge and split, with the reason |
| `GET /v1/admin/status` | Ingest runs and record counts (`/admin` shows it as a page) |
| `GET /healthz`, `/readyz`, `/metrics` | Process up, database reachable, request timings |

## Result on the sample files

| | v1 files and claims | With the v2 file |
|---|---|---|
| Member IDs | 115 | 117 |
| Merged into another record | 3 | 3 |
| **Golden records** | **112** | **114** |
| Pairs waiting for review | 1 | 1 |
| Do not contact | 13 | 15 (1 more opted out, 1 deceased) |
| Held until identity is confirmed | 0 | 4 (2 would otherwise be on the call list) |
| **Call list** | **98** | **96** |

Loading the files again, or in another order, gives the same result.

## Schema v2 cutover

Both formats go to `POST /v1/imports/members`. A file with `schema_version` `2.0` is read as v2, a file
without one as v1, and any other version is refused. v2 records are stored as received and converted to
the v1 field names when golden records are built (`app/services/schema_v2.py`), so matching, the worklist
and the API did not change.

- **Same ID, same member.** Harborview confirmed that IDs are never reissued, so a v2 record updates the member
  with that ID. The v1 original stays in `source_records`.
- **Newest record wins.** `source_updated_at` for v2 against `last_contact_at` for v1.
- **Identity holds.** If fewer than two of last name, birth year and phone agree between v1 and v2, the member is
  updated but not called. The worklist shows them under `on_hold` with the reason, and lookup shows `hold_reason`.
- **Strictest consent wins.** Between v1 and v2, `revoked` beats `unknown`, which beats `granted`, whatever the
  dates. Within one format, a newer record can still grant consent again. The worklist is read from the database
  on every request, so there is no cached list to go stale.
- **v2 is a delta.** Members missing from the file stay as they are. A gap missing from a v2 record is not proof of
  closure, so it stays open and is flagged (`unconfirmed_gaps`, and `gap_missing_from_v2` on the worklist).
- **Claims.** A claim closes a gap if it was received after the last record, v1 or v2, that reports the gap open.
- **An update is not a call.** v2 has no last contact, outcome or sex, so those stay as v1 last reported them, plus
  calls recorded here. There is no other source for contact dates yet.

**To confirm with Corvana**

- `SYN-M-082060`, `SYN-M-117387`, `SYN-M-124594` and `SYN-M-600724` have a different last name, birth year and phone
  in v2. All four are held. A hold ends when a corrected record arrives; there is no manual release yet.
- `SYN-M-600724` has a COL-E gap in v1 that v2 does not list, and so does `SYN-M-124594` with CBP.

**Rollback.** Set `SCHEMA_V2_ENABLED=false` and redeploy. Golden records are rebuilt from v1 data, v2 files are
refused, and stored v2 records are kept. Opt-outs, unknown consent and deaths reported by v2 still apply, so a
rollback never puts someone back on the call list who should not be called. Holds are lifted, because the
v1 details are in use again. Set it back to `true` to restore them. Use the switch rather than
deploying an older version, which cannot read stored v2 records.

## Data issues found

| Issue | Handling |
|---|---|
| 3 people appear under two IDs with a nickname (Ray/Raymond, Paco/Francisco, Stan/Stanley) | Merged. Either ID finds the person |
| Two Esperanza Ibarra records share a phone but have birth years 1949 and 1951 | Kept separate, sent to review |
| All 3 duplicate pairs tie on last contact time, and one disagrees on care manager and gaps | Tie-break below |
| 5 unusable phones (`N/A`, empty, `000-000-0000`, two too short) | Record accepted and flagged. Never used for matching |
| 31 phone numbers appear on more than one record | Phone alone never matches |
| 15 records are opted out | 13 people after merging. Never on the call list |
| 15 last calls reached a wrong number | Kept on the list with a warning |
| 24 records have never been contacted | Counted as 12 weeks |
| 4 claims were received after the 2026-12-10 snapshot | They close gaps the export still shows as open |
| Claims have no claim ID, name, birth year or phone | Linked through the member ID to the merged person |
| There is no `state` field | State filter not built |

## Rules and assumptions

**Matching.** Records merge when last name, birth year and phone all match, ignoring case
and phone formatting. If two of the three match and the first names are the same or a short form
(Ray/Raymond), the pair goes to review and stays separate until someone decides. A decision can be reversed, and later imports respect it.

**Changed phone.** If a merged person's phone changes on one record, the two split and go
to review. This can leave a duplicate on the list, and an opt-out on one record no longer
covers the other until the review is done. We chose that over keeping a merge the rule no
longer supports.

**Which record wins.** The latest `last_contact_at`, never arrival order. If that ties: newest
snapshot, then active over pending, then lowest member ID, and open gaps from tied records are
pooled. For two versions of the *same* ID with identical dates, the one received last wins.

**Do not contact.** The strictest consent on any of a person's records applies to the person, and so does a death.
`unknown` is not an opt-out, so those members are listed with "ask for consent first".

**Claims.** The file's `code` is stored as `claims.care_type`. Only `closes_gap` claims count. A claim closes a gap if it was *received* after the
last record that reports the gap open. If the plan already had the claim and still reports the gap open, the gap stays open
and `member_gaps.claim_id` points to the claim. An extra call costs less than missed care.

**Priority.** Risk tier (Low 1 to Very High 4) × open gaps + full weeks since last contact, at
most 12. Ties go to higher risk, then longest wait.

**Which measure first.** Both stay on the list and count equally. Filter by `CBP` for quick wins
late in the year, because COL-E usually needs scheduling.

**Pending enrollment.** Listed with a warning, since only opted-out and deceased members are excluded.

**Review queue.** Assumed owner: the plan's data steward. Target: 2 working days. Nothing is merged
if that passes.

**Consistency.** An import, its merges and its gaps are saved in one transaction, and lookups read
the same database. Wrong or stale data is worse than a short outage, so if the database is down the
API returns 503.

## Privacy

- The tenant comes only from the token. Tokens are stored as hashes. Forced row-level security
  in Postgres means a query without a tenant returns nothing.
- Logs hold the route name, status and timing. No URLs, member IDs, names or error messages.
- Names and phone numbers are accepted only in request bodies. The member ID does appear in the
  lookup URL; it identifies nobody without access to this service.

Two requests from kickoff were declined:

- **Names and gaps in the page URL.** Workstations are shared and URLs end up in history and logs.
  Bookmark the member ID instead.
- **Opted-out members on the list "just this once".** They are excluded with no override.

## Idempotency

A member record is keyed by tenant, member ID and a hash of its content plus snapshot date. A claim is
keyed by a hash of the whole claim. Sending a file again adds a row to the ingest log and changes nothing
else. If a file fails partway, none of it is kept and it can be sent again. Records that can't be used go
to `rejected_records` (the dead-letter table) with a reason, and the rest of the file still loads.

## Cut list

- **Queue and workers.** Imports run inside the request. The design is in the architecture note.
- **Incremental merging.** Each import recalculates the whole tenant, which suits thousands of members,
  not millions.
- **Per-user login.** A token identifies a plan, not a person, so `recorded_by` and `decided_by` are taken on trust.
- **State filter.** Not in the export.
- **Opt-out during a call.** An outcome records only the call result. Consent changes arrive with the
  plan's next export.
- **Nickname search.** Searching "Paco" does not find Francisco.
- **Replay of rejected records.** Fix the source and send the file again.
- **Read audit log.** Merges, decisions and outcomes are recorded; who viewed a member is not.
