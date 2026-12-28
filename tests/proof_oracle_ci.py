"""Keep marker selection and the dedicated workflow's file scope in agreement."""
import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def proof_oracle_job():
    return yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']['proof-oracle']


def proof_oracle_command(job):
    commands = [shlex.split(step['run']) for step in job['steps']
                if 'uv run pytest' in step.get('run', '')]
    assert len(commands) == 1
    return commands[0]


def proof_oracle_files(job):
    """The files the shards divide: what the planner's step names."""
    plans = [line for step in job['steps'] for line in step.get('run', '').splitlines()
             if line.startswith('files=$(') and ' --shard ' in line]
    assert len(plans) == 1
    return [name.rstrip(')') for name in plans[0].split() if name.startswith('tests/')]


def check_proof_oracle_paths(paths):
    files = {ROOT / name for name in proof_oracle_files(proof_oracle_job())}
    assert files and all(path.is_file() for path in files)
    missing = set(paths) - files
    assert not missing, f'proof_oracle tests missing from dedicated CI job: {sorted(missing)}'
