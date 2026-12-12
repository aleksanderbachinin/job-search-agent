#!/usr/bin/env bash
# Забирает свежий ночной бэкап агента с сервера на этот Mac.
# launchd (agent/launchd/backup-pull.plist.template) запускает скрипт каждые 15 минут, он сам решает,
# нужна ли работа: свежая копия уже есть или крышка закрыта, значит выходит молча.
# Можно и руками: ./backup_pull.sh
#
# Ключ ~/.ssh/id_ed25519_jobagent_backup без пароля, на сервере он ограничен командой
# /usr/local/bin/jobagent-backup-send: может только отдать последний архив.
# Архивы: agent/data/backups/, имя по времени бэкапа на сервере (UTC), хранятся 30 последних.

set -uo pipefail

HOST=root@138.249.207.239
KEY="$HOME/.ssh/id_ed25519_jobagent_backup"
DEST="${BACKUP_DEST:-$(cd "$(dirname "$0")" && pwd)/agent/data/backups}"
KEEP=30
TRIES=4
PAUSE="${RETRY_PAUSE:-20}"  # после открытия крышки сеть поднимается не сразу
ALERT_DAYS=2
DAY=86400

# Проснулся ли Mac полностью. С закрытой крышкой он просыпается на несколько секунд без графики, и SSH
# не успевает. Та же проверка, что fully_awake() в jobagent/chrome_worker.py: не узнали, считаем, что да.
fully_awake() {
  local state
  state=$(pmset -g systemstate 2>/dev/null | grep 'Current System Capabilities are:') || return 0
  [[ "$state" == *Graphics* ]]
}

newest_copy() {  # время самой свежей копии, 0 если копий нет
  local newest
  newest=$(stat -f %m "$DEST"/jobagent-*.tar.gz 2>/dev/null | sort -n | tail -1)
  echo "${newest:-0}"
}

# Скачивает и проверяет архив. При неудаче причина в REASON, в DEST ничего не остаётся.
pull() {
  rm -rf "$CHECK"/*
  # -F none и IdentityAgent=none: иначе ssh берёт из ~/.ssh/config и агента основной ключ root,
  # сервер пускает с ним в обычную сессию и вместо архива приходит её приветствие.
  if ! ssh -F none -T -i "$KEY" -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes \
      -o ConnectTimeout=20 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
      "$HOST" > "$TMP" 2> "$CHECK/ssh.err" < /dev/null; then
    REASON=$(tail -1 "$CHECK/ssh.err"); REASON="${REASON:-ssh оборвался}"
    return 1
  fi
  if ! gzip -t "$TMP" 2>/dev/null || ! tar -xzf "$TMP" -C "$CHECK" ./jobagent.sqlite3 2>/dev/null; then
    REASON="архив битый или неполный ($(stat -f %z "$TMP") байт)"
    return 1
  fi
  MADE_AT=$(stat -f %m "$CHECK/jobagent.sqlite3")
  if [ "$(sqlite3 "$CHECK/jobagent.sqlite3" 'pragma integrity_check' 2>/dev/null)" != ok ]; then
    REASON="integrity_check не прошёл"
    return 1
  fi
  COUNT=$(sqlite3 "$CHECK/jobagent.sqlite3" 'select count(*) from vacancies' 2>/dev/null)
  if [ "${COUNT:-0}" -eq 0 ]; then
    REASON="в базе нет вакансий"
    return 1
  fi
}

fail() {
  local last now age text
  last=$(newest_copy); now=$(date +%s); age=$(( (now - last) / DAY ))
  if [ "$last" = 0 ]; then text="копий на Mac нет"; else text="последняя копия от $(date -r "$last" '+%F %H:%M'), дней назад: $age"; fi
  echo "$(date '+%F %T') ✗ $REASON; $text" >&2
  if [ "$age" -ge "$ALERT_DAYS" ] && [ "$(cat "$DEST/.alerted" 2>/dev/null)" != "$(date +%F)" ]; then
    osascript -e "display notification \"Не скачивается на Mac: $text. Лог: ~/Library/Logs/jobagent-backup-pull.log\" with title \"Бэкап агента поиска работы\"" >/dev/null 2>&1 \
      && date +%F > "$DEST/.alerted"
  fi
  exit 1
}

mkdir -p "$DEST" || exit 1
find "$DEST" -name '.pull-*' -mmin +60 -delete  # остатки запуска, который убили на середине

# Сервер делает бэкап в 03:30 UTC. DUE: время последнего, который уже должен быть, с запасом полчаса.
DUE=$(( ($(date +%s) - 4 * 3600) / DAY * DAY + 3 * 3600 + 1800 ))
if [ "$(newest_copy)" -ge "$DUE" ]; then
  [ -t 1 ] && echo "Свежая копия уже есть: $(ls -1t "$DEST"/jobagent-*.tar.gz | head -1)"
  exit 0
fi

TMP="$DEST/.pull-$$.tar.gz"
CHECK=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP" "$CHECK"' EXIT
REASON=

for ((try = 1; try <= TRIES; try++)); do
  fully_awake || exit 0
  pull && break
  [ "$try" -lt "$TRIES" ] || fail
  sleep "$PAUSE"
done

FILE="$DEST/jobagent-$(date -u -r "$MADE_AT" +%Y%m%d-%H%M).tar.gz"
touch -r "$CHECK/jobagent.sqlite3" "$TMP" && mv "$TMP" "$FILE" || { REASON="не удалось сохранить $FILE"; fail; }
if [ "$MADE_AT" -lt "$DUE" ]; then
  REASON="на сервере нет свежего бэкапа, отдал от $(date -r "$MADE_AT" '+%F %H:%M')"
  fail
fi
ls -1t "$DEST"/jobagent-*.tar.gz | tail -n +$((KEEP + 1)) | while IFS= read -r old; do rm -f "$old"; done
echo "$(date '+%F %T') ✓ $FILE, вакансий $COUNT"
