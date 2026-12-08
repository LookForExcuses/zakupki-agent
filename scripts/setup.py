#!/usr/bin/env python3
"""Заполняет локальные секреты из терминала, не выводя их."""
import getpass
import json
import os
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
path = ROOT / '.env'
if path.exists():
    print('.env уже существует. Измените его локально; файл не перезаписан.')
    sys.exit(0)
values = {}
for name, prompt, secret in [
    ('OPENROUTER_API_KEY','OpenRouter API key (Enter — позже): ',True),
    ('TELEGRAM_BOT_TOKEN','Telegram bot token: ',True),
    ('TELEGRAM_CHAT_ID','Ваш Telegram chat ID: ',False),
    ('TELEGRAM_USER_ID','Ваш Telegram user ID (число): ',False)]:
    value = getpass.getpass(prompt) if secret else input(prompt)
    if any(c in value for c in ('\n','\r','"',"'",'\\')):
        raise SystemExit('Недопустимые символы в значении')
    values[name] = value.strip()
fd = os.open(path, os.O_CREAT|os.O_EXCL|os.O_WRONLY, 0o600)
with os.fdopen(fd, 'w') as f:
    for name, value in values.items():
        f.write(name + '=' + value + '\n')
cfg = ROOT / 'config.runtime.json'
if not cfg.exists():
    cfg.write_text((ROOT / 'config.example.json').read_text())
    cfg.chmod(0o600)
print('Локальная конфигурация сохранена. Ключи не выводились.')
