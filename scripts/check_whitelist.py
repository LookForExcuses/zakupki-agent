#!/usr/bin/env python3
"""Проверка доменов из whitelist: DNS + TCP 443.

Использование:
    .venv/bin/python scripts/check_whitelist.py deploy/whitelist-all.txt
"""
import socket
import sys
import concurrent.futures
import collections


def check(domain: str):
    try:
        infos = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
        ips = sorted({i[4][0] for i in infos})
    except Exception as exc:
        return domain, "DNS_FAIL", str(exc)[:60]
    last = ""
    for ip in ips[:2]:
        sock = socket.socket()
        sock.settimeout(3)
        try:
            sock.connect((ip, 443))
            return domain, "TCP_OK", ip
        except Exception as exc:
            last = type(exc).__name__
        finally:
            try:
                sock.close()
            except Exception:
                pass
    return domain, "TCP_FAIL", last


def main(path: str) -> int:
    domains = [line.strip() for line in open(path, encoding="utf-8") if line.strip()]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        for result in pool.map(check, domains):
            results.append(result)
    counts = collections.Counter(item[1] for item in results)
    print(f"доменов: {len(domains)} | {dict(counts)}")
    for status in ("DNS_FAIL", "TCP_FAIL"):
        failed = [item for item in results if item[1] == status]
        if failed:
            print(f"\n== {status} ({len(failed)})")
            for domain, _, detail in failed:
                print(f"  {domain}  {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "deploy/whitelist-all.txt"))
