"""Run PR D drain mutations in independent disposable copies; never mutate Git."""
# ruff: noqa: S108 - user-requested disposable cache and evidence paths
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRAIN = 'src/trusted_router/services/settle_outbox_worker.py'
HEALTH = 'src/trusted_router/services/async_settle.py'
TEST = 'tests/test_async_settle_drain.py::'
MUTATIONS = [
    ('done-insert-nonnull-unresolved', 'scripts/deploy/migrate_async_settle_drain_health.sh',
     [("TIMESTAMP '1970-01-01T00:00:00Z'), NULL)) STORED",
       "TIMESTAMP '1970-01-01T00:00:00Z'), created_at)) STORED")],
     TEST + 'test_inserted_done_has_no_unresolved_index_entry'),
    ('publish-health-every-pass', DRAIN,
     [('if claim_health_publish(database, interval):',
       'if True:')], TEST + 'test_health_publish_cadence_across_workers'),
    ('remove-claim-lease-fence', 'src/trusted_router/storage_gcp_settle_outbox.py',
     [("AND status='pending' AND (leased_until IS NULL OR leased_until < @now)",
       "AND status='pending'")], TEST + 'test_concurrent_claims_and_owner_crash_fences'),
    # Purge and reap moved to the scheduler's legacy pass; the worker's pass
    # must never do them, however often it polls.
    ('housekeeping-every-poll', DRAIN,
     [('    outbox = drain.spanner_settle_outbox()\n    limit = max(1, min(int(limit), 500))\n',
       '    outbox = drain.spanner_settle_outbox()\n'
       '    drain.housekeeping(outbox, reap_snapshot_booking_enabled=False)\n'
       '    limit = max(1, min(int(limit), 500))\n')],
     TEST + 'test_housekeeping_only_on_legacy_watchdog'),
    ('publish-without-heartbeat', 'src/trusted_router/storage_gcp_async_admission.py',
     [('worker_heartbeat=time.time(), complete=complete,', 'complete=complete,')],
     TEST + 'test_publish_empty_has_heartbeat'),
    ('stale-health-is-fresh', HEALTH,
     [('observed, heartbeat = value["observed_at"], value["worker_heartbeat"]',
       'observed, heartbeat = wall, value["worker_heartbeat"]')],
     TEST + 'test_health_freshness_matrix'),
    ('claim-over-concurrency-bound', DRAIN,
     [('concurrency = min(settings.settle_outbox_worker_concurrency, settings.settle_outbox_claim_batch)',
       'concurrency = 4')],
     TEST + 'test_claims_never_exceed_running_slots'),
    ('consumer-read-with-admission-off', HEALTH,
     [('if settings.async_settle_admission_enabled:', 'if True:'),
      ('return timed_health_read(backend._database) if settings.async_settle_admission_enabled else None',
       'return timed_health_read(backend._database)')],
     TEST + 'test_consumer_off_no_rpc_and_on_bounded_refresh'),
    # held_back(): the pass budget and the row's lease, read before the
    # apply (and again after a refill attachment).
    ('drop-batch-tail-rule', DRAIN,
     [('        if time.monotonic() >= deadline:\n            return "deadline"\n'
       '        if drain.lease_ran_out(row, dt.datetime.now(dt.UTC)):\n            return "lease"\n', '')],
     TEST + 'test_batch_tail_expired_claim_never_applied'),
    ('drop-batch-tail-deadline', DRAIN,
     [('        if time.monotonic() >= deadline:\n            return "deadline"\n', '')],
     TEST + 'test_batch_tail_expired_claim_never_applied[budget]'),
    ('drop-batch-tail-lease', DRAIN,
     [('        if drain.lease_ran_out(row, dt.datetime.now(dt.UTC)):\n            return "lease"\n', '')],
     TEST + 'test_batch_tail_expired_claim_never_applied[lease]'),
    ('retention-body-clear', 'src/trusted_router/storage_gcp_settle_outbox.py',
     [('terminal_at=@now, settle_body=NULL', 'terminal_at=@now, settle_body=settle_body')],
     'tests/test_async_settle_proof.py::test_four_path_billing_state[component_half_up]'),
    ('generation-future-terminal-at', 'src/trusted_router/storage_gcp_generation_records.py',
     [(') -> DmlStatement:\n    return (\n        "INSERT INTO tr_generation ("',
       ') -> DmlStatement:\n    terminal_at = dt.datetime(2099, 1, 1, tzinfo=dt.UTC)\n'
       '    return (\n        "INSERT INTO tr_generation ("')],
     'tests/test_async_settle_proof_oracle.py::test_frozen_main_complete_entry[inline-no_header_off-settle-component_half_up]'),
    ('sparse-predicate', 'src/trusted_router/storage_gcp_async_admission.py',
     [('WHERE unresolved_at IS NOT NULL ORDER BY', 'WHERE TRUE ORDER BY')],
     'tests/test_async_settle_proof_faults.py::test_fake_rejects_dropped_predicate[sparse]'),
    ('control-kind', 'src/trusted_router/storage_gcp_async_admission.py',
     [('WHERE kind=@kind AND id=@id', 'WHERE id=@id')],
     'tests/test_async_settle_proof_faults.py::test_fake_rejects_dropped_predicate[control_kind]'),
    ('control-id', 'src/trusted_router/storage_gcp_async_admission.py',
     [('WHERE kind=@kind AND id=@id', 'WHERE kind=@kind')],
     'tests/test_async_settle_proof_faults.py::test_fake_rejects_dropped_predicate[control_id]'),

]


def run() -> None:
    results = []
    evidence = Path(os.environ.get('ASYNC_SETTLE_MUTATION_OUTPUT_DIR', '/tmp'))
    evidence.mkdir(parents=True, exist_ok=True)
    # Copies contain the runtime/test dependencies, not an editable install or
    # a Git directory. sys.executable supplies the already-resolved environment.
    with tempfile.TemporaryDirectory(prefix='pr-d-mutations-') as directory:
        root = Path(directory)
        for name, relative, edits, test in MUTATIONS:
            target = root / name
            target.mkdir()
            for folder in ('src', 'tests', 'scripts'):
                shutil.copytree(ROOT / folder, target / folder,
                                ignore=shutil.ignore_patterns('__pycache__', '.pytest_cache'))
            for file in ('pyproject.toml', '.python-version'):
                shutil.copy2(ROOT / file, target / file)
            (target / '.github/workflows').mkdir(parents=True)
            shutil.copy2(ROOT / '.github/workflows/ci.yml', target / '.github/workflows/ci.yml')
            file = target / relative
            text = file.read_text()
            for old, new in edits:
                assert old in text, (name, old)
                text = text.replace(old, new)
            file.write_text(text)
            env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(target / 'src'),
                   'UV_CACHE_DIR': '/tmp/uv', 'RUFF_CACHE_DIR': '/tmp/ruff', 'MYPY_CACHE_DIR': '/tmp/mypy'}
            completed = subprocess.run(  # noqa: S603 - fixed disposable repository/test args
                # -m '' lifts pyproject's marker filter: a selected
                # proof_oracle test is otherwise deselected, not run.
                [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-m', '', '--disable-warnings', test],
                cwd=target, env=env, capture_output=True, text=True, timeout=300,
            )
            log = evidence / f'pr-d-mutation-{name}.log'
            log.write_text(completed.stdout + completed.stderr)
            # Collection/import crashes are not killed mutations. Require the
            # selected test's assertion failure and normal pytest failure code.
            killed = completed.returncode == 1 and 'FAILED ' + test.split('[')[0] in completed.stdout
            result = dict(mutation=name, killed=killed, exit_code=completed.returncode, log=str(log))
            results.append(result)
            print(json.dumps(result), flush=True)
            shutil.rmtree(target)
    (evidence / 'pr-d-mutations.json').write_text(json.dumps(results, indent=2) + '\n')
    assert all(row['killed'] for row in results), results


if __name__ == '__main__':
    run()
