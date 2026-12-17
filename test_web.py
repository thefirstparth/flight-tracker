"""Offline tests for storage, the check loop and the web app. Run: python -m unittest -v"""
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import app
import store as store_mod
import tracker

CONFIG = Path(__file__).with_name("watches.toml")


class FakeUpstash:
    """Just enough of Upstash's REST API for RedisStore."""

    def __init__(self):
        self.kv, self.lists, self.hashes = {}, {}, {}
        self.calls = 0

    def run(self, c):
        op, *a = c
        op = op.upper()
        if op == "GET":
            return self.kv.get(a[0])
        if op == "SET":
            if "NX" in a and a[0] in self.kv:
                return None
            self.kv[a[0]] = a[1]
            return "OK"
        if op == "DEL":
            return int(self.kv.pop(a[0], None) is not None)
        if op == "RPUSH":
            self.lists.setdefault(a[0], []).extend(a[1:])
            return len(self.lists[a[0]])
        if op == "LRANGE":
            lst = self.lists.get(a[0], [])
            start, stop = int(a[1]), int(a[2])
            return lst[start:] if stop == -1 else lst[start:stop + 1]
        if op == "LTRIM":
            lst = self.lists.get(a[0], [])
            self.lists[a[0]] = lst[int(a[1]):] if int(a[2]) == -1 else lst[int(a[1]):int(a[2]) + 1]
            return "OK"
        if op == "HGETALL":
            return [x for kv in self.hashes.get(a[0], {}).items() for x in kv]
        if op == "HSET":
            self.hashes.setdefault(a[0], {})[a[1]] = a[2]
            return 1
        if op == "KEYS":
            prefix = a[0].rstrip("*")
            return [k for k in self.lists if k.startswith(prefix)]
        raise AssertionError(f"unexpected command {c}")

    def __call__(self, req, timeout=None):
        self.calls += 1
        body = json.loads(req.data.decode())
        out = [{"result": self.run(c)} for c in body] if req.full_url.endswith("/pipeline") \
            else {"result": self.run(body)}
        return io.BytesIO(json.dumps(out).encode())


def redis():
    return store_mod.RedisStore("https://fake.upstash.io", "t", opener=FakeUpstash())


class Stores(unittest.TestCase):
    def roundtrip(self, s):
        s.save_state({"watches": {"a": {"last": 1}}})
        self.assertEqual(s.load_state()["watches"]["a"]["last"], 1)
        s.save_latest({"searches": {"x": {}}})
        self.assertIn("x", s.load_latest()["searches"])
        s.add_events([{"checked_at": "t1", "watch_id": "a", "kind": "drop", "price": "9", "reference": "10"}])
        self.assertEqual(s.load_events()[0]["kind"], "drop")

    def test_file_store(self):
        with tempfile.TemporaryDirectory() as d:
            self.roundtrip(store_mod.FileStore(Path(d)))

    def test_redis_store(self):
        self.roundtrip(redis())

    def test_redis_history_keeps_only_changes(self):
        s = redis()
        row = lambda t, p: {"checked_at": t, "watch_id": "a", "price": p, "flights": "6E 1", "status": "ok"}
        s.add_history([row("t1", "100")])
        s.add_history([row("t2", "100")])
        s.add_history([row("t3", "90")])
        self.assertEqual([r["checked_at"] for r in s.load_history()], ["t1", "t3"])

    def test_redis_lock_is_exclusive(self):
        s = redis()
        other = store_mod.RedisStore(s.url, s.token, opener=s._open)
        self.assertTrue(s.acquire_lock(60))
        self.assertFalse(other.acquire_lock(60))
        s.release_lock()
        self.assertTrue(other.acquire_lock(60))

    def test_open_store_prefers_redis_env(self):
        with mock.patch.dict(os.environ, {"KV_REST_API_URL": "https://x", "KV_REST_API_TOKEN": "y"}, clear=False):
            self.assertEqual(store_mod.open_store(Path(".")).kind, "redis")


REAL_DAILY_SUMMARY = tracker._maybe_daily_summary  # CheckLoop patches it out; its own test uses this


def fake_options(key, settings, needed, **_):
    origin, dest, depart, ret = key
    if ".." in depart:
        return [tracker.Option(20000, ("2027-01-17",), ("Sun 17 Jan",)),
                tracker.Option(21000, ("2027-01-18",), ("Mon 18 Jan",))]
    concrete = [tuple("ZZ 9" if x == tracker.ANY else x.split("|")[0] for x in f) for f in sorted(needed)]
    opts = [tracker.Option(30000 + i, f, ("t",) * len(f)) for i, f in enumerate(concrete)]
    cheap = ("ZZ 1", "ZZ 2") if ret else ("ZZ 1",)
    return opts + [tracker.Option(10000, cheap, ("t",) * len(cheap))]


def fake_grid(origin, destination, start, end, days, settings):
    """Made-up date grid: Fridays cost 30000, other days 25000, plus 100 per day of trip length."""
    out, d = {}, start
    while d <= end:
        r = d + timedelta(days=days) if days else None
        key = (d.isoformat(),) + ((r.isoformat(),) if r else ())
        out[key] = (30000 if d.weekday() == 4 else 25000) + 100 * (days or 0)
        d += timedelta(days=1)
    return out


class CheckLoop(unittest.TestCase):
    def setUp(self):
        self.store = redis()
        g = mock.patch.object(tracker, "_date_grid", side_effect=fake_grid)
        g.start()
        self.addCleanup(g.stop)
        a = mock.patch.dict(tracker.DEFAULT_SETTINGS, {"alerts": ["drop", "rise", "target", "started", "broken"]})
        a.start()
        self.addCleanup(a.stop)
        p = mock.patch.object(tracker, "fetch_options", side_effect=fake_options)
        p.start()
        self.addCleanup(p.stop)
        z = mock.patch.object(tracker.time, "sleep")
        z.start()
        self.addCleanup(z.stop)
        q = mock.patch.object(tracker, "send", return_value=True)
        self.send = q.start()
        self.addCleanup(q.stop)
        d = mock.patch.object(tracker, "_maybe_daily_summary")  # tested on its own, at a fixed time
        d.start()
        self.addCleanup(d.stop)

    def test_first_check_then_nothing_due(self):
        r1 = tracker.check(CONFIG, self.store)
        _, watches = tracker.load_config(CONFIG)
        self.assertEqual(r1["checked"], len({w.search_key for w in watches}))
        self.assertIn("Flight tracker started", self.send.call_args[0][0])
        r2 = tracker.check(CONFIG, self.store)
        self.assertEqual(r2["checked"], 0)  # everything checked moments ago
        r3 = tracker.check(CONFIG, self.store, force=True)
        self.assertEqual(r3["checked"], r1["checked"])

    def test_one_overview_after_a_partial_first_run(self):
        google_down_for_delhi = {"on": True}

        def flaky(key, settings, needed, **kw):
            if key[0] == "DEL" and google_down_for_delhi["on"]:
                return None
            return fake_options(key, settings, needed)
        with mock.patch.object(tracker, "fetch_options", side_effect=flaky):
            tracker.check(CONFIG, self.store)  # Delhi routes get no answer
            texts = [c[0][0] for c in self.send.call_args_list]
            self.assertFalse(any("started" in t for t in texts))
            google_down_for_delhi["on"] = False
            tracker.check(CONFIG, self.store)  # retried (failed searches are due), now answered
        texts = [c[0][0] for c in self.send.call_args_list]
        self.assertEqual(sum("Flight tracker started" in t for t in texts), 1)
        self.assertFalse(any("Now watching" in t for t in texts))

    def test_one_failing_route_is_not_google_down(self):
        tracker.check(CONFIG, self.store)  # every route answers
        state = self.store.load_state()
        sid = "DEL|SIN|2027-03-02|2027-03-07"
        state["searches"][sid]["ok"] = False  # only this route is due, and keeps failing
        self.store.save_state(state)
        with mock.patch.object(tracker, "fetch_options", return_value=None):
            for _ in range(4):
                tracker.check(CONFIG, self.store)
        self.assertEqual(self.store.load_state()["failed_runs"], 0)
        self.assertFalse(any("no prices from Google" in c[0][0] for c in self.send.call_args_list))

    def test_refusal_stops_the_run_and_backs_off(self):
        calls = []

        def refused(key, settings, needed, **kw):
            calls.append(key)
            return None
        with mock.patch.object(tracker, "fetch_options", side_effect=refused), \
                mock.patch.object(tracker, "refresh_insights") as ins:
            r1 = tracker.check(CONFIG, self.store)
            self.assertEqual(len(calls), 1)  # stopped at the first refusal
            ins.assert_not_called()  # no date comparisons while Google refuses
            g = self.store.load_state()["google"]
            self.assertEqual(g["refused_runs"], 1)
            self.assertIn("pause_until", g["checkers"][tracker.CHECKER])
            r2 = tracker.check(CONFIG, self.store)  # inside the 20-minute pause: nothing searched
            self.assertTrue(r2["paused"])
            self.assertEqual(len(calls), 1)
            tracker.check(CONFIG, self.store, force=True)  # the Check now button ignores the pause
            self.assertEqual(len(calls), 2)
            self.assertEqual(self.store.load_state()["google"]["refused_runs"], 2)
        self.assertFalse(r1["paused"])
        tracker.check(CONFIG, self.store, force=True)  # Google answers again
        g = self.store.load_state()["google"]
        self.assertEqual(g["refused_runs"], 0)
        self.assertNotIn("pause_until", g["checkers"][tracker.CHECKER])
        self.assertTrue(g["last_answer_at"])

    def test_combined_trip_total_and_alerts(self):
        prices = {"LKO": 6521, "KNU": 9253, "IXD": 9988}

        def legs(key, settings, needed, **kw):
            origin, dest, depart, ret = key
            if (origin, dest) == ("BLR", "IXD") and ".." in depart:
                tracker._answered_empty.add(key)  # Diwali dates: not on sale yet
                return None
            code = dest if origin == "BLR" else origin
            if depart in ("2027-01-22", "2027-01-26") and code in prices and not ret:
                price = prices[code] if origin == "BLR" else prices[code] - 400
                return [tracker.Option(price, ("6E 1",), ("t",))]
            return fake_options(key, settings, needed)
        with mock.patch.object(tracker, "fetch_options", side_effect=legs):
            tracker.check(CONFIG, self.store, force=True)
            prices["LKO"] = 5000  # the Lucknow fare drops: one alert, about the total
            self.send.reset_mock()
            tracker.check(CONFIG, self.store, force=True)
        st = self.store.load_state()["watches"]["combo-home"]
        self.assertEqual(st["last"], 5000 + 4600)  # cheapest out (Lucknow) + cheapest back (Lucknow, 400 less)
        text = self.send.call_args[0][0]
        self.assertIn("Home", text)
        self.assertNotIn("Bengaluru - Lucknow", text)  # the flight itself sends nothing

    def test_daily_summary_once_after_two_pm(self):
        tracker.check(CONFIG, self.store, force=True)  # prices for every trip
        settings, watches = tracker.load_config(CONFIG)
        state = self.store.load_state()
        report = {}
        for hh, mm in ((13, 50), (14, 0), (14, 10)):
            now = tracker.datetime(2026, 12, 2, hh, mm, tzinfo=tracker.IST)
            with mock.patch.object(tracker, "send", return_value=True) as send:
                REAL_DAILY_SUMMARY(settings, watches, state, self.store, now, False, report)
            if (hh, mm) == (14, 0):
                text, _, _, buttons = send.call_args[0]
                self.assertIn("Your flights", text)
                self.assertIn("<b>Home</b>", text)
                self.assertNotIn("Bengaluru - Lucknow", text)  # its flights show inside Home
            else:
                send.assert_not_called()  # not before 2 pm, and only once a day
        self.assertEqual(state["summary_sent_on"], "2026-12-02")

    def test_book_now_is_its_own_message(self):
        price = {"v": 30000}

        def opts(key, settings, needed, **kw):
            out = fake_options(key, settings, needed)
            if key[0] == "DEL":
                return [tracker.Option(price["v"], o.flights, o.times) for o in out]
            return out
        with mock.patch.dict(tracker.DEFAULT_SETTINGS, {"alerts": ["book", "problem"]}), \
                mock.patch.object(tracker, "fetch_options", side_effect=opts):
            for v in (30000, 30200, 29900, 30100):  # a few ordinary checks
                price["v"] = v
                tracker.check(CONFIG, self.store, force=True)
            sent = [c[0][0] for c in self.send.call_args_list]
            self.assertFalse(any("Parents" in x for x in sent))  # small moves: no Telegram at all
            self.assertEqual(sum("Phuket" in x for x in sent), 1)  # (made-up Phuket price is under its target: told once)
            price["v"] = 27000  # lowest in 14 days
            tracker.check(CONFIG, self.store, force=True)
            price["v"] = 26900  # still about the same low: told once
            tracker.check(CONFIG, self.store, force=True)
        texts = [c[0][0] for c in self.send.call_args_list]
        book = [x for x in texts if "BOOK NOW" in x and "Parents" in x]
        self.assertEqual(len(book), 1)
        self.assertTrue(book[0].startswith("🟢"))
        self.assertIn("Parents", book[0])
        self.assertIn("lowest in 14 days", book[0])

    def test_problem_alert_once_a_day(self):
        state = {"updated_at": "2026-12-09T03:00:00+05:30", "google": {"last_problem": "vercel: empty answer"}}
        settings = {"alerts": ["book", "problem"]}
        report = {}
        now = tracker.datetime(2026, 12, 9, 10, 0, tzinfo=tracker.IST)
        tracker._maybe_problem_alert(settings, state, now, False, report)
        tracker._maybe_problem_alert(settings, state, now + tracker.timedelta(hours=1), False, report)
        self.assertEqual(self.send.call_count, 1)
        self.assertIn("No new prices for 7 hours", self.send.call_args[0][0])

    def test_backup_leg_needs_to_be_clearly_cheaper(self):
        settings, watches = tracker.load_config(CONFIG)
        c = settings["combos"][0]
        price = {("BLR", "LKO", "2027-01-22"): 7000, ("BLR", "KNU", "2027-01-22"): 6000,
                 ("BLR", "IXD", "2027-01-22"): 8000, ("BLR", "LKO", "2027-01-23"): 7600,
                 ("BLR", "IXD", "2027-01-23"): 9000, ("LKO", "BLR", "2027-01-26"): 6000,
                 ("IXD", "BLR", "2027-01-26"): 8000}
        wstate = {w.id: {"last": price[(w.origin, w.destination, w.depart)], "misses": 0} for w in c.outs + c.backs}
        total, out_w, _ = tracker.combo_best(c, wstate)
        self.assertEqual((out_w.destination, total), ("LKO", 13000))  # Kanpur only Rs 1,000 cheaper: Lucknow wins
        wstate[[w for w in c.outs if w.destination == "KNU"][0].id]["last"] = 5400
        total, out_w, _ = tracker.combo_best(c, wstate)
        self.assertEqual((out_w.destination, total), ("KNU", 11400))  # Rs 1,600 cheaper: Kanpur wins

    def test_urgent_watch_every_move(self):
        price = {"v": 33475}

        def opts(key, settings, needed, **kw):
            if key == ("BLR", "BKK", "2027-01-26", "2027-01-31"):
                return [tracker.Option(price["v"], ("IX 896", "6E 1214"), ("t", "t"))]
            return fake_options(key, settings, needed)
        with mock.patch.dict(tracker.DEFAULT_SETTINGS, {"alerts": ["book", "problem"]}), \
                mock.patch.object(tracker, "fetch_options", side_effect=opts):
            tracker.check(CONFIG, self.store, force=True)
            self.send.reset_mock()
            price["v"] = 33950  # up Rs 475
            tracker.check(CONFIG, self.store, force=True)
            price["v"] = 34000  # up only Rs 50: quiet
            tracker.check(CONFIG, self.store, force=True)
        moves = [c[0][0] for c in self.send.call_args_list if c[0][0].startswith("🔔")]
        self.assertEqual(len(moves), 1)
        self.assertIn("↑ ₹475", moves[0])

    def test_not_on_sale_is_not_google_refusing(self):
        def not_on_sale(key, settings, needed, **kw):
            tracker._answered_empty.add(key)  # what a window search does when no dates are on sale
            return None
        with mock.patch.object(tracker, "fetch_options", side_effect=not_on_sale):
            report = tracker.check(CONFIG, self.store, force=True)
        g = self.store.load_state()["google"]
        self.assertEqual(report["answered"], report["checked"])
        self.assertEqual(g.get("refused_runs"), 0)
        self.assertFalse(any("no prices" in c[0][0] for c in self.send.call_args_list))

    def test_date_comparison_spreads_over_runs(self):
        loads = []

        def counted(origin, destination, start, end, days, settings):
            loads.append((origin, destination, start, days))
            return fake_grid(origin, destination, start, end, days, settings)
        _, watches = tracker.load_config(CONFIG)
        settings = dict(tracker.DEFAULT_SETTINGS)
        now = tracker.datetime(2026, 11, 27, 6, 0, tzinfo=tracker.IST)
        with mock.patch.object(tracker, "_date_grid", side_effect=counted):
            with mock.patch.object(tracker, "out_of_time", side_effect=lambda: len(loads) >= 5):
                first = tracker.refresh_insights(watches, settings, self.store, now)
            self.assertFalse(any(v.get("ok") for k, v in first.items() if k != tracker.DATE_PRICES_KEY))
            self.store.save_latest({"insights": first})
            done_before = len(loads)
            second = tracker.refresh_insights(watches, settings, self.store, now)
        sid = watches[0].search_id
        self.assertTrue(second[sid]["ok"])
        self.assertTrue(second[sid]["similar"])
        starts = [x for x in loads[done_before:]]
        self.assertEqual(len(set(starts)), len(starts))  # no date loaded twice in the second run
        self.assertFalse(set(loads[:done_before]) & set(loads[done_before:]))  # nor again after the first

    def test_budget_cut_does_not_count_as_missing(self):
        budget = {"used_up": False}

        def partial(key, settings, needed, **kw):
            budget["used_up"] = True  # the budget runs out during this search
            return [tracker.Option(10000, ("ZZ 1", "ZZ 2") if key[3] else ("ZZ 1",), ("t", "t"))]
        with mock.patch.object(tracker, "fetch_options", side_effect=partial), \
                mock.patch.object(tracker, "out_of_time", side_effect=lambda: budget["used_up"]):
            tracker.check(CONFIG, self.store)
        state = self.store.load_state()
        cut = [sid for sid, info in state["searches"].items() if not info["ok"]]
        self.assertEqual(len(cut), 1)  # the search the budget ran out in: retried next run
        _, watches = tracker.load_config(CONFIG)
        for w in watches:
            if w.search_id == cut[0] and w.flights and all(f != tracker.ANY and "|" not in f for f in w.flights):
                self.assertNotIn(w.id, state["watches"])  # exact flights not reached: not marked as a miss

    def test_default_alerts_are_price_changes_only(self):
        with mock.patch.dict(tracker.DEFAULT_SETTINGS, {"alerts": ["drop", "rise", "target"]}):
            tracker.check(CONFIG, self.store)  # first prices: no "started" message (a target hit is allowed)
            self.assertFalse(any("Flight tracker started" in c[0][0] for c in self.send.call_args_list))
            state = self.store.load_state()
            for info in state["searches"].values():
                info["checked_at"] = "2000-01-01T00:00:00+05:30"  # make everything due again
            self.store.save_state(state)
            cheaper = lambda key, settings, needed, **kw: [  # noqa: E731
                tracker.Option(o.price - 2000, o.flights, o.times) for o in fake_options(key, settings, needed)]
            with mock.patch.object(tracker, "fetch_options", side_effect=cheaper):
                tracker.check(CONFIG, self.store)
        sent = self.send.call_args[0][0]
        self.assertIn("🔻", sent)
        self.assertIn("lowest yet", sent)
        self.assertNotIn("started", sent)

    def test_insights_saved_for_dashboard(self):
        tracker.check(CONFIG, self.store)
        ins = self.store.load_latest()["insights"]["BLR|HKT|2027-01-22|2027-01-26"]
        self.assertTrue(ins["ok"])
        self.assertEqual(ins["days"], 4)
        self.assertTrue(all(datetime.fromisoformat(x["depart"]).weekday() == 4 for x in ins["similar"]))  # Fridays
        self.assertEqual(len(ins["nearby"]), 9)  # Thu/Fri/Sat x Mon/Tue/Wed
        self.assertEqual(ins["yours"], 30400)

    def test_insights_drop_nonsense_prices(self):
        def glitchy(origin, destination, start, end, days, settings):
            out = fake_grid(origin, destination, start, end, days, settings)
            if days == 2:  # e.g. Sat -> Mon
                out = {k: 413 for k in out}
            return out
        _, watches = tracker.load_config(CONFIG)
        w = next(x for x in watches if x.destination == "HKT")
        r = tracker.trip_insights(w, tracker.DEFAULT_SETTINGS, datetime(2026, 11, 27).date(), grid_fn=glitchy)
        self.assertNotIn(413, [x["price"] for x in r["nearby"]])
        self.assertEqual(sum(1 for x in r["nearby"] if x["price"] is None), 1)

    def test_flexible_watch_takes_cheapest_date(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
            fh.write('[[watch]]\nname="flex"\nfrom="BLR"\nto="HKT"\ndepart="2027-01-15"\ndepart_until="2027-01-31"\n')
        tracker.check(Path(fh.name), self.store)
        st = self.store.load_state()["watches"]["flex"]
        self.assertEqual((st["last"], st["last_flights"]), (20000, ["2027-01-17"]))

    def test_any_return_takes_cheapest_matching_pair(self):
        _, watches = tracker.load_config(CONFIG)
        w = next(x for x in watches if x.flights and tracker.ANY in x.flights)
        opts = [tracker.Option(36661, ("QP 623", "IX 931"), ()), tracker.Option(39089, ("6E 1217", "IX 931"), ()),
                tracker.Option(42850, ("6E 1217", "6E 1218"), ()), tracker.Option(30000, ("AI 1", "IX 931"), ())]
        self.assertEqual(tracker.pick(w, opts).flights, ("QP 623", "IX 931"))  # either outbound; Air India is not
        self.assertEqual(len(tracker.matching_options(w, opts)), 3)
        self.assertTrue(tracker.all_found({w.flights}, [o.flights for o in opts]))
        self.assertFalse(tracker.all_found({w.flights}, [("AI 1", "IX 931")]))
        self.assertEqual(tracker.normalize_flight("6e1217 | qp 623"), "6E 1217|QP 623")

    def test_due_after_interval(self):
        now = datetime(2027, 1, 1, 12, 0, tzinfo=tracker.IST)
        searches = {"A|B|2027-01-02|": {"checked_at": (now - timedelta(minutes=20)).isoformat(), "ok": True}}
        key = ("A", "B", "2027-01-02", None)
        self.assertFalse(tracker._due(key, searches, now, 30, False))
        searches["A|B|2027-01-02|"]["checked_at"] = (now - timedelta(minutes=26)).isoformat()
        self.assertTrue(tracker._due(key, searches, now, 30, False))
        searches["A|B|2027-01-02|"]["ok"] = False
        searches["A|B|2027-01-02|"]["checked_at"] = now.isoformat()
        self.assertTrue(tracker._due(key, searches, now, 30, False))  # failed last time: retry


class FlexibleConfig(unittest.TestCase):
    def load(self, body):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
            fh.write(body)
        return tracker.load_config(Path(fh.name))

    def test_window_and_trip_days(self):
        _, (w,) = self.load('[[watch]]\nname="x"\nfrom="BLR"\nto="SIN"\ndepart="2027-03-01"\n'
                            'depart_until="2027-03-10"\ntrip_days=5\n')
        self.assertTrue(w.flexible)
        self.assertEqual(w.search_id, "BLR|SIN|2027-03-01..2027-03-10|5d")

    def test_return_window(self):
        _, (w,) = self.load('[[watch]]\nname="x"\nfrom="BLR"\nto="IXD"\ndepart="2027-10-23"\n'
                            'depart_until="2027-10-27"\nreturn="2027-10-31"\nreturn_until="2027-11-01"\n'
                            'quiet_until="2027-02-01"\ncheck_every_hours=6\n')
        self.assertEqual(w.search_id, "BLR|IXD|2027-10-23..2027-10-27|2027-10-31..2027-11-01")
        self.assertEqual((w.quiet_until, w.check_every_hours, w.last_date), ("2027-02-01", 6.0, "2027-10-27"))

    def test_rejects_bad_windows(self):
        bad = ['depart_until="2027-03-10"\nreturn="2027-03-09"\n',          # comes back inside the departure window
               'return="2027-03-12"\nreturn_until="2027-03-13"\n',          # return window without a departure window
               'depart_until="2027-03-10"\nreturn="2027-03-12"\ntrip_days=3\n',
               'depart_until="2027-03-10"\nreturn="2027-03-14"\nreturn_until="2027-03-12"\n']
        for extra in bad:
            with self.assertRaises(tracker.ConfigError, msg=extra):
                self.load('[[watch]]\nname="x"\nfrom="BLR"\nto="SIN"\ndepart="2027-03-01"\n' + extra)

    def test_trip_days_needs_window(self):
        with self.assertRaises(tracker.ConfigError):
            self.load('[[watch]]\nname="x"\nfrom="BLR"\nto="SIN"\ndepart="2027-03-01"\ntrip_days=5\n')


ENV = {"DASHBOARD_PASSWORD": "open sesame", "CRON_SECRET": "s3cret"}


class WebApp(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, ENV)
        p.start()
        self.addCleanup(p.stop)
        for k in ("UPSTASH_REDIS_REST_URL", "KV_REST_API_URL", "VERCEL", "APP_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
            os.environ.pop(k, None)
        self.store = redis()
        g = mock.patch.object(app, "get_store", return_value=self.store)
        g.start()
        self.addCleanup(g.stop)

    def call(self, method, path, headers=None, body=b""):
        return app.handle(method, path, {"host": "example.test", **(headers or {})}, body)

    def login(self):
        status, headers, _ = self.call("POST", "/login", body=b"password=open+sesame")
        self.assertEqual(status, 303)
        cookie = dict(headers)["Set-Cookie"].split(";")[0]
        return {"cookie": cookie}

    def test_dashboard_needs_password(self):
        status, _, body = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'name="password"', body)
        self.assertNotIn(b"Bengaluru", body)

    def test_wrong_password(self):
        with mock.patch.object(app.time, "sleep"):
            status, _, body = self.call("POST", "/login", body=b"password=nope")
        self.assertEqual(status, 401)

    def test_login_then_dashboard(self):
        status, _, body = self.call("GET", "/", self.login())
        self.assertEqual(status, 200)
        self.assertIn(b"Bengaluru", body)
        self.assertIn(b'"check_now"', body)

    def test_vercel_rewrite_path(self):
        status, _, body = self.call("GET", "/api/index?path=/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_session_expires_and_changes_with_password(self):
        token = app.make_session(now=1000)
        self.assertTrue(app.valid_session(token, now=1001))
        self.assertFalse(app.valid_session(token, now=1000 + app.SESSION_SECONDS + 1))
        with mock.patch.dict(os.environ, {"DASHBOARD_PASSWORD": "new"}):
            self.assertFalse(app.valid_session(token, now=1001))
        self.assertFalse(app.valid_session("123.forged", now=1))

    def test_cron_needs_secret(self):
        self.assertEqual(self.call("POST", "/api/cron")[0], 401)
        self.assertEqual(self.call("POST", "/api/cron", {"authorization": "Bearer wrong"})[0], 401)
        with mock.patch.object(tracker, "check", return_value={"checked": 2, "answered": 2, "alerts": 0,
                                                               "exit_code": 0}) as chk:
            status, _, body = self.call("POST", "/api/cron", {"authorization": "Bearer s3cret"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["checked"], 2)
        self.assertFalse(chk.call_args.kwargs["summary"])
        with mock.patch.object(tracker, "check", return_value={}) as chk:
            self.call("GET", "/api/cron/summary", {"authorization": "Bearer s3cret"})
        self.assertTrue(chk.call_args.kwargs["summary"])

    def test_check_now_requires_login_and_skips_when_busy(self):
        self.assertEqual(dict(self.call("POST", "/check-now")[1])["Location"], "/login")
        auth = self.login()
        self.store.acquire_lock(60)
        other = store_mod.RedisStore(self.store.url, self.store.token, opener=self.store._open)
        with mock.patch.object(app, "get_store", return_value=other):
            status, headers, _ = self.call("POST", "/check-now", auth)
        self.assertEqual(dict(headers)["Location"], "/?checked=busy")

    def test_setup_page_lists_missing_pieces(self):
        status, _, body = self.call("GET", "/setup", self.login())
        self.assertEqual(status, 200)
        self.assertIn(b"Telegram alerts", body)
        self.assertIn(b"QStash not connected", body)

    def test_app_files_are_public_and_dashboard_is_installable(self):
        for path, ctype in (("/manifest.webmanifest", "application/manifest+json"), ("/sw.js", "text/javascript"),
                            ("/icon-192.png", "image/png"), ("/apple-touch-icon.png", "image/png")):
            status, headers, body = self.call("GET", path)
            self.assertEqual(status, 200, path)
            self.assertTrue(dict(headers)["Content-Type"].startswith(ctype), path)
            self.assertTrue(body)
        manifest = json.loads(self.call("GET", "/manifest.webmanifest")[2])
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual({i["sizes"] for i in manifest["icons"]}, {"192x192", "512x512"})
        _, _, login = self.call("GET", "/")
        self.assertIn(b'rel="manifest"', login)
        self.assertIn(b'caches.delete("flight-prices-v1")', login)
        _, _, dash = self.call("GET", "/", self.login())
        self.assertIn(b'rel="manifest"', dash)
        self.assertNotIn(b"<!--__PWA_HEAD__-->", dash)

    def test_schedule_request(self):
        sent = {}

        def opener(req, timeout=None):
            sent["url"], sent["headers"] = req.full_url, dict(req.header_items())
            return io.BytesIO(b'{"scheduleId":"flight-tracker-check"}')
        with mock.patch.dict(os.environ, {"QSTASH_TOKEN": "q"}):
            app.create_schedule("https://my-app.vercel.app", opener)
        self.assertEqual(sent["url"], "https://qstash.upstash.io/v2/schedules/https://my-app.vercel.app/api/cron")
        self.assertEqual(sent["headers"]["Upstash-cron"], "*/10 * * * *")
        self.assertEqual(sent["headers"]["Upstash-forward-authorization"], "Bearer s3cret")


if __name__ == "__main__":
    unittest.main()
