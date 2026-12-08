from __future__ import annotations
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    path = Path(os.environ.get('ZAKUPKI_CONFIG', ROOT / 'config.runtime.json'))
    if not path.exists():
        path = ROOT / 'config.example.json'
    cfg = json.loads(path.read_text(encoding='utf-8'))
    cfg['data_dir'] = str(Path(os.environ.get('ZAKUPKI_DATA', ROOT / 'data')).resolve())
    cfg['telegram'] = {
        'bot_token': os.environ.get('TELEGRAM_BOT_TOKEN', ''),
        'chat_id': os.environ.get('TELEGRAM_CHAT_ID', ''),
        'user_id': os.environ.get('TELEGRAM_USER_ID', ''),
        # Необязательный IP дата-центра Bot API. Нужен, когда api.telegram.org
        # исключён из VPN, а остальные домены Telegram идут через туннель.
        'api_ip': os.environ.get('TELEGRAM_API_IP', ''),
    }
    cfg['api_key'] = os.environ.get('OPENROUTER_API_KEY', '')
    proxy = cfg.get('proxy') or {}
    cfg['proxy'] = {
        'server': os.environ.get('ZAKUPKI_PROXY_SERVER', proxy.get('server', '')),
        'username': os.environ.get('ZAKUPKI_PROXY_USERNAME', proxy.get('username', '')),
        'password': os.environ.get('ZAKUPKI_PROXY_PASSWORD', proxy.get('password', '')),
        'bypass': proxy.get('bypass', ''),
    }
    return cfg


def telegram_ready(cfg):
    """Токен, чат и пользователь обязательны. IP дата-центра Bot API — нет."""
    tg = cfg.get('telegram') or {}
    return all(str(tg.get(key) or '').strip() for key in ('bot_token', 'chat_id', 'user_id'))
