"""scripts/release-gate.sh на одноразовом репозитории: git настоящий, docker подменён."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).parents[1] / "scripts" / "release-gate.sh"

DOCKER = f"""#!{sys.executable}
import os
import sqlite3
import sys
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["FAKE_LOG"])
if args[0] == "build":
    sys.exit(os.environ.get("BUILD_FAIL") == "1")
if args[0] in ("rm", "image"):
    sys.exit(0)
if args[0] != "run":
    sys.exit(0)
if "pytest" in args:
    selection = next((a for a in args if a.startswith("--testmon-")), "")
    with log.open("a") as stream:
        stream.write(selection + "\\n")
    state = Path(next(a for a in args if a.endswith(":/state")).rsplit(":", 1)[0])
    database = state / "testmon.db"
    if not database.exists():
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE test_execution(id INTEGER)")
        connection.commit()
        connection.close()
    cases = "" if os.environ.get("FAKE_EMPTY") == "1" else '<testcase name="ok" classname="tests"/>'
    (state / "pytest.xml").write_text(f"<testsuite>{{cases}}</testsuite>")
    sys.exit(int(os.environ.get("TESTS_EXIT", "0")))
if "ruff" in args:
    sys.exit(int(os.environ.get("RUFF_EXIT", "0")))
if "mypy" in args:
    sys.exit(int(os.environ.get("MYPY_EXIT", "0")))
sys.exit(0)
"""


class Repository:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "repo"
        self.export = root / "export"
        self.log = root / "tests.log"
        self.bin = root / "bin"
        for directory in (self.path, self.bin):
            directory.mkdir()
        (self.bin / "docker").write_text(DOCKER)
        (self.bin / "docker").chmod(0o755)
        self.environment = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root),
            "TMPDIR": str(root),
            "FAKE_LOG": str(self.log),
            "DEPLOY_REPO": str(self.path),
            "DEPLOY_ID": "test",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.git("init", "--quiet")
        self.git("checkout", "--quiet", "-b", "main")
        self.base = self.commit(
            {
                "app.py": "def answer() -> int:\n    return 42\n",
                "tests/conftest.py": "",
                "tests/test_app.py": "def test_ok() -> None:\n    assert True\n",
                "requirements.txt": "fastapi==0.115.5\n",
                "requirements-dev.txt": "pytest==8.3.4\n",
                "pyproject.toml": "[tool.ruff]\nline-length = 100\n",
                "docs/deploy.md": "# deploy\n",
                "README.md": "# project\n",
                "scripts/helper.sh": "#!/usr/bin/env bash\n",
            }
        )
        self.sha = self.base

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.path), *args],
            env=self.environment,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            if name.endswith(".sh"):
                path.chmod(0o755)
        self.git("add", "--", *files)
        self.git("commit", "--quiet", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def changed(self, files: dict[str, str]) -> None:
        self.sha = self.commit(files)
        if self.export.exists():
            shutil.rmtree(self.export)
        shutil.copytree(
            self.path,
            self.export,
            ignore=shutil.ignore_patterns(".git", ".deploy", "__pycache__"),
        )
        gate = self.export / "scripts" / "release-gate.sh"
        gate.write_text(GATE.read_text())
        gate.chmod(0o755)

    def database(self, revision: str) -> Path:
        return self.path / ".deploy" / "testmon" / f"{revision}.db"

    def seed(self, content: str = "test_execution") -> None:
        self.database(self.base).parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database(self.base))
        connection.execute(f"CREATE TABLE {content}(id INTEGER)")
        connection.commit()
        connection.close()

    def gate(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "scripts/release-gate.sh", self.base, self.sha],
            cwd=self.export,
            env={**self.environment, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_runs(self) -> list[str]:
        return self.log.read_text().split() if self.log.exists() else []


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path)


def test_docs_only_skips_tests_with_a_named_reason(repository: Repository) -> None:
    repository.changed({"docs/deploy.md": "# обновлено\n"})

    done = repository.gate()

    assert done.returncode == 0, done.stderr
    assert "pytest пропущен" in done.stdout
    assert repository.test_runs() == []


def test_docs_only_release_keeps_the_database_for_the_next_selection(
    repository: Repository,
) -> None:
    repository.seed()
    repository.changed({"docs/deploy.md": "# обновлено\n"})

    done = repository.gate()

    assert done.returncode == 0, done.stderr
    assert repository.database(repository.sha).exists()


def test_selected_runs_addressed_tests_and_saves_the_database(repository: Repository) -> None:
    repository.seed()
    repository.changed({"app.py": "def answer() -> int:\n    return 43\n"})

    done = repository.gate()

    assert done.returncode == 0, done.stderr
    assert repository.test_runs() == ["--testmon-forceselect"]
    assert repository.database(repository.sha).exists()


def test_empty_selection_is_red(repository: Repository) -> None:
    repository.seed()
    repository.changed({"app.py": "def answer() -> int:\n    return 43\n"})

    done = repository.gate(FAKE_EMPTY="1")

    assert done.returncode != 0
    assert "пустой адресный набор" in done.stderr
    assert not repository.database(repository.sha).exists()


def test_missing_database_is_red_and_names_the_seed_command(repository: Repository) -> None:
    repository.changed({"app.py": "def answer() -> int:\n    return 43\n"})

    done = repository.gate()

    assert done.returncode != 0
    assert f"scripts/release-gate.sh --seed {repository.base}" in done.stderr
    assert repository.test_runs() == []


@pytest.mark.parametrize("damage", ["not a database", "foreign database"])
def test_broken_database_is_red_and_tests_do_not_run(
    repository: Repository, damage: str
) -> None:
    repository.seed("unrelated" if damage == "foreign database" else "test_execution")
    database = repository.database(repository.base)
    if damage == "not a database":
        database.write_bytes(b"garbage" * 1000)
    repository.changed({"app.py": "def answer() -> int:\n    return 43\n"})

    done = repository.gate()

    assert done.returncode != 0
    assert "повреждена" in done.stderr
    assert repository.test_runs() == []


def test_full_set_runs_without_a_testmon_database(repository: Repository) -> None:
    repository.changed({"requirements.txt": "fastapi==0.115.6\n"})

    done = repository.gate()

    assert done.returncode == 0, done.stderr
    assert repository.test_runs() == ["--testmon-noselect"]
    assert repository.database(repository.sha).exists()


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("#!/usr/bin/env bash\n# changed\n", "не исполняемый"),
        ("#!/usr/bin/env bash\nif then\n", "bash -n"),
    ],
    ids=["not executable", "bad syntax"],
)
def test_broken_script_check_fails_the_gate(
    repository: Repository, script: str, message: str
) -> None:
    repository.changed({"scripts/helper.sh": script})
    if message == "не исполняемый":
        (repository.export / "scripts" / "helper.sh").chmod(0o644)

    done = repository.gate()

    assert done.returncode != 0
    assert message in done.stderr
    assert repository.test_runs() == []
