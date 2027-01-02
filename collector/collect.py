#!/usr/bin/env python3
"""HL whale collector for GitHub Actions (stdlib only).

Fetches BTC positions for watchlist addresses from Hyperliquid public API,
diffs against data/state.json, appends events to data/events.json.

Rules (Claude review 2026-12-28 reflected):
- HTTP 200 with marginSummary + time = success; no BTC position then means
  a confirmed 0. Only null / missing fields / malformed JSON = failure.
- Events are diffed against the last *reported* quantity, so split
  execution (e.g. 0.4 BTC x3) is not lost. Reaching 0 and sign flips are
  always recorded, even below the 1 BTC threshold.
- opened_at lives in state; completed trades go to data/trades.json so
  type tags keep long holds even after events.json is pruned (7 days).
- 429/5xx: exponential backoff + jitter, max 3 tries; failed addresses get
  one extra pass at the end. Success <80% = no state/events update,
  <95% = warning flag in meta.json.
- New watchlist addresses only register a baseline (existing position is
  not a "new" event). Events carry t_from (previous successful fetch) so
  a change found after failures is an interval, not a fake exact time.
- Pacing 30 req / 5s: clearinghouseState weight 2 => 720 weight/min,
  under the 1200/min/IP limit. (userFills-type endpoints weigh 20; unused.)
"""
import hashlib, json, os, random, statistics, sys, time
import urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
JST = timezone(timedelta(hours=9))
MIN_DELTA = 1.0          # record threshold (BTC) vs last reported quantity
KEEP_EVENT_DAYS = 7      # events.json window (tags use trades.json instead)
KEEP_TRADE_DAYS = 365
MAX_TRADES_PER_ADDR = 100
MAX_WATCH = 600
EXCLUDE_ZERO_DAYS = 30   # drop non-smart addresses with no BTC position 30d
STOP_RATE = 0.80         # below: do not update state/events
WARN_RATE = 0.95         # below: update but flag warning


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


def iso(dt):
    return dt.isoformat(timespec="seconds")


def parse_clearinghouse(d):
    """Return position dict, or None if the response is not a valid success.

    Success = dict with marginSummary (dict) and time. BTC absent from
    assetPositions then means a confirmed zero position (full close)."""
    if not isinstance(d, dict):
        return None
    if not isinstance(d.get("marginSummary"), dict) or d.get("time") is None:
        return None
    aps = d.get("assetPositions")
    if aps is None:
        aps = []
    if not isinstance(aps, list):
        return None
    try:
        pos = {"szi": 0.0, "entry": None, "liq": None, "lev": None, "pnl": 0.0,
               "others_count": 0, "others_net_usd": 0}
        others = []
        for ap in aps:
            p = (ap or {}).get("position") or {}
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
        return pos
    except Exception:
        return None


def fetch(addr, opener=None, sleep=time.sleep, rand=random.random):
    opener = opener or urllib.request.urlopen
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=json.dumps({"type": "clearinghouseState", "user": addr}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with opener(req, timeout=15) as r:
                return addr, parse_clearinghouse(json.load(r))
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and attempt < 2:
                sleep(min(30, 2 ** attempt * 2) + rand() * 2)
                continue
            return addr, None
        except Exception:
            if attempt < 2:
                sleep(min(30, 2 ** attempt * 2) + rand() * 2)
                continue
            return addr, None
    return addr, None


def fetch_many(addrs, fetch_fn=fetch, sleep=time.sleep):
    """Paced batches; one extra pass over failures only at the end."""
    out = {}

    def run_pass(targets):
        failed = []
        for i in range(0, len(targets), 30):
            batch = targets[i:i + 30]
            t0 = time.time()
            with ThreadPoolExecutor(max_workers=10) as ex:
                for addr, pos in ex.map(fetch_fn, batch):
                    if pos is None:
                        failed.append(addr)
                    else:
                        out[addr] = pos
            if i + 30 < len(targets):
                sleep(max(0, 5 - (time.time() - t0)))
        return failed

    failed = run_pass(addrs)
    if failed:
        sleep(5)
        failed = run_pass(failed)
    return out, len(failed)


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


def refresh_smart(watch, meta, now):
    today = now.strftime("%Y-%m-%d")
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
            watch["smart_selected_date"] = today
            watch["addresses"] = sorted(set(watch["addresses"]) | set(smart))
            meta["smart_date"] = today
    except Exception as e:
        print("smart refresh failed:", e)
    return watch


def event_id(addr, t_from, old, new):
    raw = f"{addr}|{t_from}|{old}|{new}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def slim_event(e):
    sm = e.get("smart")
    if isinstance(sm, dict):
        sm = {"month_pnl": sm.get("month_pnl"), "all_pnl": sm.get("all_pnl")}
    return {
        "id": e.get("id") or event_id(e.get("addr"), e.get("t_from") or e.get("t"),
                                      e.get("old"), e.get("new")),
        "t": e.get("t"), "t_from": e.get("t_from"),
        "addr": e.get("addr"), "kind": e.get("kind"),
        "old": e.get("old"), "new": e.get("new"), "delta": e.get("delta"),
        "entry": e.get("entry"), "mark": e.get("mark"),
        "liq": e.get("liq"), "lev": e.get("lev"), "pnl": e.get("pnl"),
        "smart": sm, "mm_suspect": bool(e.get("mm_suspect")),
        "type_tag": e.get("type_tag"),
        "others_count": e.get("others_count"),
        "others_net_usd": e.get("others_net_usd")}


def merge_events(old_events, new_events):
    """Append with id dedupe (safe re-run after a failed push)."""
    seen = {e.get("id") for e in old_events}
    return old_events + [e for e in new_events if e.get("id") not in seen]


def build_trades_from_events(events):
    """One-time migration: completed trades from imported event history.
    Holds opened by 'discovered' have unknown start and are excluded."""
    trades, open_map = [], {}
    for e in sorted(events, key=lambda x: x.get("t") or ""):
        addr, kind, t = e.get("addr"), e.get("kind"), e.get("t")
        if not addr or not t:
            continue
        if kind in ("new", "flip"):
            if kind == "flip" and addr in open_map:
                trades.append(_trade(addr, open_map.pop(addr), t))
            open_map[addr] = t
        elif kind == "discovered":
            open_map.setdefault(addr, None)
        elif kind == "close":
            opened = open_map.pop(addr, None)
            if opened:
                trades.append(_trade(addr, opened, t))
    return trades


def _trade(addr, opened_at, closed_at):
    try:
        hold = (datetime.fromisoformat(closed_at)
                - datetime.fromisoformat(opened_at)).total_seconds() / 3600
    except Exception:
        hold = None
    return {"addr": addr, "opened_at": opened_at, "closed_at": closed_at,
            "hold_h": round(hold, 3) if hold is not None and hold >= 0 else None}


def compute_tags(trades):
    by = {}
    for tr in trades:
        if tr.get("hold_h") is not None:
            by.setdefault(tr["addr"], []).append(tr["hold_h"])
    tags = {}
    for addr, holds in by.items():
        if len(holds) >= 2:
            med = statistics.median(holds)
            tag = ("スキャル" if med < 1 else "デイ" if med < 12
                   else "スイング" if med < 72 else "ポジション")
            tags[addr] = {"tag": tag, "median_hold_h": round(med, 2),
                          "closed": len(holds)}
    return tags


def migrate_positions(state, events):
    """Old state entries lack reported_szi/opened_at/last_ok; fill them."""
    positions = {}
    open_map = {}
    for e in sorted(events, key=lambda x: x.get("t") or ""):
        addr, kind = e.get("addr"), e.get("kind")
        if kind in ("new", "flip"):
            open_map[addr] = e.get("t")
        elif kind == "discovered":
            open_map.setdefault(addr, None)
        elif kind == "close":
            open_map.pop(addr, None)
    updated = state.get("updated")
    for addr, p in (state.get("positions") or {}).items():
        p = dict(p)
        p.setdefault("reported_szi", p.get("szi") or 0.0)
        p.setdefault("last_ok", updated)
        p.setdefault("first_seen", updated)
        if (p.get("szi") or 0) != 0:
            p.setdefault("last_nonzero", updated)
            if "opened_at" not in p:
                p["opened_at"] = open_map.get(addr)
                p["opened_unknown"] = p["opened_at"] is None
        else:
            p.setdefault("opened_at", None)
            p.setdefault("opened_unknown", False)
        positions[addr] = p
    return positions


def process_positions(prev, fetched, now, smart, tags, mark):
    """Diff fetched positions vs previous state.

    Returns (new_events, new_positions, completed_trades)."""
    now_s = iso(now)
    positions = {a: dict(p) for a, p in prev.items()}
    new_events, completed = [], []
    for addr, pos in fetched.items():
        new = pos["szi"]
        if addr not in prev:
            # Baseline registration only; an existing position is not new.
            positions[addr] = {
                **pos, "reported_szi": new, "last_ok": now_s,
                "first_seen": now_s,
                "last_nonzero": now_s if new != 0 else None,
                "opened_at": None, "opened_unknown": new != 0}
            continue
        old_entry = prev[addr]
        baseline = old_entry.get("reported_szi")
        if baseline is None:
            baseline = old_entry.get("szi") or 0.0
        old_actual = old_entry.get("szi") or 0.0
        delta = new - baseline
        flip = baseline != 0 and new != 0 and (baseline > 0) != (new > 0)
        force = flip or (baseline != 0 and new == 0)
        entry = {**old_entry, **pos, "last_ok": now_s}
        entry.setdefault("first_seen", old_entry.get("first_seen") or now_s)
        if new != 0:
            entry["last_nonzero"] = now_s
        # opened_at tracking (actual quantity, incl. sub-threshold starts)
        if new == 0:
            entry["opened_at"] = None
            entry["opened_unknown"] = False
        elif flip:
            entry["opened_at"] = now_s
            entry["opened_unknown"] = False
        elif baseline == 0 and old_actual == 0:
            entry["opened_at"] = now_s
            entry["opened_unknown"] = False
        # else keep previous opened_at / opened_unknown
        if abs(delta) >= MIN_DELTA or force:
            if baseline == 0:
                kind = "new"
            elif new == 0:
                kind = "close"
            elif flip:
                kind = "flip"
            elif abs(new) > abs(baseline):
                kind = "increase"
            else:
                kind = "decrease"
            tg = tags.get(addr) or {}
            t_from = old_entry.get("last_ok")
            new_events.append(slim_event({
                "id": event_id(addr, t_from, round(baseline, 3), round(new, 3)),
                "t": now_s, "t_from": t_from, "addr": addr, "kind": kind,
                "old": round(baseline, 3), "new": round(new, 3),
                "delta": round(delta, 3),
                "entry": pos["entry"], "mark": mark,
                "liq": pos["liq"], "lev": pos["lev"], "pnl": pos["pnl"],
                "smart": smart.get(addr),
                "mm_suspect": (pos.get("others_count") or 0) >= 15,
                "type_tag": tg.get("tag"),
                "others_count": pos["others_count"],
                "others_net_usd": pos["others_net_usd"]}))
            entry["reported_szi"] = new
            if kind in ("close", "flip"):
                opened = old_entry.get("opened_at")
                if opened and not old_entry.get("opened_unknown"):
                    completed.append(_trade(addr, opened, now_s))
        else:
            entry["reported_szi"] = baseline
        positions[addr] = entry
    return new_events, positions, completed


def prune_watchlist(watch, positions, now):
    """Cap size; drop non-smart addresses with no BTC position for 30d."""
    smart = watch.get("smart") or {}
    cutoff = iso(now - timedelta(days=EXCLUDE_ZERO_DAYS))
    keep = []
    for addr in watch.get("addresses") or []:
        if addr in smart:
            keep.append(addr)
            continue
        p = positions.get(addr) or {}
        last_nz = p.get("last_nonzero")
        first = p.get("first_seen")
        if (p.get("szi") or 0) == 0 and first and first < cutoff \
                and (last_nz is None or last_nz < cutoff):
            continue
        keep.append(addr)
    if len(keep) > MAX_WATCH:
        def stale_key(a):
            p = positions.get(a) or {}
            return (a in smart, p.get("last_nonzero") or "")
        keep = sorted(keep, key=stale_key, reverse=True)[:MAX_WATCH]
    watch["addresses"] = sorted(keep)
    return watch


def prune_trades(trades, now):
    cutoff = iso(now - timedelta(days=KEEP_TRADE_DAYS))
    trades = [t for t in trades if (t.get("closed_at") or "") >= cutoff]
    by = {}
    for t in trades:
        by.setdefault(t["addr"], []).append(t)
    out = []
    for addr, ts in by.items():
        out.extend(sorted(ts, key=lambda x: x["closed_at"])[-MAX_TRADES_PER_ADDR:])
    return sorted(out, key=lambda x: x["closed_at"])


def main():
    watch = load("watchlist.json", {"addresses": [], "smart": {}, "tags": {}})
    state = load("state.json", {"updated": None, "positions": {}})
    events = [slim_event(e) for e in load("events.json", [])]
    trades = load("trades.json", None)
    if trades is None:
        trades = build_trades_from_events(events)
    meta = load("meta.json", {})
    now = datetime.now(JST)
    now_s = iso(now)

    positions = migrate_positions(state, events)
    watch = refresh_smart(watch, meta, now)
    if not watch.get("smart_selected_date") and meta.get("smart_date"):
        watch["smart_selected_date"] = meta["smart_date"]
    watch = prune_watchlist(watch, positions, now)
    addrs = watch["addresses"]
    fetched, errors = fetch_many(addrs)
    ok = len(fetched)
    rate = ok / len(addrs) if addrs else 0
    print(f"fetched ok={ok} fail={errors} total={len(addrs)} rate={rate:.3f}")
    meta.update({"updated": now_s, "ok": ok, "fail": errors,
                 "total": len(addrs), "rate": round(rate, 4)})
    if not addrs or rate < STOP_RATE:
        meta.update({"degraded": True, "warn": True,
                     "degraded_reason": "success rate below 80%"})
        save("meta.json", meta)
        print("success rate below 80%; keeping previous state/events untouched")
        return 0

    mark = okx_mark()
    smart = watch.get("smart") or {}
    tags = watch.get("tags") or {}
    new_events, positions, completed = process_positions(
        positions, fetched, now, smart, tags, mark)
    events = merge_events(events, new_events)
    cutoff = iso(now - timedelta(days=KEEP_EVENT_DAYS))
    events = [e for e in events if (e.get("t") or "") >= cutoff]
    trades = prune_trades(trades + completed, now)
    watch["tags"] = compute_tags(trades)

    cd = fetch_candles()
    if cd:
        save("candles.json", cd)
    save("watchlist.json", watch)
    save("state.json", {"updated": now_s, "positions": positions})
    save("events.json", events)
    save("trades.json", trades)
    meta.update({"degraded": False, "warn": rate < WARN_RATE,
                 "degraded_reason": None, "last_success": now_s,
                 "new_events": len(new_events)})
    save("meta.json", meta)
    print(f"new_events={len(new_events)} total_events={len(events)} "
          f"trades={len(trades)} mark={mark}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
