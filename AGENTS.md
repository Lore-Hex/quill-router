# AGENTS.md — start here

Entry point for coding agents (codex-cli, Claude Code) working in `quill-router`.

For Token Exchange city or region additions, read
[`sites/token-exchange/ADDING-MARKETS.md`](sites/token-exchange/ADDING-MARKETS.md)
before editing. Preserve its approved shared design, regional-copy process,
evidence scope and social-image workflow.

For NY Token Exchange navigation additions, follow the page registry instructions
in [`sites/token-exchange/README.md`](sites/token-exchange/README.md#build-and-test).

For NY Token Exchange design work, the brand kits (V1 and V2) are in
[`docs/brand/nyte/`](docs/brand/nyte/README.md). The live site is the best
example; use your judgement where they differ.

Before adding a link or button to a NY Token Exchange page, or pulling NYTE
numbers from Axiom, read [`docs/analytics/nyte-site.md`](docs/analytics/nyte-site.md).
Every link and button needs a `data-cta` name, and counts go by event ID, never by rows.

For copy, privacy labels, chips and phone tables on public pages, follow
[`docs/brand/copy-and-table-conventions.md`](docs/brand/copy-and-table-conventions.md).

## Read first

**[`docs/storage-portability/HANDOFF.md`](docs/storage-portability/HANDOFF.md)** — current
state of the multi-cloud + ClickHouse analytics program, what is done, what is next, and the
traps that have already cost real debugging time. If you are picking up that work, read it
before touching anything.

Decision records it depends on:

| Doc | What it settles |
|---|---|
| [`docs/storage-portability/multi-cloud-separation.md`](docs/storage-portability/multi-cloud-separation.md) | Each cloud is a standalone deployment. Identity federates; credits do not. |
| [`docs/storage-portability/analytics-ingestion.md`](docs/storage-portability/analytics-ingestion.md) | How analytics reaches ClickHouse, and the staged plan. |
| [`docs/storage-portability/README.md`](docs/storage-portability/README.md) | Superseded shared-Spanner plan, kept for its tradeoff analysis. |

## Hard rules

**Every new provider must include automatic catalog refresh.** Register its
adapter in the scheduled pricing workflow, traverse every inventory page,
and test discovery of an ID not in the launch snapshot. Verify native ID,
modality, tariff (including cache), actual usage and serving eligibility before
publication. Never infer privacy approval from discovery. If upstream cannot
support automatic qualification, report the blocker rather than shipping a
static-only list. See the new-provider checklist in `docs/runbook.md`.

**CI has three gates. Run all three locally before claiming done.**

```bash
uv run ruff check . && uv run mypy && uv run python -m pytest -q
```

* On a Mac, always `uv run python -m pytest`, never `uv run pytest`: the `pytest` script
  leaks kernel memory until the machine panics, and `tests/macos_launch_guard.py` refuses it.

* **Never run `ruff format .`** — CI only runs `ruff check`, and formatting the tree
  produces an enormous unrelated diff.
* Coverage must stay **≥ 70%**.
* `uv run mypy` is a real gate. Green ruff + pytest locally still fails CI without it.
* Plain pytest selects what CI's release jobs run: it skips `proof_oracle` (over an hour
  of frozen-main differentials; CI shards it) and `provider_health` (live provider state).
  When you touch async settle or billing, run the oracle explicitly:
  `uv run python -m pytest -q -n 4 -m proof_oracle tests/test_async_settle_proof_oracle.py`.

**Run the FULL suite, not just your new file.** Test pollution here is real: this repo has a
module-global `STORE` proxy that forwards via `__getattr__`, and `monkeypatch.setattr(STORE, ...)`
silently poisons later tests (it once broke 136 of them). Patch the backend **class**, not the
proxy. See issue #333.

**A test never judges by real seconds.** A busy runner stops the whole test process for 2 to 7
seconds, so a sleep, a 5 second limit or a stopwatch fails now and then on somebody else's pull
request. Wait for the event itself with `tests/patience.py` (`HANG` only guards against a hang);
to show that something takes time or runs out of it, give the code a clock and move it. Nor does
one judge by today's date, the hour, or a port that was free a moment ago.
`tests/test_no_real_time.py` refuses new ones, and `.github/workflows/stalls.yml` runs a pull
request's changed tests while freezing them. The same, locally:
`uv run python scripts/ci/stalls.py -- uv run python -m pytest -q tests/test_x.py`.

**Rebase before you trust a failure.** `main` moves fast (an hourly price-refresh bot commits
to it). A test failing on your branch and passing on `main` usually means your branch is
stale, not that you broke it.

## Deploys

Joseph's default is to deploy production-bound changes, not stop at local fixes
or an open PR, unless he explicitly asks to hold deployment. Use the reviewed
release workflows and keep their CI, attestation, and rollout gates intact.
Verify the changed behavior and production health after deployment. If a gate
blocks release, investigate it and report the exact blocker; never call a queued
or partially completed rollout deployed.

Pushing to `main` **auto-deploys the control plane to Cloud Run**. It triggers only on:
`src/**`, `scripts/deploy/**`, `frontend/src/**`, `Dockerfile`, `.gcloudignore`,
`pyproject.toml`, `uv.lock`, `.github/workflows/deploy.yml`. Docs-only changes do not deploy.

Runtime config is **config-as-code**: the `ENV_VARS` array in
[`scripts/deploy/rollout.sh`](scripts/deploy/rollout.sh). Setting a Cloud Run env var by hand
is a no-op — the next rollout overwrites it.

**Never** run large unbatched DML against production Spanner during a rolling deploy.

**Read-only is not load-safe.** Never run a statement against production Spanner
unless you can name the primary key or index it seeks on. This holds for every
table, not only `tr_entities`: `LIKE`, `REGEXP_CONTAINS`, a `JSON_VALUE`
predicate, an unfiltered `COUNT(*)` and a whole-table `GROUP BY` each read every
row, at HIGH priority unless you set another.
`LIMIT 5` limits results, not the rows scanned. Do not discover entity kinds with
wildcard `COUNT(*)` queries. Three ad hoc Stripe-ID body searches caused the
September 6 CPU incident; on November 11 pattern searches and a JSON count
over seven tables failed application reads for ten minutes
([note](docs/incidents/2026-11-11-spanner-stolen-token-table-scans.md)). A
whole-table question that ClickHouse cannot answer has no approved path on the
serving instance: ask the operator. Use `python -m scripts.inspect_payment_owner` for
payment ownership; it retrieves the Stripe object and performs at most two
complete-primary-key Spanner reads, at LOW priority, with short deadlines and
no retries. Missing metadata is a stop condition, not permission to full-scan.
Use bounded `SPANNER_SYS` statistics for CPU investigations and ClickHouse for
request analytics. Never loosen the 45% CPU alarm to make operator scans pass.

## Money code

`reserve` / `settle` / `refund` and anything touching credits are the highest-risk code in the
repo. Changes there need a differential or conformance test, never review-by-eye. Analytics is
explicitly *not* worth destabilising money code for — that is why the benchmark analytics outbox
enqueue is best-effort. It rides in the settle commit only on the one-commit happy path, whose
every failure falls back to the durable two-commit settle with that enqueue after the commit, or,
when the attempt lost to the store and the fallback inserted the intent, to the drain.

## Storage backends

`Store` is a Protocol with ~97 methods. Backends must pass
`tests/conformance/` — that suite is the executable contract, and it currently runs `memory`,
`postgres`, and `spanner-pg`. **Do not weaken a conformance test to make a backend pass.**

```bash
docker run -d --rm --name tr-conformance-pg -e POSTGRES_PASSWORD=tr -p 5433:5432 postgres:17
export TR_CONFORMANCE_POSTGRES_DSN=postgresql://postgres:tr@localhost:5433/postgres
```

```bash
docker run -d --rm --name tr-spanner-pg -p 5434:5432 gcr.io/cloud-spanner-pg-adapter/pgadapter-emulator:latest
export TR_CONFORMANCE_SPANNER_PG_DSN=postgresql://localhost:5434/tr-conformance
```

Both need **no cloud credentials**.
