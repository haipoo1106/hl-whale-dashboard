#!/usr/bin/env python3
"""HL whale collector for GitHub Actions (stdlib only).

Fetches BTC positions for watchlist addresses from Hyperliquid public API,
diffs against data/state.json, appends events to data/events.json.
- Pacing 30 req / 5s (clearinghouseState weight 2, limit 1200/min/IP).
- Empty/malformed 200 = fetch failure, never "no position".
- Failed fetch keeps previous value; if >50% fail, state/events are left
  untouched (only meta.json records the failure) so data never breaks.
- Smart list refreshed once per JST day from the public leaderboard.
- Type tags recomputed from event history each run.
"""
import json, os, statistics, sys, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
JST = timezone(timedelta(hours=9))
MIN_DELTA = 1.0          # record threshold (BTC), same as the local watcher
KEEP_DAYS = 21
MAX_EVENTS = 8000

def load(name, default):
    try:
        with open(os.path.join(DATA, name)) as f:
            return json.load(f)
    except Exception:
        return default

def save(name, obj):
    tmp = os.path.join(DATA, name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(DATA, name))

def fetch(addr):
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=json.dumps({"type": "clearinghouseState", "user": addr}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    d = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and attempt < 2:
                time.sleep(5 * (attempt + 1)); continue
            return addr, None
        except Exception:
            if attempt == 2:
                return addr, None
            time.sleep(2)
    if not isinstance(d, dict) or "assetPositions" not in d or "marginSummary" not in d:
        return addr, None
    try:
        pos = {"szi": 0.0, "entry": None, "liq": None, "lev": None, "pnl": 0.0,
               "others_count": 0, "others_net_usd": 0}
        others = []
        for ap in d.get("assetPositions") or []:
            p = ap.get("position") or {}
            szi = float(p.get("szi") or 0)
            if p.get("coin") == "BTC":
                pos = {"szi": szi,
                       "entry": float(p["entryPx"]) if p.get("entryPx") else None,
                       "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
                       "lev": (p.get("leverage") or {}).get("value"),
                       "pnl": round(float(p.get("unrealizedPnl") or 0)),
                       "others_count": 0, "others_net_usd": 0}
            elif szi != 0:
                usd = float(p.get("positionValue") or 0)
                others.append(usd if szi > 0 else -usd)
        pos["others_count"] = len(others)
        pos["others_net_usd"] = round(sum(others))
        return addr, pos
    except Exception:
        return addr, None

def fetch_many(addrs):
    out, errors = {}, 0
    for i in range(0, len(addrs), 30):
        batch = addrs[i:i + 30]
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=10) as ex:
            for addr, pos in ex.map(fetch, batch):
                if pos is None:
                    errors += 1
                else:
                    out[addr] = pos
        if i + 30 < len(addrs):
            time.sleep(max(0, 5 - (time.time() - t0)))
    return out, errors

def okx_mark():
    try:
        req = urllib.request.Request(
            "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP",
            headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return float(json.load(r)["data"][0]["last"])
    except Exception:
        return None

def fetch_candles():
    """OKX 5m candles + 1H EMA28/56 series, saved for the static page.
    Returns None on failure (previous candles.json is kept)."""
    try:
        def get(bar, limit):
            req = urllib.request.Request(
                "https://www.okx.com/api/v5/market/candles"
                f"?instId=BTC-USDT-SWAP&bar={bar}&limit={limit}",
                headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                rows = json.load(r)["data"]
            return [{"t": int(v[0]), "o": float(v[1]), "h": float(v[2]),
                     "l": float(v[3]), "c": float(v[4])} for v in reversed(rows)]
        def ema(cs, n):
            k = 2 / (n + 1); e = cs[0]["c"]; out = []
            for c in cs:
                e = c["c"] * k + e * (1 - k)
                out.append({"t": c["t"], "v": round(e, 1)})
            return out
        c5, h1 = get("5m", 300), get("1H", 300)
        return {"candles": c5, "ema28": ema(h1, 28), "ema56": ema(h1, 56)}
    except Exception as e:
        print("candles fetch failed:", e)
        return None

def refresh_smart(watch, meta):
    today = datetime.now(JST).strftime("%Y-%m-%d")
    if meta.get("smart_date") == today:
        return watch
    try:
        req = urllib.request.Request(
            "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard",
            headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.load(r)
        rows = d.get("leaderboardRows", d) if isinstance(d, dict) else d
        def perf(r, n):
            return dict(r.get("windowPerformances") or []).get(n, {})
        cand = []
        for r in rows:
            m, a = perf(r, "month"), perf(r, "allTime")
            if float(r.get("accountValue") or 0) >= 5e5 and float(m.get("pnl") or 0) > 0 \
               and float(a.get("pnl") or 0) > 0 and float(m.get("vlm") or 0) > 1e7:
                cand.append((float(m["pnl"]), r, m, a))
        cand.sort(key=lambda x: -x[0])
        smart = {r["ethAddress"].lower(): {
            "month_pnl": round(float(m["pnl"])),
            "month_roi": round(float(m.get("roi") or 0), 4),
            "all_pnl": round(float(a["pnl"])),
            "acct": round(float(r.get("accountValue") or 0))}
            for _, r, m, a in cand[:100] if r.get("ethAddress")}
        if smart:
            watch["smart"] = smart
            watch["addresses"] = sorted(set(watch["addresses"]) | set(smart))
            meta["smart_date"] = today
    except Exception as e:
        print("smart refresh failed:", e)
    return watch

def compute_tags(events):
    by = {}
    for e in events:
        by.setdefault(e.get("addr"), []).append(e)
    tags = {}
    for addr, es in by.items():
        if not addr:
            continue
        es = sorted(es, key=lambda x: x.get("t") or "")
        holds, open_t, flips = [], None, 0
        for e in es:
            try:
                t = datetime.fromisoformat(e["t"])
            except Exception:
                continue
            kind = e.get("kind")
            if kind in ("new", "discovered") and open_t is None:
                open_t = t
            elif kind == "flip":
                flips += 1; open_t = t
            elif kind == "close" and open_t is not None:
                holds.append((t - open_t).total_seconds() / 3600)
                open_t = None
        if len(holds) >= 2:
            med = statistics.median(holds)
            tag = ("スキャル" if med < 1 else "デイ" if med < 12
                   else "スイング" if med < 72 else "ポジション")
            tags[addr] = {"tag": tag, "median_hold_h": round(med, 2),
                          "closed": len(holds), "flips": flips}
    return tags

def main():
    watch = load("watchlist.json", {"addresses": [], "smart": {}, "tags": {}})
    state = load("state.json", {"updated": None, "positions": {}})
    events = load("events.json", [])
    meta = load("meta.json", {})
    now = datetime.now(JST)
    now_s = now.isoformat(timespec="seconds")

    watch = refresh_smart(watch, meta)
    addrs = watch["addresses"]
    fetched, errors = fetch_many(addrs)
    ok = len(fetched)
    print(f"fetched ok={ok} fail={errors} total={len(addrs)}")
    if addrs and errors > len(addrs) * 0.5:
        meta.update({"updated": now_s, "ok": ok, "fail": errors,
                     "total": len(addrs), "degraded": True})
        save("meta.json", meta)
        print("majority failed; keeping previous state/events untouched")
        return 0

    mark = okx_mark()
    prev = state.get("positions") or {}
    smart = watch.get("smart") or {}
    tags = watch.get("tags") or {}
    new_events = []
    for addr, pos in fetched.items():
        old = (prev.get(addr) or {}).get("szi", 0.0) or 0.0
        new = pos["szi"]
        delta = new - old
        if abs(delta) < MIN_DELTA:
            continue
        if addr not in prev and abs(new) >= 20:
            kind = "discovered"
        elif old == 0:
            kind = "new"
        elif new == 0:
            kind = "close"
        elif (old > 0) != (new > 0):
            kind = "flip"
        elif abs(new) > abs(old):
            kind = "increase"
        else:
            kind = "decrease"
        tg = tags.get(addr) or {}
        new_events.append({
            "t": now_s, "addr": addr, "kind": kind,
            "old": round(old, 3), "new": round(new, 3), "delta": round(delta, 3),
            "entry": pos["entry"], "change_px": None, "mark": mark,
            "liq": pos["liq"], "lev": pos["lev"], "pnl": pos["pnl"],
            "smart": smart.get(addr),
            "mm_suspect": (pos.get("others_count") or 0) >= 15,
            "type_tag": tg.get("tag"), "median_hold_h": tg.get("median_hold_h"),
            "closed_count": tg.get("closed"),
            "others_count": pos["others_count"],
            "others_net_usd": pos["others_net_usd"]})

    merged = dict(prev)
    merged.update(fetched)
    events = events + new_events
    cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
    events = [e for e in events if (e.get("t") or "") >= cutoff][-MAX_EVENTS:]
    watch["tags"] = compute_tags(events)

    cd = fetch_candles()
    if cd:
        save("candles.json", cd)
    save("watchlist.json", watch)
    save("state.json", {"updated": now_s, "positions": merged})
    save("events.json", events)
    meta.update({"updated": now_s, "ok": ok, "fail": errors,
                 "total": len(addrs), "degraded": False,
                 "new_events": len(new_events)})
    save("meta.json", meta)
    print(f"new_events={len(new_events)} total_events={len(events)} mark={mark}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
