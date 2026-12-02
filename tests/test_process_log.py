"""scripts/process-log: какие файлы журнала и какие записи читаются на хосте."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "process-log"
SINCE = 1_800_000_000

SYSTEMCTL = """#!/bin/bash
case "$1" in
  is-active) exit "${FAKE_ACTIVE:-0}" ;;
  show) printf '%s\\n' "${FAKE_INVOCATION-alertsbot-invocation}" ;;
  *) exit 1 ;;
esac
"""
SUDO = """#!/bin/bash
while [[ $# -gt 0 ]]; do
  case "$1" in
    -n) shift ;;
    -u) shift 2 ;;
    *) break ;;
  esac
done
exec "$@"
"""


def run(
    root: Path, process: str = "alertsbot", active: str = "0", invocation: str | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = root / "bin"
    journal = root / "journal"
    bin_dir.mkdir()
    journal.mkdir()
    arguments = root / "journalctl.args"
    journalctl = (
        f'#!/bin/bash\nprintf "%s\\n" "$@" >{shlex.quote(str(arguments))}\necho record\n'
    )
    stubs = {
        "systemctl": SYSTEMCTL,
        "sudo": SUDO,
        "journalctl": journalctl,
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    for name, modified in (
        ("system.journal", SINCE + 60),
        ("system@covers-window.journal", SINCE + 1),
        ("system@closed-before.journal", SINCE - 1),
        ("user-1000.journal", SINCE + 60),
    ):
        (journal / name).touch()
        os.utime(journal / name, (modified, modified))
    environment = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "JOURNAL_DIR": str(journal),
        "FAKE_ACTIVE": active,
        "FAKE_INVOCATION": invocation if invocation is not None else "alertsbot-invocation",
    }
    done = subprocess.run(
        ["bash", str(SCRIPT), str(SINCE), process],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return done, arguments.read_text().splitlines() if arguments.exists() else []


def test_reads_only_journal_files_of_the_window_and_the_current_invocation(tmp_path: Path) -> None:
    done, arguments = run(tmp_path)

    assert (done.returncode, done.stdout) == (0, "record\n"), done.stderr
    journal = tmp_path / "journal"
    assert sorted(a for a in arguments if a.startswith("--file=")) == [
        f"--file={journal}/system.journal",
        f"--file={journal}/system@covers-window.journal",
    ]
    assert "_SYSTEMD_INVOCATION_ID=alertsbot-invocation" in arguments
    assert f"--since=@{SINCE}" in arguments
    assert "--output=cat" in arguments
    assert "--quiet" in arguments
    assert "--no-pager" in arguments


@pytest.mark.parametrize("active", ["1", "3"])
def test_stopped_service_fails_without_reading_the_journal(tmp_path: Path, active: str) -> None:
    done, arguments = run(tmp_path, active=active)

    assert done.returncode != 0
    assert arguments == []


def test_unknown_invocation_fails_without_reading_the_journal(tmp_path: Path) -> None:
    done, arguments = run(tmp_path, invocation="")

    assert done.returncode != 0
    assert arguments == []


def test_other_process_name_fails_without_reading_the_journal(tmp_path: Path) -> None:
    done, arguments = run(tmp_path, process="web")

    assert done.returncode != 0
    assert arguments == []
