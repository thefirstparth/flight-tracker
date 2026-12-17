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
print("\n== Same Tue-Sun trip, other weeks (cheapest direct round trip, any airline)")
d = date(2026, 12, 22)
while d <= date(2027, 2, 23):
    ok, p = t._price_on("BLR", "BKK", d.isoformat(), (d + timedelta(days=5)).isoformat(), s)
    print(f"   {d:%a %d %b} -> {(d + timedelta(days=5)):%a %d %b}: {t.inr(p) if p else ('no answer' if not ok else 'none')}"
          + ("   <== yours" if d == date(2027, 1, 26) else ""))
    time.sleep(3)
    d += timedelta(days=7)
print("\n== A day earlier or later (cheapest direct round trip)")
for dd in (25, 26, 27):
    for rr in (30, 31, 32):
        dep, ret = date(2027, 1, dd), date(2027, 1, 1) + timedelta(days=rr - 1)
        if (dd, rr) == (26, 31):
            continue
        ok, p = t._price_on("BLR", "BKK", dep.isoformat(), ret.isoformat(), s)
        print(f"   {dep:%a %d %b} -> {ret:%a %d %b}: {t.inr(p) if p else ('no answer' if not ok else 'none')}")
        time.sleep(3)
