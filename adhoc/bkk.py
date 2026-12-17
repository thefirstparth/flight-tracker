"""One-off check (not part of the tracker): BLR-BKK Tue 26 Jan -> Sun 31 Jan 2027,
IX 896 out, 6E 1214 back. Prices the exact pair, Google's history and usual range,
the same Tue-Sun trip in other weeks, and a day either side."""
import json, statistics, sys, time
from datetime import date, timedelta
sys.path.insert(0, ".")
import tracker as t

s = dict(t.DEFAULT_SETTINGS)
t._deadline = time.monotonic() + 420
key = ("BLR", "BKK", "2027-01-26", "2027-01-31")
opts = t.fetch_options(key, s, {("IX 896", "6E 1214")}) or []
print("\n== Exact dates, direct round trips (cheapest first)")
for o in opts[:15]:
    mark = "  <== your flights" if o.flights == ("IX 896", "6E 1214") else ""
    print(f"   {t.inr(o.price):>9}  {' / '.join(o.flights):<18} {' / '.join(o.times)}{mark}")
g = t._google_insights.get(key)
if g:
    hist = [p for _, p in g["history"]]
    print(f"\n== Google: usual {t.inr(g['low'])}-{t.inr(g['high'])}, typical {t.inr(g['typical']) if g.get('typical') else '-'}, now {t.inr(g['now'])}")
    if hist:
        print(f"   last {len(hist)} days: low {t.inr(min(hist))}, high {t.inr(max(hist))}, median {t.inr(statistics.median(hist))}")
        for d, p in g["history"][-21::3]:
            print(f"   {d}  {t.inr(p)}")
print("\n(quick check: exact dates only)")
