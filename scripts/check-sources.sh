#!/usr/bin/env bash
# Проверяет сетевую доступность площадок из deploy/whitelist.txt.
# Использование: scripts/check-sources.sh [--all]
#   без флагов  — только домены из P0 и P1 (то, что нужно монитору сейчас);
#   --all       — весь список, включая СНГ и служебные.
set -euo pipefail
cd "$(dirname "$0")/.."

mode="${1:-}"
exec python3 - "$mode" <<'PY'
import concurrent.futures
import socket
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else ""
import re
from pathlib import Path

lines = Path("deploy/whitelist.txt").read_text(encoding="utf-8").splitlines()

groups, current = {}, None
for raw in lines:
    line = raw.strip()
    if not line:
        continue
    if line.startswith("#"):
        # Заголовок группы: "P0. Работает сейчас", "---- P1. ...", "Служебное".
        match = re.search(r"\bP([012])\b", line)
        if match:
            current = "P" + match.group(1)
            groups.setdefault(current, [])
        elif "Служебное" in line:
            current = "Служебное"
            groups.setdefault(current, [])
        continue
    if current is None:
        continue
    host = line.split("#")[0].strip()
    if host:
        groups.setdefault(current, []).append(host)

wanted = {"P0", "P1"} if mode != "--all" else set(groups)
targets = [(g, h) for g, hosts in groups.items() if g in wanted or mode == "--all" for h in hosts]

def probe(pair):
    group, host = pair
    try:
        socket.gethostbyname(host)
    except OSError:
        return group, host, "DNS_FAIL", ""
    s = socket.socket()
    s.settimeout(5)
    try:
        s.connect((host, 443))
        return group, host, "OK", ""
    except OSError as exc:
        return group, host, "BLOCK", type(exc).__name__
    finally:
        s.close()

results = []
with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
    for row in pool.map(probe, targets):
        results.append(row)

blocked = 0
last_group = None
for group, host, status, note in results:
    if group != last_group:
        print(f"\n[{group}]")
        last_group = group
    mark = "OK   " if status == "OK" else "БЛОК "
    print(f"  {mark} {host:28s} {status} {note}")
    blocked += status != "OK"

print(f"\nВсего: {len(results)}, доступно: {len(results) - blocked}, недоступно: {blocked}")
if blocked:
    print("Недоступные домены добавьте в раздельное туннелирование VPN и запустите проверку снова.")
    sys.exit(1)
PY
