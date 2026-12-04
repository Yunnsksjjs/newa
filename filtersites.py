import asyncio
import aiohttp
import itertools
import random
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

SITES_FILE  = "sites.txt"
GOOD_FILE   = "sites_good.txt"
PROXY_FILE  = "proxy.txt"
CONCURRENCY = 10
TIMEOUT     = 20
RETRIES     = 2

MIN_PRICE = 0.50
MAX_PRICE = 7.00


def parse_proxy_line(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    scheme = None
    m = re.match(r"^(https?|socks[45])://(.+)$", line, re.I)
    if m:
        scheme = m.group(1).lower(); line = m.group(2)
    else:
        scheme = "http"
    if "@" in line:
        creds, hostpart = line.rsplit("@", 1)
        user, _, pwd = creds.partition(":")
        host, _, port = hostpart.partition(":")
    else:
        parts = line.split(":")
        if len(parts) == 2:
            host, port = parts; user = pwd = None
        elif len(parts) == 4:
            host, port, user, pwd = parts
        else:
            return None
    if not host or not port:
        return None
    return f"{scheme}://{user}:{pwd}@{host}:{port}" if (user and pwd) else f"{scheme}://{host}:{port}"


def load_proxies():
    p = Path(PROXY_FILE)
    if not p.exists(): return []
    return [pr for pr in (parse_proxy_line(l) for l in p.read_text().splitlines()) if pr]


def parse_site_line(line):
    line = line.strip()
    if not line or line.startswith("#"): return None
    if "://" in line:
        line = urlparse(line).netloc or line
    line = line.rstrip("/")
    return line if "." in line else None


PROXIES = load_proxies()
_cycle = itertools.cycle(PROXIES) if PROXIES else None
_lock  = asyncio.Lock()


async def next_proxy():
    if not _cycle: return None
    async with _lock: return next(_cycle)


async def try_site(session, domain, proxy):
    url = f"https://{domain}/products.json"
    try:
        async with session.get(url, proxy=proxy, ssl=False,
                               timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as r:
            if r.status == 429:
                return {"ok": False, "reason": "429", "retryable": True}
            if r.status != 200:
                return {"ok": False, "reason": f"status {r.status}",
                        "retryable": r.status in (502,503,504)}
            ctype = r.headers.get("Content-Type", "")
            if "json" not in ctype.lower():
                return {"ok": False, "reason": f"not json ({ctype[:30]})", "retryable": False}
            data = await r.json()
            products = data.get("products") or []
    except asyncio.TimeoutError:
        return {"ok": False, "reason": "timeout", "retryable": True}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:60], "retryable": True}

    best_price = None
    best_variant = None
    for p in products:
        for v in p.get("variants") or []:
            if not v.get("available", True): continue
            try:
                price = float(str(v.get("price", "0")).replace(",", ""))
            except Exception:
                continue
            if price < MIN_PRICE or price > MAX_PRICE:
                continue
            if best_price is None or price < best_price:
                best_price  = price
                best_variant = v

    if best_variant:
        return {"ok": True, "reason": f"variant ${best_price:.2f}", "retryable": False}
    return {"ok": False, "reason": f"no variant in ${MIN_PRICE:.2f}-${MAX_PRICE:.2f}",
            "retryable": False}


async def probe(session, domain, sem):
    async with sem:
        last = None
        for _ in range(RETRIES + 1):
            proxy = await next_proxy()
            res = await try_site(session, domain, proxy)
            last = res
            if res["ok"]: return {"domain": domain, "ok": True,  "reason": res["reason"]}
            if not res.get("retryable"): break
            await asyncio.sleep(random.uniform(1.0, 2.5))
        return {"domain": domain, "ok": False, "reason": last.get("reason", "unknown")}


async def main():
    p = Path(SITES_FILE)
    if not p.exists():
        print(f"[!] {SITES_FILE} not found"); return

    raw = [l for l in p.read_text().splitlines() if l.strip() and not l.startswith("#")]
    domains = [d for d in (parse_site_line(l) for l in raw) if d]

    print(f"[i] {len(domains)} sites, {len(PROXIES)} proxies, "
          f"concurrency={CONCURRENCY}, price=${MIN_PRICE:.2f}-${MAX_PRICE:.2f}")

    connector = aiohttp.TCPConnector(ssl=False, limit=200, family=socket.AF_INET)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/120.0.0.0 Safari/537.36"}

    async with aiohttp.ClientSession(connector=connector, headers=headers) as s:
        sem = asyncio.Semaphore(CONCURRENCY)
        results = await asyncio.gather(*[probe(s, d, sem) for d in domains])

    good = [r for r in results if r["ok"]]
    bad  = [r for r in results if not r["ok"]]

    for r in good: print(f"  [+] {r['domain']:55s} {r['reason']}")
    for r in bad:  print(f"  [-] {r['domain']:55s} {r['reason']}")

    Path(GOOD_FILE).write_text("\n".join(r["domain"] for r in good) + "\n")
    print(f"\n[=] working: {len(good)}  dead: {len(bad)}  total: {len(results)}")
    print(f"[=] wrote {len(good)} live sites to {GOOD_FILE}")


if __name__ == "__main__":
    asyncio.run(main())
