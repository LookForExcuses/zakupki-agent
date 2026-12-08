#!/usr/bin/env bash
set -euo pipefail
[[ "$(uname -s)" == Linux ]] || { echo 'Запустите на Linux-сервере'; exit 1; }
cd "$(dirname "$0")/.."
project_dir="$(pwd)"
service_user="$(id -un)"
[[ "$service_user" != root ]] || { echo 'Запустите от обычного пользователя с sudo'; exit 1; }
[[ "$project_dir" != *' '* ]] || { echo 'Для systemd используйте путь без пробелов'; exit 1; }
sudo apt-get update
sudo apt-get install -y python3-venv tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng libreoffice
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install --with-deps chromium
.venv/bin/python scripts/setup.py
# EnvironmentFile does not execute shell code; credentials stay local.
for role in collect-mos collect-eis worker bot deliver summary; do
  command="$role"
  if [[ "$role" == collect-* ]]; then command="collect --source ${role#collect-}"; fi
  unit_tmp="$(mktemp)"
  cat > "$unit_tmp" <<UNIT
[Unit]
Description=Zakupki Monitor $role
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=$service_user
WorkingDirectory=$project_dir
EnvironmentFile=$project_dir/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$project_dir/.venv/bin/python -m zakupki $command --loop
Restart=always
RestartSec=15
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
UNIT
  sudo install -m 644 "$unit_tmp" "/etc/systemd/system/zakupki-$role.service"
  rm "$unit_tmp"
done
unit_tmp="$(mktemp)"
cat > "$unit_tmp" <<UNIT
[Unit]
Description=Recheck procurement documents
[Service]
Type=oneshot
User=$service_user
WorkingDirectory=$project_dir
EnvironmentFile=$project_dir/.env
ExecStart=$project_dir/.venv/bin/python -m zakupki recheck --days 14
UMask=0077
UNIT
sudo install -m 644 "$unit_tmp" /etc/systemd/system/zakupki-recheck.service
cat > "$unit_tmp" <<'UNIT'
[Unit]
Description=Daily procurement recheck
[Timer]
OnCalendar=*-*-* 07:00:00 Europe/Moscow
Persistent=true
[Install]
WantedBy=timers.target
UNIT
sudo install -m 644 "$unit_tmp" /etc/systemd/system/zakupki-recheck.timer
rm "$unit_tmp"
sudo systemctl daemon-reload
sudo systemctl enable --now zakupki-collect-mos zakupki-collect-eis zakupki-worker zakupki-bot zakupki-deliver zakupki-summary zakupki-recheck.timer
printf 'Установлено. Проверка: scripts/run.sh status\n'
