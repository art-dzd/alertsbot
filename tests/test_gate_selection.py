"""Список причин полного набора в scripts/release-gate.sh."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

GATE = Path(__file__).parents[1] / "scripts" / "release-gate.sh"


@pytest.mark.parametrize(
    ("changed", "mode"),
    [
        ([], "docs"),
        (["README.md", "docs/deploy.md", "backlog/tasks/task-1 - задача.md"], "docs"),
        (["docs/example.py"], "docs"),
        (["alertsbot/app.py", "tests/test_app_notify.py"], "selected"),
        (["alertsbot/app.py", "docs/deploy.md"], "selected"),
        (["tests/conftest.py"], "full"),
        (["requirements.txt"], "full"),
        (["requirements-dev.txt"], "full"),
        (["pyproject.toml"], "full"),
        (["scripts/process-log"], "full"),
        (["scripts/release-gate.sh", "alertsbot/app.py"], "full"),
        (["systemd/alertsbot.service"], "full"),
        (["deploy.conf"], "full"),
        ([".gitignore"], "full"),
        (["README"], "full"),
        (["alertsbot/app.py", "requirements-dev.txt"], "full"),
    ],
)
def test_changed_files_choose_the_test_set(changed: list[str], mode: str) -> None:
    done = subprocess.run(
        ["bash", str(GATE), "--classify"],
        input="".join(f"{name}\n" for name in changed),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert done.stdout.split()[0] == mode
