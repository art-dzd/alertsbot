#!/usr/bin/env bash
# Установка alertsbot по контракту infra/docs/deploy.md:
#   deploy-install.sh release BASE SHA | deploy-install.sh rollback
# Коды: 0 — переключил, 3 — стоит BASE, другой — неизвестно.
# Файлы ставит git в самом /alertsbot: каталог остаётся клоном, откат идёт без сети и без git clean.
set -Eeuo pipefail

GIT_TIMEOUT=120
PIP_TIMEOUT=300
INSTALL_TIMEOUT=120
dir="${DEPLOY_DIR:?}"
reason_file="${DEPLOY_REASON_FILE:-}"

usage() {
    echo "Использование: deploy-install.sh release BASE SHA | deploy-install.sh rollback" >&2
    exit 2
}

# Причина уходит в историю выкладок: без значений настроек и текста логов.
reason() {
    echo "$*" >&2
    [[ -z "$reason_file" ]] || printf '%s\n' "$*" >"$reason_file"
}

alertsbot() {
    sudo -n -u alertsbot "$@"
}

current_head() {
    alertsbot timeout -s KILL 30 git -C "$dir" rev-parse HEAD
}

tracked_changes() {
    alertsbot timeout -s KILL 30 git -C "$dir" status --porcelain --untracked-files=no
}

reset_to() { # SHA
    alertsbot timeout -s KILL 60 git -C "$dir" reset --hard "$1"
}

install_dependencies() {
    (cd "$dir" && alertsbot env "PATH=$dir/.venv/bin:$PATH" \
        timeout -s KILL "$PIP_TIMEOUT" pip install -q --disable-pip-version-check -r requirements.txt)
}

install_units() {
    (cd "$dir" && timeout -s KILL "$INSTALL_TIMEOUT" bash scripts/install_units.sh)
}

# Любой сбой release возвращает BASE целиком. Неудачный возврат — код 1, а не 3 и не 4:
# что стоит на хосте, неизвестно.
restore_base() { # причина BASE
    reason "$1"
    # Момент переключения относится к сорванному релизу: BASE проверяется по началу установки.
    [[ -z "${DEPLOY_SWITCH_FILE:-}" ]] || rm -f "$DEPLOY_SWITCH_FILE"
    reset_to "$2" || {
        reason "$1; возврат BASE не прошёл"
        exit 1
    }
    [[ "$(current_head)" == "$2" ]] || {
        reason "$1; возврат BASE не прошёл"
        exit 1
    }
    install_dependencies || {
        reason "$1; возврат BASE не прошёл"
        exit 1
    }
    install_units || {
        reason "$1; возврат BASE не прошёл"
        exit 1
    }
    exit 3
}

release() { # BASE SHA
    local base=$1 sha=$2 current changes switch="${DEPLOY_SWITCH_FILE:-}"
    current="$(current_head)" || {
        reason "не прочитал HEAD в $dir"
        exit 3
    }
    # Ровно BASE и чистое дерево: чужие правки не должны попасть в выпуск или пропасть при reset.
    [[ "$current" == "$base" ]] || {
        reason "HEAD в $dir не BASE: $current"
        exit 3
    }
    changes="$(tracked_changes)" || {
        reason "не проверил изменения в $dir"
        exit 3
    }
    [[ -z "$changes" ]] || {
        reason "в $dir изменены отслеживаемые файлы"
        exit 3
    }
    [[ -n "$switch" ]] || {
        reason "не задан DEPLOY_SWITCH_FILE"
        exit 1
    }
    # До reset файлы и venv не тронуты: стоит BASE, возвращать и перезапускать нечего.
    alertsbot timeout -s KILL "$GIT_TIMEOUT" git -C "$dir" fetch --quiet --prune origin || {
        reason "git fetch не прошёл"
        exit 3
    }
    alertsbot timeout -s KILL 30 git -C "$dir" cat-file -e "$sha^{commit}" 2>/dev/null || {
        reason "в origin нет $sha"
        exit 3
    }
    reset_to "$sha" || restore_base "git reset --hard $sha не прошёл" "$base"
    [[ "$(current_head)" == "$sha" ]] || restore_base "после reset HEAD не $sha" "$base"
    install_dependencies || restore_base "pip install не прошёл" "$base"
    # Момент переключения записывается прямо перед рестартом: с него проверяется журнал.
    date +%s >"$switch" || restore_base "не записал момент переключения" "$base"
    install_units || restore_base "установка юнитов не прошла" "$base"
}

rollback() {
    local previous="${DEPLOY_PREVIOUS_SHA:?}"
    reset_to "$previous" || {
        reason "не вернул $previous"
        exit 1
    }
    [[ "$(current_head)" == "$previous" ]] || {
        reason "после reset HEAD не $previous"
        exit 1
    }
    install_dependencies || {
        reason "pip install не прошёл"
        exit 1
    }
    install_units || {
        reason "установка юнитов не прошла"
        exit 1
    }
}

case "${1:-}" in
    release)
        [[ $# == 3 ]] || usage
        release "$2" "$3"
        ;;
    rollback)
        [[ $# == 1 ]] || usage
        rollback
        ;;
    *) usage ;;
esac
