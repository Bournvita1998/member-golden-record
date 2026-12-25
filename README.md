# Member golden record service

Ingests Northstar CareOS member exports and claims, merges them into one golden record per member, and serves lookups, search and a ranked call list per care manager. All data in this repo is synthetic.

It is built around last year's two failures: calling the same person twice, and contacting someone who had opted out.

**Deployed URL:** https://member-golden-record-zw40.onrender.com ([API docs](https://member-golden-record-zw40.onrender.com/docs), [status page](https://member-golden-record-zw40.onrender.com/admin))

It runs on a free instance that sleeps when idle, so the first request can take a minute. API keys are supplied with the submission.

## Run it

You need Python 3.12 and Postgres 14 or later.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
createdb granite_dev && createdb granite_test

export DATABASE_URL=postgresql://localhost/granite_dev
export API_KEYS=local-admin-key-0001:granite-peak:admin,local-reader-key-001:granite-peak:reader
.venv/bin/uvicorn app.main:app --no-access-log

BASE_URL=http://localhost:8000 API_KEY=local-admin-key-0001 scripts/load.sh   # run it twice
.venv/bin/pytest        # uses granite_test, and empties it
```

`Dockerfile`, `render.yaml` and `k8s/app.yaml` cover deployment. The Kubernetes manifest has not been run on a cluster.

## API

Send the key as `X-API-Key`. The key decides the tenant, so a request cannot name another one. Interactive docs are at `/docs`.

| Endpoint | Key | Purpose |
|---|---|---|
| `POST /v1/ingest-runs?kind=members\|claims` | admin | Send one export file exactly as received |
| `GET /v1/ingest-runs`, `/v1/ingest-runs/{id}` | admin | Run counts and quality report |
| `GET /v1/members/{mbr_id}` | reader | Golden record, claims, and the origin of every field |
| `GET /v1/members?care_manager=&gap=&risk_tier=&contactable=` | reader | Search |
| `GET /v1/worklist?care_manager=&limit=20` | reader | Ranked call list, with reasons and exclusion counts |
| `GET /v1/worklist/today?care_manager=` | reader | Today's 20 for one care manager, weighted by cutoff |
| `GET /today` | reader | The same as a page, with an overview of every care manager (key as password, any username) |
| `GET /v1/review-queue`, `POST /v1/review-queue/{id}/confirm-distinct` | admin | Suspected duplicates |
| `GET /v1/quarantine`, `/v1/members/{mbr_id}/audit` | admin | Dead letters; merge and access history |
| `GET /admin`, `/v1/status` | admin | Status page (key as password, any username) and the same as JSON |
| `GET /healthz`, `/readyz`, `/metrics` | none | Operations; totals only |

## How it works

`page → validate or quarantine → store raw version → rebuild golden record → check → serve`

- **Idempotency.** Each distinct version of a record is stored once, keyed on tenant, source, `mbr_id` and payload hash. One request is one transaction, so a page lands completely or not at all.
- **Merge.** Golden records are rebuilt from all stored versions, so arrival order cannot matter. For each field the newest usable value wins, by `last_contact_at` in UTC, then snapshot date, then payload hash. A blank never overwrites a value.
- **Contact blocks.** Any opt-out or death report ever received blocks contact, whatever its age. No ingest can clear it. A blank or unreadable opt-out also blocks, as `consent_unknown`.
- **Three layers of proof.** The merge rule sets the block, a database constraint rejects a contactable opted-out or deceased member, and each run rechecks its members against the raw data and logs an `ALERT_` event if that fails.
- **Suspected duplicates.** The same name and birth year under different IDs is never merged. One row stays callable until someone reviews it, and an opt-out or death on either blocks both.
- **Claims never close a gap.** A matching claim marks it `possibly_closed` and shows both sources.
- **Priority.** Risk tier, then most open gaps, then longest since last contact, then member ID. Known wrong numbers go last.

### Replay proof

The same four files, loaded twice into the deployed service:

| | Accepted | Unchanged | Members | Contactable | Fingerprint of all golden records |
|---|---|---|---|---|---|
| Load 1 | 116 | 0 | 112 | 74 | `68303d9b5c7dcee9…` |
| Load 2 | 0 | 116 | 112 | 74 | `68303d9b5c7dcee9…` |

Tests also cover shuffled pages, concurrent and overlapping uploads, stale records and a crash midway through a page.

## Today's 20

A narrower daily view on top of the current list, which is unchanged: `tests/current_worklists.json` pins its order from before this change.

- **Scope:** up to 20 per care manager, because each can make about 20 calls a day (confirmed by Tobias).
- **Who:** exactly the members `/v1/worklist` allows. Urgency never overrides consent, death or a duplicate hold.
- **Score:** 10 per risk tier plus 1 per open gap. The current list had no score, and this one gives the same order. Known wrong numbers still go last.
- **Weighting:** the score doubles once per member (confirmed by Tobias) if any open gap is 0 to 29 days from its cutoff in `data/measure_cutoffs.csv`, counted from the latest export's snapshot date. A cutoff that has passed adds nothing.
- **Off switch:** set `DEADLINE_WEIGHTING=off` and restart. The order returns to the current list's.
- **Isolation:** if the cutoffs file is unreadable, this view returns 503 and the current list keeps working.

**It changes order, not who is called.** From the 2026-12-16 snapshot, CBP (20 days) and GSD (27) are urgent and BCS-E (83) is not. That doubles 65 of the 70 callable members. Every list is under 20, so nobody drops off. The order changes for three care managers: Huang J., Jackson D. and Brooks T.

### Why no list reaches 20

The export is a sample, not anyone's full panel (confirmed by Tobias), so short lists reflect the extract, not staffing. It has 112 members for six care managers, and 42 cannot be called:

| Care manager | Members | Can be called | If every fixable block cleared |
|---|---|---|---|
| Brooks T. | 21 | 13 | 17 |
| Chandra P. | 19 | 13 | 16 |
| Gomez L. | 17 | 11 | 14 |
| Huang J. | 20 | 14 | 16 |
| Ito M. | 13 | 5 | 10 |
| Jackson D. | 22 | 14 | 20 |

- **May be fixable (23):** 18 blank opt-outs, 4 unusable phones, 1 suspected duplicate.
- **Not fixable (19):** 16 opted out, 3 deceased.

Even with every fix, only Jackson D. would reach 20 from this sample.

### Built for full panels

With full panels, lists should pass 20, and the weighting will then decide who is called, not just the order. Review its effect again on the first full export.

Filtering and ranking run in the database, so only the top 20 load into memory. Measured on a laptop with 339,024 synthetic members and about 60,000 per care manager, far more than a real panel: a list takes about 0.5 s and the overview about 1.2 s, with no memory growth. The existing `/v1/worklist` was left alone and still loads the whole panel: about 2.5 s and 280 MB at that size.

### Blank opt-outs until Compliance rules

The 18 members with a blank opt-out are not contactable. They appear on neither list and are counted as `consent_unknown`. Nothing is guessed. A readable "no" in any export makes a member callable, and a readable "yes" blocks them permanently. If Compliance decides that blank means contactable, that is a code change, made only on their written decision.

Known limit: days are counted from the snapshot, so a stale export overstates the time left.

## Data issues found

| Finding | Count | Handling |
|---|---|---|
| Blank opt-out | 18 of 112 (16%) | Not contactable; needs a Compliance decision before go-live |
| Opt-out coded as `Y`, `1` or `yes` | 16 | All block. `TRUE` is handled too, but does not appear |
| Deceased but not opted out | 3 | Blocked |
| Contact time later than the export's snapshot | 2 | Flagged, and never beats a dated record |
| Unusable phone (`N/A`, blank, zeros, truncated) | 5 | Left off call lists and counted |
| Mixed `Z`, `-05:00` and `-06:00` times | 98 dated rows | Compared in UTC |
| Same name and birth year, different ID | 1 pair | Held for review. Sex and phone differ, so they may be two people |
| Phone shared by several members | 28 numbers | Not used for matching, because it would hold many unrelated people |
| Snapshot date is 2026-12-16 in the files, 2026-12-22 in the brief | – | The file's date is used |

No ID repeats within the export, and no claim conflicts with an open gap. Tests cover both cases with made-up records.

## Assumptions to confirm

| Assumption | Who confirms |
|---|---|
| Risk tier 4 is the highest. Neither the dictionary nor the data says. It is one constant in `app/worklist.py` and needs no re-ingest | Tobias |
| The priority order above | Tobias, care managers |
| Score weights: 10 per risk tier, 1 per open gap | Tobias |
| Blank opt-out means "do not contact yet" | Fatima, Compliance |
| `A1C-LAB` is evidence for GSD. It shows a test happened, not its result | Quality |
| A member missing from an export has not left the plan | Northstar |

## What I cut

- **Clearing a block.** There is no endpoint, so a wrong block stays until a Compliance-approved process exists. That is the safe direction to fail.
- **Alert delivery.** Alerts are log events. Sending them to on-call and Compliance needs a log rule.
- **Fetching from the vendor API.** Files are pushed in. A fetcher needs the 5 requests/second limit, `Retry-After` handling and a re-sweep, because data can move while paging.
- **Recording call outcomes**, field-level limits for AI agents, fuzzy matching and a review screen.
- **Private lookup URLs.** The app never logs member IDs, but they are in lookup paths, so a hosting platform's own request logs may record them. Turn those off or use POST lookups in production.

## Scaling to 5M records per tenant

At 50 records a page, 5M records is 100,000 pages. At 5 requests a second, fetching alone takes about 5.6 hours, so the vendor limit is the first bottleneck. Ask for bulk files or deltas.

**Queue.** The API would save each page to object storage, enqueue a pointer and return 202. Messages are partitioned by tenant and member, so one worker owns a member at a time. That replaces today's per-tenant lock, which allows only one page per tenant at once.

**Backpressure.** Workers pull only what Postgres can absorb. When queue age passes a limit, fetchers slow down and the API returns 429 with `Retry-After`. Per-tenant quotas stop one tenant's re-export from starving others. Opt-out and death changes get a priority queue. Records that keep failing go to the dead-letter table.

**Replays and spikes.** Delivery is at least once, so safety stays in the database: the version key makes a repeat a no-op, and rebuilding from stored versions makes order irrelevant. A full re-export costs reads and hash checks, not golden writes.

**What Postgres gives up.** One primary takes all writes, so write throughput has a ceiling. Version history grows without limit, and large tables make vacuum and index changes slower. I would batch inserts, partition by tenant, archive old versions (keeping every opt-out and death), and serve reads from replicas. Replicas lag, so contact checks must read the primary. In return I keep transactions and constraints, which prevent the two failures that matter most.

**What breaks first here:** row-by-row inserts, then the worklist, which ranks a whole panel in memory, and `/v1/status`, which scans the tenant. Those need batching, a stored rank and running totals.
