"""fs-read seed/apply.sh (US-CLIREG-SHELLUTIL-04 AC-02): the cli row, one manual capability
row with the pinned description and intent_tags, and the warn-and-continue self-check step.

Runs apply.sh against an empty DB and a fixture config.toml in tmp_path; it never touches
the live DB or the live feed. Skips when register_cli.py is absent. Run by explicit path:

    .venv/bin/python -m pytest -q -- fleet-clis/fs-read/tests/test_seed.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SLUG = "fs-read"
DESCRIPTION = "Read-only files: list directory, find files, head, tail, count lines."
INTENT_TAGS = "list,files,find,tail,head,lines,count,directory"

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
APPLY = HERE.parent / "seed" / "apply.sh"
REGISTER = Path(os.environ.get("REGISTER_CLI")
                or Path.home() / "projects" / "00_Governance" / "scripts" / "register_cli.py")

pytestmark = pytest.mark.skipif(not REGISTER.is_file(), reason="register_cli.py not found")

# The adapter's two exit-marker expressions, as fleet-clis/shellutil/tests/test_guard.py writes
# them: the self-check result must not depend on the host's hermes-adapter checkout.
ADAPTER_PATTERNS = ('_A = re.compile(r"^[ \\t]*EXIT=(-?\\d+)[ \\t]*$", re.MULTILINE)\n'
                    '_B = re.compile(r"\\.[ \\t]+EXIT=(-?\\d+)\\s*\\Z")\n')


def test_apply_registers_one_manual_capability_row(tmp_path):
    sys.path.insert(0, str(REPO))
    import core.models  # noqa: F401  registers the tables init_db creates
    from core.store.db import init_db
    db = tmp_path / "reg.db"
    init_db(str(db)).dispose()
    feed = tmp_path / "feed" / "latest.json"
    config = tmp_path / "config.toml"
    config.write_text(f'cli_audit_path = "{feed}"\n')
    adapter = tmp_path / "cli_registry.py"
    adapter.write_text(ADAPTER_PATTERNS)
    hermes_config = tmp_path / "config.yaml"
    hermes_config.write_text("model: x\n")
    env = dict(os.environ, SHELLUTIL_ADAPTER_CLI_REGISTRY=str(adapter),
               SHELLUTIL_HERMES_CONFIG=str(hermes_config))

    r = subprocess.run(["sh", str(APPLY), "--db", str(db), "--config", str(config)],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[-1].startswith("apply: done (health=healthy)"), r.stdout
    assert "apply: self-check: ok" in r.stderr.splitlines(), r.stderr

    con = sqlite3.connect(db)
    try:
        cli = con.execute("SELECT description FROM cli WHERE slug=?", (SLUG,)).fetchall()
        caps = con.execute("SELECT provenance, intent_tags, input_types, output_types, "
                           "side_effect, confidence FROM capability WHERE cli_slug=?",
                           (SLUG,)).fetchall()
    finally:
        con.close()
    assert cli == [(DESCRIPTION,)]
    assert caps == [("manual", INTENT_TAGS, "", "text", "none", "declared")]
    entries = json.loads(feed.read_text())["clis"]
    assert [e["description"] for e in entries if e["slug"] == SLUG] == [DESCRIPTION]
