"""deploy/devbox-backup.sh, run against dummy folders with fake ssh/scp."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "deploy" / "devbox-backup.sh"


@pytest.fixture()
def run(tmp_path):
    root = tmp_path / "NOVA_Project_backups"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ssh").write_text('#!/bin/bash\nexit "${FAKE_SSH_RC:-0}"\n')
    # the last argument is the destination, the one before it the remote path
    (bin_dir / "scp").write_text(
        '#!/bin/bash\nsrc="${@: -2:1}"\n'
        '[ -n "$FAKE_SCP_FAIL" ] && [[ "$src" == *"$FAKE_SCP_FAIL" ]] && exit 1\n'
        'printf "%s" "${FAKE_DATA-data}" > "${@: -1}"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)

    def _run(**env):
        r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=30,
                           env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path), **env})
        return r
    _run.root = root
    return _run


def _good(root, name):
    d = root / name
    d.mkdir()
    (d / "nova_history.db").write_text("db")
    (d / ".env").write_text("env")


def _names(root):
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def test_empty_folders_do_not_push_out_good_backups(run):
    for i in range(1, 6):
        _good(run.root, f"2020-01-0{i}")
    for i in range(10, 30):
        (run.root / f"2020-02-{i}").mkdir()
    before = _names(run.root)
    assert run().returncode == 0
    after = _names(run.root)
    assert set(before) <= set(after) and len(after) == len(before) + 1


def test_prunes_only_beyond_14_good(run):
    for i in range(10, 25):          # 15 good + today's = 16
        _good(run.root, f"2020-01-{i}")
    (run.root / "2020-01-01").mkdir()
    assert run().returncode == 0
    names = _names(run.root)
    assert "2020-01-10" not in names and "2020-01-11" not in names
    assert "2020-01-12" in names and "2020-01-01" in names
    assert len(names) == 15          # 14 good + the untouched empty one


@pytest.mark.parametrize("env", [
    {"FAKE_SSH_RC": "255"}, {"FAKE_SCP_FAIL": "nova_db_snapshot.db"},
    {"FAKE_SCP_FAIL": ".env"}, {"FAKE_DATA": ""},
])
def test_failed_run_leaves_nothing_behind_and_prunes_nothing(run, env):
    for i in range(10, 30):
        _good(run.root, f"2020-01-{i}")
    before = _names(run.root)
    assert run(**env).returncode != 0
    assert _names(run.root) == before
    assert not (run.root / ".last-backup").exists()


def test_missing_vault_is_not_fatal(run):
    assert run(FAKE_SCP_FAIL="vault.enc").returncode == 0
    (d,) = [p for p in run.root.iterdir() if p.is_dir()]
    assert {p.name for p in d.iterdir()} == {"nova_history.db", ".env", "providers.json"}
