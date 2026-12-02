#!/usr/bin/env bash
# Гейт выпуска alertsbot (infra/docs/deploy.md):
#   release-gate.sh BASE SHA — из корня экспорта SHA на web;
#   release-gate.sh --seed REF — вручную из рабочей копии: полный прогон ради базы testmon релиза REF;
#   release-gate.sh --classify — по именам изменённых файлов на stdin: docs, selected или full и причина.
set -Eeuo pipefail

DATABASES_KEPT=10
BASE_IMAGE=python:3.10.12-slim

say() {
    echo "gate: $*"
}

stop() {
    say "$*" >&2
    exit 1
}

# Полный набор — только по этому списку; правки остальных .py отбирает testmon.
classify() {
    local file mode=docs why=
    while IFS= read -r file; do
        case "$file" in
            "" | docs/* | backlog/* | *.md) ;;
            tests/conftest.py) why="общие фикстуры: $file" ;;
            requirements*.txt | pyproject.toml) why="зависимости и настройки: $file" ;;
            *.py) mode=selected ;;
            *) why="файл не .py: $file" ;;
        esac
        [[ -z "$why" ]] || { mode=full; break; }
    done
    echo "$mode${why:+ $why}"
}

run() {
    docker run --rm --label "deploy.gate=$id" --name "$container" --cpus 4 \
        --user "$(id -u):$(id -g)" --env HOME=/tmp \
        --volume "$tree:/app:ro" --volume "$work/state:/state" --workdir /app "$@"
}

build_image() {
    mkdir -p "$work/image"
    cat >"$work/image/Dockerfile" <<EOF
FROM $BASE_IMAGE
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# git нужен тестам скриптов: они гоняют установку на одноразовом репозитории.
RUN apt-get update \\
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git \\
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
RUN python -m pip install --no-cache-dir -r requirements-dev.txt
EOF
    docker build --quiet --file "$work/image/Dockerfile" --tag "$image" "$tree"
}

run_tests() { # аргумент отбора testmon; код 5 — не выполнен ни один тест
    local status=0
    rm -f "$work/state/pytest.xml"
    run --env TESTMON_DATAFILE=/state/testmon.db "$image" \
        python -m pytest -p no:cacheprovider --junitxml=/state/pytest.xml "$1" || status=$?
    [[ "$status" == 0 ]] || return "$status"
    python3 -I - "$work/state/pytest.xml" <<'PY' || return $?
import sys
from xml.etree import ElementTree

if next(ElementTree.parse(sys.argv[1]).iter("testcase"), None) is None:
    sys.exit(5)
PY
    # testmon может оставить данные в WAL: без checkpoint копия базы неполна.
    python3 -I - "$work/state/testmon.db" <<'PY' || return $?
import sqlite3
import sys

database = sqlite3.connect(sys.argv[1])
busy = database.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
database.close()
raise SystemExit(busy)
PY
}

# На испорченной базе testmon молча начал бы с нуля. Проверяется копия: открытие меняет файл.
database_ok() { # файл
    cp "$1" "$work/database-check.db"
    python3 -I - "$work/database-check.db" <<'PY'
import sqlite3
import sys

try:
    database = sqlite3.connect(sys.argv[1])
    intact = database.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    known = database.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'test_execution'"
    ).fetchone()
    database.close()
except sqlite3.Error:
    sys.exit(1)
sys.exit(not (intact and known))
PY
}

save_database() { # файл SHA [база стоящего релиза]
    local database=$1 revision=$2 keep=${3:-}
    [[ -s "$database" ]] || stop "нет базы testmon после тестов"
    mkdir -p "$databases"
    cp "$database" "$databases/$revision.db.$id"
    mv "$databases/$revision.db.$id" "$databases/$revision.db"
    find "$databases" -name '*.db' ! -name "${keep:+$keep.db}" ! -name "$revision.db" \
        -printf '%T@ %p\n' | sort -rn |
        tail -n "+$((DATABASES_KEPT + 1))" | cut -d' ' -f2- | xargs -r -d '\n' rm --
}

# Все скрипты репозитория исполняемые; shell-скрипты ещё и разбираются bash -n.
check_scripts() {
    local script first
    for script in scripts/*; do
        [[ -f "$script" ]] || continue
        [[ -x "$script" ]] || stop "$script не исполняемый"
        first=$(head -n 1 "$script") || continue
        case "$first" in
            *bash* | *'/sh') bash -n "$script" || stop "$script: bash -n не прошёл" ;;
        esac
    done
}

if [[ "${1:-}" == --classify ]]; then
    [[ $# == 1 ]] || exit 2
    classify
    exit
fi
case "${1:-}" in
    --seed) [[ $# == 2 ]] || stop "нужен REF" ;;
    *) [[ $# == 2 ]] || stop "нужны BASE и SHA или --seed REF" ;;
esac

repo="${DEPLOY_REPO:-$(git rev-parse --show-toplevel)}"
databases="$repo/.deploy/testmon"
id="${DEPLOY_ID:-manual-$$}"
image="alertsbot-gate:$id"
container="alertsbot-gate-$id"
work=$(mktemp -d)
cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker image rm "$image" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
mkdir -p "$work/state"

if [[ "$1" == --seed ]]; then
    sha="$(git -C "$repo" rev-parse --verify "$2^{commit}")"
    mkdir "$work/source"
    git -C "$repo" archive "$sha" | tar -x -C "$work/source"
    tree=$(cd "$work/source" && pwd -P)
    say "сборка тестового образа"
    build_image
    status=0
    run_tests --testmon-noselect || status=$?
    [[ "$status" != 5 ]] || stop "пустой полный набор: в репозитории нет тестов"
    [[ "$status" == 0 ]] || stop "тесты не прошли: код $status"
    save_database "$work/state/testmon.db" "$sha"
    say "база testmon релиза $sha записана"
    exit 0
fi

base="$1" sha="$2" tree=$(pwd -P)
changed="$(git -C "$repo" -c core.quotepath=false diff --name-only --no-renames "$base" "$sha")" ||
    stop "не прочитал изменения $base..$sha"
read -r mode why <<<"$(classify <<<"$changed")"
if [[ "$mode" == selected ]]; then
    seed="засей её — scripts/release-gate.sh --seed $base"
    [[ -s "$databases/$base.db" ]] || stop "нет базы testmon для стоящего $base: $seed"
    database_ok "$databases/$base.db" || stop "база testmon для $base повреждена: $seed"
fi

say "скрипты"
check_scripts
say "сборка тестового образа"
build_image
say "ruff"
run "$image" python -m ruff check --no-cache .
say "mypy"
run "$image" python -m mypy --no-incremental

say "тесты: $mode${why:+ — $why}"
case "$mode" in
    docs)
        say "pytest пропущен: изменены только документы и карточки"
        # База BASE годится и SHA: иначе следующий адресный релиз потребует ручной --seed.
        [[ ! -s "$databases/$base.db" ]] || save_database "$databases/$base.db" "$sha" "$base"
        ;;
    selected)
        cp "$databases/$base.db" "$work/state/testmon.db"
        status=0
        run_tests --testmon-forceselect || status=$?
        case "$status" in
            0) save_database "$work/state/testmon.db" "$sha" "$base" ;;
            5) stop "пустой адресный набор: правку .py не проверяет ни один тест" ;;
            *) stop "тесты не прошли: код $status" ;;
        esac
        ;;
    full)
        status=0
        run_tests --testmon-noselect || status=$?
        [[ "$status" != 5 ]] || stop "пустой полный набор: в репозитории нет тестов"
        [[ "$status" == 0 ]] || stop "тесты не прошли: код $status"
        save_database "$work/state/testmon.db" "$sha" "$base"
        ;;
    *) stop "неизвестный режим отбора: $mode" ;;
esac
