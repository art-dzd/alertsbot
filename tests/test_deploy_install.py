"""scripts/deploy-install.sh на временном git-репо: sudo, systemctl и pip подменены."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "deploy-install.sh"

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

PIP = f"""#!{sys.executable}
import os
import subprocess
import sys
from pathlib import Path

head = subprocess.run(
    ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
).stdout.strip()
with Path(os.environ["FAKE_LOG"]).open("a") as log:
    log.write(f"pip {{head}}\\n")
sys.exit(head == os.environ.get("FAIL_PIP_SHA"))
"""

SYSTEMCTL = """#!/bin/bash
printf 'systemctl %s\\n' "$*" >>"${FAKE_LOG:?}"
"""

INSTALL_UNITS = """#!/usr/bin/env bash
set -euo pipefail
head="$(git rev-parse HEAD)"
switch=no
[[ -z "${DEPLOY_SWITCH_FILE:-}" || ! -s "$DEPLOY_SWITCH_FILE" ]] || switch=yes
printf 'install %s switch=%s\\n' "$head" "$switch" >>"${FAKE_LOG:?}"
systemctl restart alertsbot
[[ "$head" != "${FAIL_INSTALL_SHA:-}" ]]
"""


class Repository:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = root / "repo"
        self.remote = root / "remote.git"
        self.switch = root / "switch"
        self.reason_file = root / "reason"
        self.log = root / "deploy.log"
        self.bin = root / "bin"
        for directory in (self.repo, self.bin):
            directory.mkdir(parents=True)
        self.environment = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "FAKE_LOG": str(self.log),
            "DEPLOY_DIR": str(self.repo),
            "DEPLOY_SWITCH_FILE": str(self.switch),
            "DEPLOY_REASON_FILE": str(self.reason_file),
            "DEPLOY_ID": "test",
            "DEPLOY_PROJECT": "alertsbot",
        }
        for name, body in (("sudo", SUDO), ("pip", PIP), ("systemctl", SYSTEMCTL)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        subprocess.run(
            ["git", "init", "--bare", "--quiet", str(self.remote)],
            env=self.environment,
            check=True,
        )
        self.git("init", "--quiet")
        self.git("checkout", "--quiet", "-b", "main")
        self.git("remote", "add", "origin", str(self.remote))
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "install_units.sh").write_text(INSTALL_UNITS)
        (self.repo / "scripts" / "install_units.sh").chmod(0o755)
        (self.repo / "requirements.txt").write_text("fastapi==0.115.5\n")
        self.previous = self.commit("previous")
        self.base = self.commit("base")
        self.sha = self.commit("sha")
        self.git("push", "--quiet", "origin", "main")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=self.environment,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, content: str) -> str:
        (self.repo / "app.py").write_text(content + "\n")
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", content)
        return self.git("rev-parse", "HEAD")

    def reset(self, revision: str) -> None:
        self.git("reset", "--hard", "--quiet", revision)

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def run(self, action: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        command = ["bash", str(SCRIPT), action, *args]
        return subprocess.run(
            command,
            cwd=self.repo,
            env={**self.environment, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def release(self, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run("release", self.base, self.sha, **env)

    def rollback(self, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run("rollback", DEPLOY_PREVIOUS_SHA=self.base, **env)

    def reason(self) -> str:
        return self.reason_file.read_text() if self.reason_file.exists() else ""

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path)


def test_release_switches_to_the_target_and_records_the_switch(repository: Repository) -> None:
    repository.reset(repository.base)

    done = repository.release()

    assert done.returncode == 0, done.stderr
    assert repository.head() == repository.sha
    assert repository.switch.read_text().strip().isdigit()
    assert f"install {repository.sha} switch=yes" in repository.calls()
    assert repository.reason() == ""


@pytest.mark.parametrize(("failure", "reason"), [("pip", "pip"), ("install", "установка юнитов")])
def test_failed_release_returns_base(
    repository: Repository, failure: str, reason: str
) -> None:
    repository.reset(repository.base)
    env = {"FAIL_PIP_SHA": repository.sha} if failure == "pip" else {
        "FAIL_INSTALL_SHA": repository.sha
    }

    done = repository.release(**env)

    assert done.returncode == 3, done.stderr
    assert repository.head() == repository.base
    assert f"install {repository.base} switch=no" in repository.calls()
    assert len(repository.reason().splitlines()) == 1
    assert reason in repository.reason()


def test_release_without_the_target_in_origin_leaves_base_untouched(
    repository: Repository,
) -> None:
    repository.reset(repository.base)
    repository.git("remote", "set-url", "origin", str(repository.root / "missing.git"))

    done = repository.release()

    assert done.returncode == 3, done.stderr
    assert repository.head() == repository.base
    assert repository.calls() == []
    assert not repository.switch.exists()
    assert "fetch" in repository.reason()


def test_release_refuses_when_head_is_not_base(repository: Repository) -> None:
    repository.reset(repository.sha)

    done = repository.release()

    assert done.returncode == 3, done.stderr
    assert repository.head() == repository.sha
    assert repository.calls() == []
    assert not repository.switch.exists()
    assert "HEAD" in repository.reason()


def test_rollback_returns_the_previous_release(repository: Repository) -> None:
    repository.reset(repository.sha)

    done = repository.rollback()

    assert done.returncode == 0, done.stderr
    assert repository.head() == repository.base
    assert f"install {repository.base} switch=no" in repository.calls()
