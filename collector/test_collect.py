#!/usr/bin/env python3
"""Claude review 6 cases + parse/rate checks. Run: python3 collector/test_collect.py"""
import os, sys, unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 28, 12, 0, tzinfo=JST)


def pos(szi, **kw):
    return {"szi": szi, "entry": 48000.0 if szi else None, "liq": None,
            "lev": 10, "pnl": 0, "others_count": 0, "others_net_usd": 0, **kw}


def prev_entry(szi, reported=None, opened_at=None, last_ok=None):
    return {**pos(szi), "reported_szi": szi if reported is None else reported,
            "last_ok": last_ok or c.iso(T0), "first_seen": c.iso(T0 - timedelta(days=1)),
            "last_nonzero": c.iso(T0) if szi else None,
            "opened_at": opened_at, "opened_unknown": False}


class ReviewCases(unittest.TestCase):
    def run_case(self, prev, fetched, now=T0 + timedelta(minutes=15)):
        return c.process_positions(prev, fetched, now, {}, {}, 48500.0)

    def test1_empty_position_is_close(self):
        # Normal 200, marginSummary+time present, no BTC -> confirmed 0.
        parsed = c.parse_clearinghouse(
            {"marginSummary": {"accountValue": "1"}, "time": 123,
             "assetPositions": [{"position": {"coin": "ETH", "szi": "5",
                                              "positionValue": "100"}}]})
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["szi"], 0.0)
        prev = {"0xaaa": prev_entry(50.0, opened_at=c.iso(T0 - timedelta(hours=30)))}
        ev, positions, trades = self.run_case(prev, {"0xaaa": parsed})
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["kind"], "close")
        self.assertEqual(positions["0xaaa"]["reported_szi"], 0.0)
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades[0]["hold_h"], 30.25, places=2)

    def test2_failures_make_no_events(self):
        # null / missing fields / malformed -> failure, never a close.
        for bad in [None, {}, {"marginSummary": {}}, {"time": 1},
                    {"marginSummary": {}, "time": None}, "x", []]:
            self.assertIsNone(c.parse_clearinghouse(bad), bad)
        # fetch failure = address absent from fetched -> state kept, no event.
        prev = {"0xaaa": prev_entry(50.0)}
        ev, positions, _ = self.run_case(prev, {})
        self.assertEqual(ev, [])
        self.assertEqual(positions["0xaaa"]["szi"], 50.0)
        self.assertEqual(positions["0xaaa"]["last_ok"], c.iso(T0))  # stale, page shows age

    def test3_split_execution_accumulates(self):
        prev = {"0xaaa": prev_entry(0.0)}
        now = T0
        total = []
        for step in (0.4, 0.8, 1.2):
            now += timedelta(minutes=15)
            ev, prev, _ = self.run_case(prev, {"0xaaa": pos(step)}, now)
            total += ev
        self.assertEqual(len(total), 1)
        self.assertEqual(total[0]["kind"], "new")
        self.assertAlmostEqual(total[0]["delta"], 1.2)
        self.assertEqual(prev["0xaaa"]["reported_szi"], 1.2)

    def test4_small_decrease_then_close(self):
        prev = {"0xaaa": prev_entry(1.5, opened_at=c.iso(T0 - timedelta(hours=2)))}
        ev, prev, _ = self.run_case(prev, {"0xaaa": pos(0.8)})
        self.assertEqual(ev, [])  # -0.7 vs reported: below threshold
        self.assertEqual(prev["0xaaa"]["reported_szi"], 1.5)
        ev, prev, trades = self.run_case(
            prev, {"0xaaa": pos(0.0)}, T0 + timedelta(minutes=30))
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["kind"], "close")
        self.assertAlmostEqual(ev[0]["delta"], -1.5)
        self.assertEqual(len(trades), 1)

    def test5_new_address_baseline_only(self):
        ev, positions, _ = self.run_case({}, {"0xnew": pos(300.0)})
        self.assertEqual(ev, [])
        self.assertEqual(positions["0xnew"]["reported_szi"], 300.0)
        self.assertTrue(positions["0xnew"]["opened_unknown"])
        # later close is recorded, but hold time unknown -> no trade record
        ev, positions, trades = self.run_case(
            positions, {"0xnew": pos(0.0)}, T0 + timedelta(hours=5))
        self.assertEqual([e["kind"] for e in ev], ["close"])
        self.assertEqual(trades, [])

    def test6_rerun_no_duplicates(self):
        prev = {"0xaaa": prev_entry(10.0)}
        fetched = {"0xaaa": pos(25.0)}
        ev1, state1, _ = self.run_case(prev, fetched)
        # push failed -> re-run from same prev, same fetched: identical ids
        ev2, _, _ = self.run_case(prev, fetched)
        merged = c.merge_events(ev1, ev2)
        self.assertEqual(len(merged), 1)
        # push succeeded -> re-run from updated state: no new event
        ev3, _, _ = self.run_case(state1, fetched, T0 + timedelta(minutes=30))
        self.assertEqual(ev3, [])

    def test_flip_below_threshold_recorded(self):
        prev = {"0xaaa": prev_entry(0.6, opened_at=c.iso(T0 - timedelta(hours=3)))}
        ev, positions, trades = self.run_case(prev, {"0xaaa": pos(-0.5)})
        self.assertEqual([e["kind"] for e in ev], ["flip"])
        self.assertEqual(len(trades), 1)
        self.assertEqual(positions["0xaaa"]["opened_at"],
                         c.iso(T0 + timedelta(minutes=15)))

    def test_failure_interval_t_from(self):
        prev = {"0xaaa": prev_entry(10.0, last_ok=c.iso(T0 - timedelta(hours=2)))}
        ev, _, _ = self.run_case(prev, {"0xaaa": pos(20.0)})
        self.assertEqual(ev[0]["t_from"], c.iso(T0 - timedelta(hours=2)))

    def test_prune_watchlist(self):
        old = c.iso(T0 - timedelta(days=40))
        watch = {"addresses": ["0xold", "0xsmart", "0xnew"],
                 "smart": {"0xsmart": {}}}
        positions = {
            "0xold": {**prev_entry(0.0), "first_seen": old, "last_nonzero": old},
            "0xsmart": {**prev_entry(0.0), "first_seen": old, "last_nonzero": None},
            "0xnew": {**prev_entry(0.0), "first_seen": c.iso(T0), "last_nonzero": None}}
        out = c.prune_watchlist(watch, positions, T0)
        self.assertEqual(out["addresses"], ["0xnew", "0xsmart"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
