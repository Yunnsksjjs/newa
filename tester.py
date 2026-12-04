"""
tester.py — Shopify proxy tester.

Reads proxy.txt (any common format).
Pass 1: TCP probe (fast) → HTTP test against Shopify products.json
Pass 2: re-test survivors against a second Shopify shop (fresh pool)

Outputs:
  proxy.live.txt   — proxies that passed at least one pass
  proxy.dead.txt   — everything else
  tester_report.json

Usage:
  python3 tester.py                 # both passes
  python3 tester.py --pass1-only    # fast, single pass
  python3 tester.py --url URL       # custom test URL
  python3 tester.py --workers N     # override worker count
"""

import os
import re
import sys
import json
import time
import socket
import threading
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import requests

# ---------------- config ----------------

HERE = os.path.dirname(os.path.abspath(__file__))
IN_FILE     = os.path.join(HERE, "proxy.txt")
LIVE_FILE   = os.path.join(HERE, "proxy.live.txt")
DEAD_FILE   = os.path.join(HERE, "proxy.dead.txt")
REPORT_FILE = os.path.join(HERE, "tester_report.json")

DEFAULT_URLS = [
    "https://rugbystuff.com/products.json",
    "https://bosssupplements.com/products.json",
]

TCP_PROBE     = 5
HTTP_TIMEOUT  = 15
DEFAULT_WORKERS = 100

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control": "no-cache",
}

_lock = threading.Lock()


def color(kind, s):
    # ANSI — fine on VPS, harmless on Pydroid
    codes = {"ok": "\033[92m", "bad": "\033[91m", "dim": "\033[90m", "rst": "\033[0m"}
    return f"{codes.get(kind,'')}{s}{codes['rst']}"


# ---------------- parsing ----------------

SCHEME_RE = re.compile(r"^(?P<scheme>[a-zA-Z0-9]+)://", re.IGNORECASE)
VALID_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")


def parse_proxy(line: str):
    line = line.strip()
    if not line or line.startswith("#"):
        return None

    scheme = "http"
    rest = line
    m = SCHEME_RE.match(line)
    if m:
        scheme = m.group("scheme").lower()
        rest = line[m.end():]
    if scheme not in VALID_SCHEMES:
        return None

    user = pw = None
    hostport = rest
    if "@" in rest:
        auth, hostport = rest.rsplit("@", 1)
        if ":" in auth:
            user, pw = auth.split(":", 1)
        else:
            user = auth

    parts = hostport.split(":")
    if "@" not in rest and len(parts) == 4:
        host, port, user, pw = parts
        hostport = f"{host}:{port}"
        parts = hostport.split(":")

    if len(parts) < 2:
        return None
    host, port = parts[0], parts[1]
    try:
        port = int(port)
    except ValueError:
        return None

    auth_part = ""
    if user:
        u = quote(user, safe="")
        p = quote(pw, safe="") if pw else ""
        auth_part = f"{u}:{p}@"

    return {
        "raw":    line,
        "scheme": scheme,
        "host":   host,
        "port":   port,
        "url":    f"{scheme}://{auth_part}{host}:{port}",
    }


# ---------------- test ----------------

def tcp_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=TCP_PROBE):
            return True
    except Exception:
        return False


def test_one(p, url):
    if not tcp_open(p["host"], p["port"]):
        return p, False, "tcp dead", None

    proxies = {"http": p["url"], "https": p["url"]}
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, proxies=proxies, timeout=HTTP_TIMEOUT)
    except requests.exceptions.ProxyError as e:
        msg = str(e)
        if "407" in msg:   return p, False, "407 auth", None
        if "403" in msg:   return p, False, "403 tunnel", None
        if "Tunnel" in msg:return p, False, "tunnel failed", None
        return p, False, "proxy error", None
    except requests.exceptions.ConnectTimeout:
        return p, False, "connect timeout", None
    except requests.exceptions.ReadTimeout:
        return p, False, "read timeout", None
    except requests.exceptions.SSLError:
        return p, False, "ssl error", None
    except Exception as e:
        return p, False, f"{type(e).__name__}", None

    code = r.status_code
    ctype = (r.headers.get("Content-Type") or "").lower()

    if code == 200 and "json" in ctype:
        return p, True, "200 JSON", code
    if code == 429:
        return p, True, "429 throttled", code
    if code == 403:
        return p, False, "403 blocked", code
    if code == 503:
        return p, False, "503 unavailable", code
    return p, False, f"{code} {ctype[:24]}", code


def run_pass(proxies, url, workers, pass_num):
    print(color("dim", f"\n--- pass {pass_num} | {len(proxies)} proxies | {url} ---"))
    t0 = time.time()
    live, dead = [], []
    done = 0
    total = len(proxies)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(test_one, p, url): p for p in proxies}
        for fut in as_completed(futs):
            p, ok, info, code = fut.result()
            done += 1
            with _lock:
                tag = f"{p['scheme']:<7} {p['host']}:{p['port']}"
                if ok:
                    live.append(p["raw"])
                    print(f"  {color('ok','[+]')} {tag:<38} {info}")
                else:
                    dead.append(p["raw"])
                    print(f"  {color('bad','[-]')} {tag:<38} {info}")
                if done % 100 == 0 and done < total:
                    print(color("dim", f"  ... {done}/{total}"))

    elapsed = time.time() - t0
    print(color("dim", f"  pass {pass_num}: live={len(live)} dead={len(dead)} time={elapsed:.1f}s"))
    return live, dead, elapsed


# ---------------- main ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", action="append", default=None)
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--pass1-only", action="store_true")
    ap.add_argument("--input", default=IN_FILE)
    ap.add_argument("--output-live", default=LIVE_FILE)
    ap.add_argument("--output-dead", default=DEAD_FILE)
    args = ap.parse_args()

    urls = args.url or DEFAULT_URLS

    if not os.path.exists(args.input):
        sys.exit(f"[!] missing {args.input}")

    with open(args.input) as f:
        raw = f.read().splitlines()

    parsed, skipped = [], 0
    for line in raw:
        p = parse_proxy(line)
        if p:
            parsed.append(p)
        elif line.strip() and not line.strip().startswith("#"):
            skipped += 1

    from collections import Counter
    schemes = Counter(p["scheme"] for p in parsed)

    print("=" * 62)
    print(f"  tester.py — Shopify proxy tester")
    print("=" * 62)
    print(f"  input     : {args.input}")
    print(f"  lines     : {len(raw)}")
    print(f"  parsed    : {len(parsed)}  (skipped: {skipped})")
    print(f"  by scheme : " + (", ".join(f"{k}={v}" for k, v in schemes.items()) or "none"))
    print(f"  workers   : {args.workers}   tcp-probe: {TCP_PROBE}s   http-timeout: {HTTP_TIMEOUT}s")
    print(f"  urls      : {urls}")

    if not parsed:
        sys.exit("[!] no proxies parsed")

    all_live = []
    all_dead = []
    pass_stats = []

    # pass 1
    live, dead, t1 = run_pass(parsed, urls[0], args.workers, 1)
    all_live.extend(live)
    all_dead.extend(dead)
    pass_stats.append({"pass": 1, "url": urls[0], "live": len(live), "dead": len(dead), "sec": round(t1, 1)})

    # pass 2 (only if requested and we have survivors and >1 url)
    if not args.pass1_only and len(urls) > 1 and live:
        parsed2 = [p for p in (parse_proxy(l) for l in live) if p]
        live2, dead2, t2 = run_pass(parsed2, urls[1], min(args.workers, len(parsed2)), 2)
        pass_stats.append({"pass": 2, "url": urls[1], "live": len(live2), "dead": len(dead2), "sec": round(t2, 1)})
        # final survivors = pass2 live; dead = pass2 dead + pass1 dead
        final_live = live2
        final_dead = all_dead + dead2
    else:
        final_live = live
        final_dead = dead

    with open(args.output_live, "w") as f:
        f.write("\n".join(final_live) + ("\n" if final_live else ""))
    with open(args.output_dead, "w") as f:
        f.write("\n".join(final_dead) + ("\n" if final_dead else ""))

    report = {
        "input": args.input,
        "total_lines": len(raw),
        "parsed": len(parsed),
        "skipped": skipped,
        "by_scheme": dict(schemes),
        "urls": urls,
        "workers": args.workers,
        "passes": pass_stats,
        "final_live": len(final_live),
        "final_dead": len(final_dead),
        "live_list": final_live,
    }
    with open(REPORT_FILE, "w") as f:
        json.dump(report, f, indent=2)

    print()
    print("=" * 62)
    print(f"  {color('ok','LIVE')} : {len(final_live)}")
    print(f"  {color('bad','DEAD')} : {len(final_dead)}")
    print("=" * 62)
    print(f"  live   → {args.output_live}")
    print(f"  dead   → {args.output_dead}")
    print(f"  report → {REPORT_FILE}")


if __name__ == "__main__":
    main()
