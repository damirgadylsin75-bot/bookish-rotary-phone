#!/usr/bin/env bash
#
# Развёртывание Telegram-бота на VPS (Ubuntu/Debian, Docker).
#
#   bash deploy.sh                  собрать и запустить
#   bash deploy.sh --logs           запустить и смотреть логи
#   bash deploy.sh --install-docker поставить Docker, если его нет
#   bash deploy.sh --down           остановить и удалить контейнер
#   bash deploy.sh --help           эта справка
#
# Скрипт идемпотентный: его можно запускать повторно после git pull.

set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

INSTALL_DOCKER=0
FOLLOW_LOGS=0
STOP=0

log()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'HELP'
Развёртывание Telegram-бота на VPS.

  bash deploy.sh                  собрать и запустить
  bash deploy.sh --logs           запустить и смотреть логи
  bash deploy.sh --install-docker поставить Docker, если его нет
  bash deploy.sh --down           остановить и удалить контейнер
  bash deploy.sh --help           эта справка

Перед запуском можно передать секреты через переменные окружения:
  BOT_TOKEN=123456:AA... DEEPSEEK_API_KEY=sk-... bash deploy.sh
Иначе скрипт спросит их и запишет в .env (chmod 600).
HELP
}

for arg in "$@"; do
  case "$arg" in
    --install-docker) INSTALL_DOCKER=1 ;;
    --logs) FOLLOW_LOGS=1 ;;
    --down) STOP=1 ;;
    -h|--help) usage; exit 0 ;;
    *) fail "Неизвестный аргумент: $arg (см. --help)" ;;
  esac
done

install_docker() {
  if command -v docker >/dev/null 2>&1; then
    return 0
  fi
  if [[ $INSTALL_DOCKER -ne 1 ]]; then
    fail "Docker не установлен. Запусти: bash deploy.sh --install-docker"
  fi
  log "Устанавливаю Docker..."
  command -v curl >/dev/null 2>&1 || fail "Нужен curl для установки Docker."
  if command -v apt-get >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
  else
    fail "Автоустановка поддерживается только на Debian/Ubuntu. Установи Docker вручную."
  fi
  systemctl enable --now docker >/dev/null 2>&1 || true
}

check_docker() {
  command -v docker >/dev/null 2>&1 || fail "Docker не найден."
  docker compose version >/dev/null 2>&1 \
    || fail "Нужен Docker Compose v2 (команда «docker compose»). Обнови Docker."
  if ! docker info >/dev/null 2>&1; then
    fail "Нет доступа к Docker. Запусти скрипт с sudo или добавь пользователя в группу docker."
  fi
}

set_env() {
  local key="$1" value="$2" file="$3" escaped
  if grep -qE "^${key}=" "$file"; then
    escaped=$(printf '%s' "$value" | sed -e 's/[\\&|]/\\&/g')
    sed -i "s|^${key}=.*|${key}=${escaped}|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >> "$file"
  fi
}

ensure_env_file() {
  if [[ ! -f .env ]]; then
    [[ -f .env.example ]] || fail "Не найден .env.example — запусти скрипт из папки проекта."
    cp .env.example .env
    log "Создан .env из .env.example"
  fi

  local token="${BOT_TOKEN:-${TELEGRAM_BOT_TOKEN:-}}"
  local api_key="${DEEPSEEK_API_KEY:-${LLM_API_KEY:-}}"
  local base_url="${DEEPSEEK_BASE_URL:-${LLM_BASE_URL:-}}"
  local model="${DEEPSEEK_MODEL:-${LLM_MODEL:-}}"

  # Если переменные не переданы, берём уже сохранённые значения из .env,
  # чтобы повторный деплой не спрашивал секреты заново.
  if [[ -z "$token" ]]; then
    token=$(sed -n 's/^BOT_TOKEN=//p' .env | head -n1) || true
  fi
  if [[ -z "$api_key" ]]; then
    api_key=$(sed -n 's/^DEEPSEEK_API_KEY=//p' .env | head -n1) || true
  fi
  if [[ -z "$api_key" ]]; then
    api_key=$(sed -n 's/^LLM_API_KEY=//p' .env | head -n1) || true
  fi

  if [[ -z "$token" ]]; then
    read -r -p "Telegram BOT_TOKEN (из @BotFather): " token || true
  fi
  [[ -n "$token" ]] || fail "BOT_TOKEN обязателен."
  [[ "$token" == *:* ]] || warn "BOT_TOKEN не похож на токен BotFather (нет двоеточия)."

  if [[ -z "$api_key" ]]; then
    read -r -s -p "Ключ API модели (DEEPSEEK_API_KEY или LLM_API_KEY): " api_key || true
    echo
  fi
  [[ -n "$api_key" ]] || fail "DEEPSEEK_API_KEY обязателен."

  set_env BOT_TOKEN "$token" .env
  set_env DEEPSEEK_API_KEY "$api_key" .env
  if [[ -n "$base_url" ]]; then
    set_env DEEPSEEK_BASE_URL "$base_url" .env
  fi
  if [[ -n "$model" ]]; then
    set_env DEEPSEEK_MODEL "$model" .env
  fi
  if [[ -n "${BOT_NAME:-}" ]]; then
    set_env BOT_NAME "$BOT_NAME" .env
  fi
  chmod 600 .env
}

main() {
  install_docker
  check_docker

  if [[ $STOP -eq 1 ]]; then
    log "Останавливаю контейнер"
    if [[ -f .env ]]; then
      docker compose down
    else
      # Без .env compose не сможет разобрать сервис — просто удаляем контейнер.
      docker rm -f pops-bot >/dev/null 2>&1 || true
    fi
    log "Готово."
    exit 0
  fi

  ensure_env_file

  log "Собираю образ и запускаю контейнер (первый раз — пару минут)"
  docker compose up -d --build

  echo
  docker compose ps
  echo

  if [[ $FOLLOW_LOGS -eq 1 ]]; then
    log "Логи (Ctrl+C — выйти, бот продолжит работать)"
    docker compose logs -f --tail=100
  else
    log "Готово. Логи: docker compose logs -f --tail=100"
    log "Статус: docker compose ps"
    log "Остановка: bash deploy.sh --down"
  fi
}

main
