#!/usr/bin/env bash
# Устанавливает новый runtime как launchd-службы пользователя на macOS.
# Требует заполненный .env (scripts/setup.py) и .venv с зависимостями.
set -euo pipefail
cd "$(dirname "$0")/.."
project_dir="$(pwd)"
label_prefix="com.zakupki-agent"
agents="$HOME/Library/LaunchAgents"
logs="$project_dir/data/logs"

[[ -f .env ]] || { echo 'Нет .env. Сначала: .venv/bin/python scripts/setup.py'; exit 1; }
[[ -x .venv/bin/python ]] || { echo 'Нет .venv. Сначала: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt'; exit 1; }
mkdir -p "$agents" "$logs"

# Один бот на токен. Этот скрипт останавливает только свои службы
# com.zakupki-agent-*, ниже по файлу. Чужие метки launchd не трогает.

ENV_WRAPPER="$project_dir/scripts/run.sh"
write_wrapped() {
  local name="$1"; shift
  local plist="$agents/$label_prefix-$name.plist"
  local args=""
  for a in "$@"; do args+="    <string>$a</string>"$'\n'; done
  cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label_prefix-$name</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$ENV_WRAPPER</string>
$args  </array>
  <key>WorkingDirectory</key><string>$project_dir</string>
  <key>StandardOutPath</key><string>$logs/$name.log</string>
  <key>StandardErrorPath</key><string>$logs/$name.log</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$UID/$label_prefix-$name" 2>/dev/null || true
  sleep 0.5
  # bootstrap иногда отвечает I/O error сразу после bootout: повторяем.
  for attempt in 1 2 3; do
    if launchctl bootstrap "gui/$UID" "$plist" 2>/dev/null; then break; fi
    sleep 1
    if [[ $attempt == 3 ]]; then launchctl kickstart -k "gui/$UID/$label_prefix-$name" 2>/dev/null || true; fi
  done
  echo "Запущена служба: $label_prefix-$name"
}

# Режим «только по кнопке»: коллекторы не запускаются автоматически.
# Сбор идёт через кнопку «🔄 Собрать сейчас» / команду `refresh`.
for name in collect-mos collect-eis collect-etpgpb collect-tektorg collect-otc \
            collect-b2b collect-zakazrf collect-fabrikant collect-sberbank-ast; do
  launchctl bootout "gui/$UID/$label_prefix-$name" 2>/dev/null || true
  rm -f "$agents/$label_prefix-$name.plist"
done
# Воркеры остаются: они обрабатывают только задания, созданные кнопками.
# Восемь воркеров: ручной анализ большой пачки идёт быстрее.
write_wrapped worker worker --loop
write_wrapped worker-2 worker --loop
write_wrapped worker-3 worker --loop
write_wrapped worker-4 worker --loop
write_wrapped worker-5 worker --loop
write_wrapped worker-6 worker --loop
write_wrapped worker-7 worker --loop
write_wrapped worker-8 worker --loop
write_wrapped deliver deliver --loop
write_wrapped bot bot --loop
write_wrapped summary summary --loop
write_wrapped report report --days 7

echo
echo 'Готово. Проверка:'
echo '  scripts/run.sh status'
echo '  tail -f data/logs/bot.log'
echo
echo 'Важно: macOS спит — процессы стоят. Пропущенные котировочные сессии'
echo 'подхватываются при следующем проходе (catchup_hours в конфиге).'
