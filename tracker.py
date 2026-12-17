#!/usr/bin/env python3
"""Direct-flight price tracker with Telegram / email alerts.

Reads watches.toml, asks Google Flights (through the open-source `flights`
library, github.com/punitarani/fli) for current direct-flight prices, saves
every price in data/, and sends an alert when a price drops, reaches your
target, climbs fast, or a watched flight disappears.

Usage:
  python tracker.py                 check the watches that are due, send alerts
  python tracker.py --force         check every watch now
  python tracker.py --summary       also send a summary of every watch
  python tracker.py --dry-run       check and print only; send and save nothing
  python tracker.py --test-notify   send a test message to check your setup

On Vercel the same check runs from app.py (see README.md); prices are stored
in Upstash Redis there and in data/ everywhere else (store.py).

Alert channels are configured with environment variables (GitHub secrets):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
  EMAIL_TO, EMAIL_PASSWORD (+ optional EMAIL_FROM, EMAIL_USERNAME,
  SMTP_HOST [smtp.gmail.com], SMTP_PORT [465])
With none set, alerts are only printed.
"""
from __future__ import annotations

import argparse
import html as _html
import json
import os
import re
import smtplib
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

from store import EVENT_FIELDS, HISTORY_FIELDS, FileStore, open_store  # noqa: F401

HERE = Path(__file__).resolve().parent
# The flights library waits up to 60 s for a Google request by default; healthy
# answers take under a second, so give up on a stuck request much sooner.
os.environ.setdefault("FLI_TIMEOUT", "6")
IST = timezone(timedelta(hours=5, minutes=30))

# Google answers some requests with a short error, at random, so a request is
# retried a couple of times. More than that only makes Google refuse for longer:
# when a search gets no answer at all, the run stops and the next runs pause
# (BACKOFF_MINUTES), so a refusing Google is left alone instead of hammered.
SEARCH_ATTEMPTS = 2  # each try is already up to 3 page loads inside the flights library
RETRY_WAIT_SECONDS = (2,)
BACKOFF_MINUTES = (20, 40, 60)  # pause after 1, 2, 3+ runs in a row with no answer
_last_problem: str | None = None  # what the last failed request looked like, for logs and status
_last_response: str | None = None  # the start of Google's last empty answer, for the logs
# Each place that runs checks (Vercel, GitHub) pauses on its own: Google may
# refuse one set of servers and answer another.
CHECKER = os.environ.get("CHECKER") or ("vercel" if os.environ.get("VERCEL") else "local")


def _problem(e: Exception | None) -> str:
    """A short description of why Google gave no prices: rate limit, other HTTP error, timeout or empty."""
    global _last_problem
    global _last_response
    if isinstance(e, NotAnswered):
        e = None
    if e is None:
        text = "empty answer (Google refused or returned nothing)"
        if _last_response:
            log(f"      Google's answer: {_last_response}")
            _last_response = None
    else:
        status = getattr(getattr(e, "response", None), "status_code", None)
        msg = str(e)
        if status == 429 or "429" in msg:
            text = "HTTP 429: rate limited by Google"
        elif status:
            text = f"HTTP {status}"
        elif "timeout" in type(e).__name__.lower() or "timed out" in msg.lower():
            text = "timed out"
        else:
            text = type(e).__name__
    _last_problem = text
    return text
PAUSE_BETWEEN_SEARCHES = 1
PAUSE_BETWEEN_DATES = 3  # date comparisons load many pages: go slowly
DATE_PRICES_KEY = "_date_prices"  # inside the saved comparisons: each date's price and when it was loaded
# Round trips: Google's outbound list already shows each outbound flight's
# cheapest round-trip price, so returns are priced only for the watched
# outbound flights plus this many of the cheapest ones.
ROUND_TRIP_CHEAPEST_OUTBOUND = 2
ROUND_TRIP_OUTBOUND_OPTIONS = 8  # fallback path (library's own expansion)
# Full re-searches of a round trip when a watched pair is still missing
# (each request inside is already retried).
ROUND_TRIP_ATTEMPTS = 2
# After this many seconds a run stops starting new searches and retrying, so a
# bad day at Google cannot run up the host's limits. Whatever was found is saved.
RUN_BUDGET_SECONDS = 8 * 60
_deadline: float | None = None


def out_of_time() -> bool:
    return _deadline is not None and time.monotonic() > _deadline


# Checks in a row with no prices at all before a "tracker broken" alert.
BROKEN_RUNS_ALERT = 3

AIRLINE_NAMES = {
    "6E": "IndiGo", "QP": "Akasa Air", "AI": "Air India", "IX": "Air India Express",
    "SG": "SpiceJet", "UK": "Vistara", "SQ": "Singapore Airlines", "TR": "Scoot",
    "TG": "Thai Airways", "FD": "Thai AirAsia", "AK": "AirAsia", "MH": "Malaysia Airlines",
    "EK": "Emirates", "FZ": "flydubai", "EY": "Etihad", "QR": "Qatar Airways",
    "G9": "Air Arabia", "WY": "Oman Air", "UL": "SriLankan", "VN": "Vietnam Airlines",
    "VJ": "VietJet", "CX": "Cathay Pacific", "BA": "British Airways", "LH": "Lufthansa",
}

DEFAULT_SETTINGS = {
    "currency": "INR",
    "adults": 1,
    "direct_only": True,
    "drop_alert_rupees": 500,
    "drop_alert_percent": 3,
    "rise_alerts": True,
    "rise_alert_rupees": 1000,
    "rise_alert_percent": 10,
    "missing_checks_alert": 3,
    "send_dashboard": True,  # attach the dashboard file to summaries (file mode only)
    "check_every_minutes": 30,  # how often each watch is refreshed
    # Telegram/email only for these (price changes on tracked flights). Also
    # possible: "missing", "back", "broken" (tracker not getting prices), "started".
    # Telegram buzzes only for: "book" (a real low: lowest in 14 days, below
    # Google's usual range, or at your target) and "problem" (no prices for hours).
    # Also possible: "drop", "rise" (small moves; the 2 pm summary shows them anyway).
    "alerts": ["book", "problem"],
    "daily_summary": False,
    "summary_time": "",  # e.g. "14:00": one Telegram summary of every trip each day, at the first check after this (IST)
    # Dashboard-only comparisons: similar trips within +/- 30 days and +/- 1 day.
    "insights": True,
    "insights_every_hours": 24,
    "owner_name": "",  # shown in the dashboard greeting, e.g. "Parth"
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Watch:
    id: str
    name: str
    origin: str
    destination: str
    depart: str
    ret: str | None
    flights: tuple[str, ...] | None  # None = cheapest direct option
    target: float | None
    trip: str = ""  # groups watches on the dashboard
    # Flexible dates: cheapest day between depart and depart_until (one way),
    # or cheapest trip of trip_days days starting in that window (round trip).
    depart_until: str | None = None
    trip_days: int | None = None
    who: str = ""  # optional label shown on the dashboard, e.g. "Parents"
    # Round trip with a window at both ends: leave any day from depart to
    # depart_until, come back any day from return to return_until.
    return_until: str | None = None
    quiet_until: str | None = None  # tracked, but no Telegram alerts before this date
    check_every_hours: float | None = None  # this watch only; default: check_every_minutes
    # Optional time windows, local airport time ("07:00", "16:00"): only flights
    # that leave / land inside them count for this watch.
    out_depart: tuple[str, str] | None = None
    out_arrive: tuple[str, str] | None = None
    back_depart: tuple[str, str] | None = None
    back_arrive: tuple[str, str] | None = None
    # Part of a combined trip ([[combo]]): "out" or "back". Such a watch sends no
    # alerts of its own; the combined trip does, on its total.
    combo: str = ""
    leg: str = ""
    # In a combined trip: only pick this flight when it is at least this much cheaper
    # than the other choices (e.g. a backup destination). 0 = an equal choice.
    only_if_cheaper_by: float = 0
    # Urgent watch: searched first in every run, and a Telegram message on every
    # price change of CHANGE_ALERT_RUPEES or more (up or down).
    priority: bool = False

    @property
    def flexible(self) -> bool:
        return self.depart_until is not None

    @property
    def last_date(self) -> str:
        """The last day this watch could depart (it stops after this)."""
        return self.depart_until or self.depart

    @property
    def search_id(self) -> str:
        return search_id(self.search_key)

    @property
    def search_key(self) -> tuple:
        if self.flexible:
            if self.ret:  # return window
                return (self.origin, self.destination, f"{self.depart}..{self.depart_until}",
                        f"{self.ret}..{self.return_until or self.ret}")
            return (self.origin, self.destination, f"{self.depart}..{self.depart_until}",
                    f"{self.trip_days}d" if self.trip_days else None)
        return (self.origin, self.destination, self.depart, self.ret)


@dataclass(frozen=True)
class Option:
    price: float
    flights: tuple[str, ...]
    times: tuple[str, ...]
    # Per leg: {"flight", "airline", "from", "to", "dep", "arr", "minutes"}
    # (local airport times, ISO format). Not used for comparisons.
    legs: tuple = field(default=(), compare=False)


def search_id(key: tuple) -> str:
    origin, destination, depart, ret = key
    return "|".join([origin, destination, depart, ret or ""])


class ConfigError(Exception):
    pass


ANY = "any"


def normalize_flight(text: str) -> str:
    """'6e1457', '6E-1457', '6E 01457' -> '6E 1457'; 'any' or '*' -> 'any'
    (any direct flight that way, cheapest wins); '6E 1217 | QP 623' -> either
    flight (the first one listed is the preferred one)."""
    if str(text).strip().lower() in (ANY, "*"):
        return ANY
    if "|" in str(text):
        return "|".join(normalize_flight(part) for part in str(text).split("|"))
    m = re.fullmatch(r"\s*([A-Za-z0-9]{2})\s*-?\s*(\d{1,5})\s*", str(text))
    if not m:
        raise ConfigError(f"flight {text!r} should look like '6E 1457'")
    return f"{m.group(1).upper()} {int(m.group(2))}"


def _date_text(value, field: str, name: str) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError as e:
        raise ConfigError(f"watch {name!r}: {field} {value!r} is not a YYYY-MM-DD date") from e


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def default_trip(origin: str, destination: str, depart: str, ret: str | None) -> str:
    a, b = sorted((origin, destination))
    return f"{a} - {b}, {depart}" + (f" to {ret}" if ret else "")


def load_config(path: Path) -> tuple[dict, list[Watch]]:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    settings = dict(DEFAULT_SETTINGS)
    for key, value in raw.get("settings", {}).items():
        if key not in DEFAULT_SETTINGS:
            raise ConfigError(f"unknown setting {key!r} (known: {', '.join(DEFAULT_SETTINGS)})")
        settings[key] = value

    watches, seen = [], set()
    for i, w in enumerate(raw.get("watch", []), 1):
        name = str(w.get("name") or f"watch {i}")
        wid = slugify(name)
        if wid in seen:
            raise ConfigError(f"two watches are named {name!r}; names must differ")
        seen.add(wid)
        try:
            origin, destination = str(w["from"]).upper(), str(w["to"]).upper()
            depart = _date_text(w["depart"], "depart", name)
        except KeyError as e:
            raise ConfigError(f"watch {name!r} is missing {e.args[0]!r}") from e
        for code in (origin, destination):
            if not re.fullmatch(r"[A-Z]{3}", code):
                raise ConfigError(f"watch {name!r}: {code!r} is not a 3-letter airport code")
        ret = _date_text(w["return"], "return", name) if w.get("return") else None
        if ret and ret < depart:
            raise ConfigError(f"watch {name!r}: return is before depart")
        until = _date_text(w["depart_until"], "depart_until", name) if w.get("depart_until") else None
        trip_days = int(w["trip_days"]) if w.get("trip_days") else None
        ret_until = _date_text(w["return_until"], "return_until", name) if w.get("return_until") else None
        if ret_until and not ret:
            raise ConfigError(f"watch {name!r}: return_until needs return (the first possible return day)")
        if ret_until and ret_until < ret:
            raise ConfigError(f"watch {name!r}: return_until is before return")
        if ret_until and not until:
            raise ConfigError(f"watch {name!r}: return_until needs depart_until (a departure window too)")
        if until:
            if until < depart:
                raise ConfigError(f"watch {name!r}: depart_until is before depart")
            if w.get("flights"):
                raise ConfigError(f"watch {name!r}: a flexible-date watch (depart_until) tracks the cheapest "
                                  "direct flights, so it takes no flights list")
            if ret and trip_days:
                raise ConfigError(f"watch {name!r}: give either return (and return_until) or trip_days, not both")
            if ret and ret <= until:
                raise ConfigError(f"watch {name!r}: the return window must start after depart_until")
            if trip_days is not None and not 1 <= trip_days <= 30:
                raise ConfigError(f"watch {name!r}: trip_days must be 1 to 30")
        elif trip_days:
            raise ConfigError(f"watch {name!r}: trip_days needs depart_until (a date window)")
        flights = None
        if w.get("flights"):
            flights = tuple(normalize_flight(f) for f in w["flights"])
            if all(f == ANY for f in flights):
                flights = None  # "any" both ways is simply the cheapest direct option
            legs = 2 if ret else 1
            if len(flights) != legs:
                raise ConfigError(
                    f"watch {name!r}: list {legs} flight(s) (one per direction), got {len(flights)}")
        target = float(w["target"]) if w.get("target") else None
        trip = str(w.get("trip") or default_trip(origin, destination, depart, ret or until))
        quiet = _date_text(w["quiet_until"], "quiet_until", name) if w.get("quiet_until") else None
        every = float(w["check_every_hours"]) if w.get("check_every_hours") else None
        if every is not None and not 0.5 <= every <= 48:
            raise ConfigError(f"watch {name!r}: check_every_hours must be 0.5 to 48")
        windows = {}
        for field_name in ("out_depart", "out_arrive", "back_depart", "back_arrive"):
            if w.get(field_name):
                m = re.fullmatch(r"\s*([01]\d|2[0-3]):([0-5]\d)\s*-\s*([01]\d|2[0-3]):([0-5]\d)\s*", str(w[field_name]))
                if not m:
                    raise ConfigError(f"watch {name!r}: {field_name} must look like \"07:00-16:00\"")
                windows[field_name] = (f"{m[1]}:{m[2]}", f"{m[3]}:{m[4]}")
                if field_name.startswith("back") and not ret:
                    raise ConfigError(f"watch {name!r}: {field_name} needs a return date")
        combo, leg = str(w.get("combo") or ""), str(w.get("leg") or "")
        margin = float(w.get("only_if_cheaper_by") or 0)
        if margin and not combo:
            raise ConfigError(f"watch {name!r}: only_if_cheaper_by is for watches in a combo")
        if combo and leg not in ("out", "back"):
            raise ConfigError(f"watch {name!r}: a combo watch needs leg = \"out\" or \"back\"")
        watches.append(Watch(wid, name, origin, destination, depart, ret, flights, target, trip,
                             until, trip_days, str(w.get("who") or ""), ret_until, quiet, every, **windows,
                             combo=combo, leg=leg, only_if_cheaper_by=margin, priority=bool(w.get("priority"))))
    combos = []
    for c in raw.get("combo", []):
        cname = str(c.get("name") or "")
        legs = [w for w in watches if w.combo == cname]
        outs, backs = [w for w in legs if w.leg == "out"], [w for w in legs if w.leg == "back"]
        if not cname or not outs or not backs:
            raise ConfigError(f"combo {cname!r} needs a name and watches with combo = {cname!r}, leg out and back")
        combos.append(Combo("combo-" + slugify(cname), cname, str(c.get("who") or ""),
                            float(c["target"]) if c.get("target") else None,
                            _date_text(c["quiet_until"], "quiet_until", cname) if c.get("quiet_until") else None,
                            tuple(outs), tuple(backs)))
    for w in watches:
        if w.combo and w.combo not in {c.name for c in combos}:
            raise ConfigError(f"watch {w.name!r}: no [[combo]] named {w.combo!r}")
    settings["combos"] = combos
    return settings, watches


@dataclass(frozen=True)
class Combo:
    """A trip made of separate one-way tickets: the cheapest way there (any of
    the "out" watches) plus the cheapest way back (any of the "back" watches)."""
    id: str
    name: str
    who: str
    target: float | None
    quiet_until: str | None
    outs: tuple
    backs: tuple


def combo_best(combo: Combo, wstate: dict):
    """(total, out watch, back watch) from the legs' latest prices, or None."""
    def best(legs):
        priced = [(wstate[w.id]["last"], w) for w in legs
                  if (wstate.get(w.id) or {}).get("last") is not None and not wstate[w.id].get("misses")]
        # a backup choice (only_if_cheaper_by) has to beat the others by that much
        return min(priced, key=lambda x: (x[0] + x[1].only_if_cheaper_by, x[1].depart)) if priced else None
    out, back = best(combo.outs), best(combo.backs)
    if not out or not back:
        return None
    return out[0] + back[0], out[1], back[1]


def combo_message(kind: str, info: dict, c: Combo, st: dict, out_w: Watch, back_w: Watch, wstate: dict) -> str:
    price = st["last"]
    icon = {"drop": "🔻", "rise": "🔺", "target": "🎯"}.get(kind)
    if not icon:
        return ""
    if "ref" in info:
        diff = price - info["ref"]
        line = (f"<b>{inr(price)}</b> there and back  {'↓' if diff < 0 else '↑'} {inr(abs(diff))} "
                f"({abs(diff) / info['ref']:.0%})")
    else:
        line = f"<b>{inr(price)}</b> there and back · at or below your {inr(c.target)} target"
    lines = [f"{icon} <b>{esc(c.name)}</b>" + (f" · {esc(c.who)}" if c.who else ""), line]
    for label, w, place in (("Going", out_w, out_w.destination), ("Back", back_w, back_w.origin)):
        ws = wstate[w.id]
        lines.append(esc(f"{label}: {city_name(place)} · {' / '.join(ws.get('last_flights') or [])} · "
                         f"{_day(w.depart)} · {inr(ws['last'])}"))
    text = "\n".join(lines)
    _buttons[text] = _card_buttons(c.id, [("Book going", google_link(out_w)), ("Book back", google_link(back_w))])
    return text


# --------------------------------------------------------------------------
# Searching (the only part that touches Google Flights)
# --------------------------------------------------------------------------

def _flight_code(leg) -> str:
    airline = getattr(leg.airline, "name", str(leg.airline)).removeprefix("_")
    return f"{airline} {int(leg.flight_number) if str(leg.flight_number).isdigit() else leg.flight_number}"


_library_tuned = False


def _tune_library() -> None:
    """Turn off the library's own hidden retries (3 tries, up to a minute each):
    this tracker retries itself, quickly and within its time budget."""
    global _library_tuned
    if _library_tuned:
        return
    _library_tuned = True
    try:
        from fli.search import client as fli_client
        from tenacity import stop_after_attempt
        for name in ("get", "post"):
            method = getattr(fli_client.Client, name)
            if hasattr(method, "retry_with"):
                setattr(fli_client.Client, name, method.retry_with(stop=stop_after_attempt(1)))
    except Exception as e:  # a library update changed this; the tracker still works, just slower
        log(f"(could not tune the flights library: {type(e).__name__})")


# Outbound time windows per round-trip search, from the watches (set by check()).
_outbound_windows: dict[tuple, list[tuple]] = {}

# Google's own price insight for a search (typical range, 60-day history,
# cheaper-date suggestion), captured from the same answer as the flights.
_google_insights: dict[tuple, dict] = {}


def parse_price_insight(inner) -> dict | None:
    """Read Google's price-insight block from a shopping answer.

    Layout seen in Nov 2026 (not documented by Google; checked defensively):
    inner[5] = [level, [_, now], [_, typical], [_, typical - now], [_, range low],
                [_, range high], ..., [[[timestamp_ms, price], ...]] at index 10]
    inner[6] = [[[depart, return or None, [[_, price], token], ...], ...]]  (cheaper dates)
    """
    def num(x):
        return x[1] if isinstance(x, list) and len(x) > 1 and isinstance(x[1], (int, float)) else None
    try:
        b = inner[5]
        if not isinstance(b, list) or len(b) < 6:
            return None
        now, typical, low, high = num(b[1]), num(b[2]), num(b[4]), num(b[5])
        if not (now and low and high and 0 < low <= high):
            return None
        history = []
        raw = b[10] if len(b) > 10 and isinstance(b[10], list) else []
        if raw and isinstance(raw[0], list) and raw[0] and isinstance(raw[0][0], list):
            raw = raw[0]
        for point in raw:
            if isinstance(point, list) and len(point) == 2 and all(isinstance(v, (int, float)) for v in point):
                day = datetime.fromtimestamp(point[0] / 1000, IST).date().isoformat()
                history.append([day, float(point[1])])
        suggestions = []
        for item in (inner[6] or [[]])[0] if len(inner) > 6 and isinstance(inner[6], list) else []:
            if isinstance(item, list) and len(item) > 2 and isinstance(item[0], str):
                price = num(item[2][0]) if isinstance(item[2], list) and item[2] else None
                if price:
                    suggestions.append({"depart": item[0], "return": item[1], "price": float(price)})
        return {"level": b[0] if isinstance(b[0], int) else None, "now": float(now),
                "typical": float(typical) if typical else None, "low": float(low), "high": float(high),
                "history": history, "suggestions": suggestions}
    except (IndexError, TypeError, ValueError):
        return None


def _shopping(client, filters, locale: dict, key: tuple | None = None):
    """One Google Flights search: the flights, and (kept aside under `key`)
    Google's price insight from the same answer.

    Reads Google's ordinary search page (www.google.com/travel/flights?tfs=...),
    as the flights library does since version 0.11: since August 2026 Google's
    internal GetShoppingResults request needs a header only its own page
    script can make, and answers anything else with an empty error.
    """
    try:
        from fli.search._decoders import parse_flight_row
        from fli.search._tfs import build_tfs, fetch_payload, page_url
    except ImportError:  # library changed: flights only
        return client._fetch_flights(filters, capture_session=True, **locale)
    url = page_url(build_tfs(filters), locale.get("currency"), locale.get("language"), locale.get("country"))
    inner = fetch_payload(client.client, url)  # the library retries an empty page twice itself
    # When Google throttles, the page still loads but its data block is entirely
    # empty: that is no answer, not "no flights". A real "no flights" page still
    # carries its other parts (search details, filters).
    if not inner or not any(part is not None for part in inner):
        global _last_response
        _last_response = "search page with no data (Google throttling, consent or bot-check page)"
        return None
    rows = [item for i in (2, 3) if len(inner) > i and isinstance(inner[i], list) for item in inner[i][0]]
    flights = []
    for row in rows:
        try:
            flights.append(parse_flight_row(row))
        except (AttributeError, KeyError, ValueError, TypeError):
            continue
    if flights and key is not None:
        insight = parse_price_insight(inner)
        if insight:
            _google_insights[key] = insight
    return flights  # [] = Google answered: no flights for these dates (e.g. not on sale yet)


def _search_once(key: tuple, settings: dict, needed: set[tuple] = frozenset()) -> list[Option]:
    _tune_library()
    from fli.core.builders import build_flight_segments
    from fli.models import Airport, FlightSearchFilters, MaxStops, PassengerInfo, SortBy
    from fli.search import SearchFlights

    origin, destination, depart, ret = key
    if ".." in depart:
        if ret and ".." in ret:
            return _search_windows(key, settings)
        return _search_dates(key, settings)
    try:
        segments, trip_type = build_flight_segments(Airport[origin], Airport[destination], depart, ret)
    except KeyError as e:
        raise ConfigError(f"airport {e.args[0]} is not known to the flights library") from e
    filters = FlightSearchFilters(
        trip_type=trip_type,
        passenger_info=PassengerInfo(adults=int(settings["adults"])),
        flight_segments=segments,
        stops=MaxStops.NON_STOP if settings["direct_only"] else MaxStops.ANY,
        sort_by=SortBy.CHEAPEST,
    )
    client = SearchFlights()
    locale = dict(currency=settings["currency"], country="IN", language="en")
    if ret and hasattr(client, "_fetch_flights"):
        results = _round_trip(client, filters, locale,
                              {part for f in needed if f[0] != ANY for part in f[0].split("|")}, key)
    elif hasattr(client, "_fetch_flights"):
        results = _shopping(client, filters, locale, key) or []
    else:
        results = client.search(filters, top_n=ROUND_TRIP_OUTBOUND_OPTIONS, **locale) or []
    options = []
    for result in results:
        parts = result if isinstance(result, tuple) else (result,)
        # Round-trip rows carry the total trip price on the last part.
        price = next((p.price for p in reversed(parts) if p.price is not None), None)
        if price is None:
            continue
        if settings["direct_only"] and any(p.stops for p in parts):
            continue
        legs = [leg for p in parts for leg in p.legs]
        options.append(Option(
            price=float(price),
            flights=tuple(_flight_code(leg) for leg in legs),
            times=tuple(leg.departure_datetime.strftime("%a %-d %b %H:%M") for leg in legs),
            legs=tuple({
                "flight": _flight_code(leg),
                "airline": AIRLINE_NAMES.get(_flight_code(leg).split()[0], ""),
                "from": getattr(leg.departure_airport, "name", str(leg.departure_airport)).removeprefix("_"),
                "to": getattr(leg.arrival_airport, "name", str(leg.arrival_airport)).removeprefix("_"),
                "dep": leg.departure_datetime.strftime("%Y-%m-%dT%H:%M"),
                "arr": leg.arrival_datetime.strftime("%Y-%m-%dT%H:%M"),
                "minutes": int(leg.duration),
            } for leg in legs),
        ))
    return options


def _search_dates(key: tuple, settings: dict) -> list[Option]:
    """Cheapest direct price for every departure day in a window.

    One "option" per day (or per day pair for round trips); its `flights` are
    the dates, because Google's date grid does not say which flight it is.
    """
    from fli.core.builders import build_date_search_segments
    from fli.models import Airport, DateSearchFilters, MaxStops, PassengerInfo
    from fli.search import SearchDates

    origin, destination, window, days = key
    start, end = window.split("..")
    trip_days = int(days[:-1]) if days else None
    try:
        segments, trip_type = build_date_search_segments(
            Airport[origin], Airport[destination], start, trip_duration=trip_days, is_round_trip=bool(trip_days))
    except KeyError as e:
        raise ConfigError(f"airport {e.args[0]} is not known to the flights library") from e
    filters = DateSearchFilters(
        trip_type=trip_type, passenger_info=PassengerInfo(adults=int(settings["adults"])),
        flight_segments=segments, stops=MaxStops.NON_STOP if settings["direct_only"] else MaxStops.ANY,
        from_date=start, to_date=end, duration=trip_days)
    rows = SearchDates().search(filters, currency=settings["currency"], country="IN", language="en") or []
    options = []
    for r in rows:
        if r.price is None:
            continue
        dates = tuple(d.strftime("%Y-%m-%d") for d in r.date)
        options.append(Option(price=float(r.price), flights=dates,
                              times=tuple(d.strftime("%a %-d %b") for d in r.date)))
    return options


def _with_retries(fn, what: str):
    """Call fn() until it returns results, waiting a little between tries."""
    for attempt in range(SEARCH_ATTEMPTS):
        if attempt and out_of_time():
            log(f"    {what}: run time budget used up, not retrying")
            return None
        try:
            result = fn()
        except Exception as e:
            log(f"    {what}, try {attempt + 1}: {_problem(e)} ({type(e).__name__}: {str(e)[:120]})")
            result = None
        else:
            if not result:
                log(f"    {what}, try {attempt + 1}: {_problem(None)}")
        if result:
            return result
        if out_of_time():
            log(f"    {what}: run time budget used up, not retrying")
            return None
        if attempt < SEARCH_ATTEMPTS - 1:
            time.sleep(RETRY_WAIT_SECONDS[min(attempt, len(RETRY_WAIT_SECONDS) - 1)])
    log(f"    {what}: no answer after {SEARCH_ATTEMPTS} tries")
    return None


def _round_trip(client, filters, locale, watched_outbound: set[str], key: tuple | None = None) -> list[tuple]:
    """Price round trips one outbound flight at a time.

    The library prices returns for all outbound flights in parallel and
    silently drops any whose request hits Google's random error, so exact
    flight pairs could go "missing". Here each outbound flight's return
    prices are fetched on their own, with retries, and only for the watched
    outbound flights and the cheapest few (the outbound list's price is the
    cheapest round trip with that flight, so the cheapest pair is always found).
    """
    from copy import deepcopy

    outbound = _with_retries(lambda: _shopping(client, filters, locale, key), "outbound list") or []
    def code(ob):
        return " + ".join(_flight_code(leg) for leg in ob.legs)
    by_price = sorted(outbound, key=lambda ob: ob.price if ob.price is not None else float("inf"))
    chosen = by_price[:ROUND_TRIP_CHEAPEST_OUTBOUND] + [ob for ob in by_price[ROUND_TRIP_CHEAPEST_OUTBOUND:]
                                                       if code(ob) in watched_outbound]
    # A watch with an outbound time window needs the cheapest outbound flights
    # *inside* that window priced too, even if cheaper ones exist outside it.
    def fits(ob, win):
        leg = ob.legs[0]
        return (_in_window(leg.departure_datetime.strftime("%H:%M"), win[0])
                and _in_window(ob.legs[-1].arrival_datetime.strftime("%H:%M"), win[1]))
    for win in _outbound_windows.get(key, []):
        chosen += [ob for ob in by_price if ob not in chosen and fits(ob, win)][:ROUND_TRIP_CHEAPEST_OUTBOUND]
    combos = []
    for i, ob in enumerate(chosen):
        if i:
            time.sleep(1)
        sub = deepcopy(filters)
        sub.flight_segments[0].selected_flight = ob
        label = "returns for " + code(ob)
        returns = _with_retries(lambda: client._fetch_flights(sub, capture_session=False, **locale), label)
        combos.extend((ob, r) for r in returns or [])
    return combos


def fetch_options(key: tuple, settings: dict, needed: set[tuple], search=_search_once,
                  sleep=time.sleep) -> list[Option] | None:
    """All options for one search, retrying Google's random errors.

    Stops as soon as there are results and every exact flight combination in
    `needed` has been seen. Returns None if no attempt gave any result.
    """
    merged: dict[tuple, Option] = {}
    attempts = ROUND_TRIP_ATTEMPTS if key[3] else SEARCH_ATTEMPTS
    for attempt in range(attempts):
        if attempt and out_of_time():
            break
        try:
            options = search(key, settings, needed)
        except ConfigError:
            raise
        except Exception as e:  # network trouble or a changed response format
            log(f"    attempt {attempt + 1}: {_problem(e)} ({type(e).__name__}: {str(e)[:120]})")
            options = []
        if not options:
            log(f"    attempt {attempt + 1}: no results")
            if key[3] and not merged:
                break  # each request inside was already retried: Google is refusing, stop here
        for o in options:
            if o.flights not in merged or o.price < merged[o.flights].price:
                merged[o.flights] = o
        if merged and all_found(needed, merged.keys()):
            break
        if out_of_time():
            break
        if attempt < attempts - 1:
            sleep(RETRY_WAIT_SECONDS[min(attempt, len(RETRY_WAIT_SECONDS) - 1)])
    return sorted(merged.values(), key=lambda o: (o.price, o.times)) or None


def matches(pattern: tuple[str, ...], flights: tuple[str, ...]) -> bool:
    """Do these flights fit a watch's flight list ('any' matches any flight)?"""
    return len(pattern) == len(flights) and all(p == ANY or f in p.split("|") for p, f in zip(pattern, flights))


def all_found(patterns, found) -> bool:
    found = list(found)
    return all(any(matches(p, f) for f in found) for p in patterns)


def _in_window(hhmm: str, window: tuple[str, str] | None) -> bool:
    """Is a local time ("07:20") inside a window like ("05:00", "11:00")? Windows may cross midnight."""
    if not window:
        return True
    start, end = window
    return start <= hhmm <= end if start <= end else (hhmm >= start or hhmm <= end)


def times_ok(watch: Watch, option: Option) -> bool:
    """Do the option's flight times fit the watch's time windows? (Options without
    flight times, such as a cheapest-dates result, are not filtered.)"""
    if not option.legs or not any((watch.out_depart, watch.out_arrive, watch.back_depart, watch.back_arrive)):
        return True
    out, back = option.legs[0], option.legs[-1]
    ok = _in_window(out["dep"][11:16], watch.out_depart) and _in_window(out["arr"][11:16], watch.out_arrive)
    if watch.ret and len(option.legs) > 1:
        ok = ok and _in_window(back["dep"][11:16], watch.back_depart) and _in_window(back["arr"][11:16], watch.back_arrive)
    return ok


def time_rule(watch: Watch) -> str:
    """The watch's time windows in words, e.g. "lands 07:00-16:00"."""
    def span(w):
        return f"by {w[1]}" if w[0] == "00:00" else f"after {w[0]}" if w[1] in ("23:59", "24:00") else f"{w[0]}–{w[1]}"

    def part(prefix, dep, arr):
        bits = ([f"leaves {span(dep)}"] if dep else []) + ([f"lands {span(arr)}"] if arr else [])
        return (prefix + ", ".join(bits)) if bits else ""
    if watch.ret:
        parts = [part("out: ", watch.out_depart, watch.out_arrive), part("back: ", watch.back_depart, watch.back_arrive)]
    else:
        parts = [part("", watch.out_depart, watch.out_arrive)]
    return " · ".join(p for p in parts if p)


def matching_options(watch: Watch, options: list[Option]) -> list[Option]:
    fitting = options if not watch.flights else [o for o in options if matches(watch.flights, o.flights)]
    return [o for o in fitting if times_ok(watch, o)]


def pick(watch: Watch, options: list[Option]) -> Option | None:
    candidates = matching_options(watch, options)
    if watch.flights:
        return min(candidates, key=lambda o: (o.price, o.times)) if candidates else None
    return min(candidates, key=lambda o: (o.price, o.flights if watch.flexible else o.times)) if candidates else None


# --------------------------------------------------------------------------
# Alert rules (pure, unit-tested)
# --------------------------------------------------------------------------

def evaluate(prev: dict | None, price: float | None, flights: tuple[str, ...] | None,
             target: float | None, s: dict, now: str) -> tuple[dict, list[tuple[str, dict]]]:
    """Update one watch's state with a new price and return the alert events.

    `ref` is the price at the last alert (or the first check). Drops and rises
    are measured against it, so a slow slide still alerts once it adds up, and
    each alert resets the reference.
    """
    st = dict(prev or {})
    events: list[tuple[str, dict]] = []
    if price is None:
        st["misses"] = st.get("misses", 0) + 1
        if st["misses"] == s["missing_checks_alert"]:
            events.append(("missing", {}))
        return st, events

    was_missing = st.get("misses", 0) >= s["missing_checks_alert"]
    st["misses"] = 0
    if "last" not in st:
        st.update(first=price, first_at=now, low=price, low_at=now, high=price, ref=price)
        events.append(("baseline", {}))
        if target and price <= target:
            events.append(("target", {}))
    else:
        ref = st.get("ref", st["last"])
        new_low = price < st["low"]
        drop_needed = max(s["drop_alert_rupees"], ref * s["drop_alert_percent"] / 100)
        rise_needed = max(s["rise_alert_rupees"], ref * s["rise_alert_percent"] / 100)
        if price <= ref - drop_needed:
            events.append(("drop", {"ref": ref, "new_low": new_low}))
            st["ref"] = price
        elif s["rise_alerts"] and price >= ref + rise_needed:
            events.append(("rise", {"ref": ref}))
            st["ref"] = price
        if target and price <= target < st["last"]:
            events.append(("target", {}))
        if was_missing:
            events.append(("back", {}))
        if new_low:
            st["low"], st["low_at"] = price, now
        st["high"] = max(st.get("high", price), price)
    st["last"] = price
    st["last_flights"] = list(flights or ())
    st["last_seen_at"] = now
    return st, events


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------

def inr(amount: float) -> str:
    """Indian digit grouping: 123456 -> ₹1,23,456."""
    n = int(round(amount))
    sign, n = ("-" if n < 0 else ""), abs(n)
    s = str(n)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1]
        s = f"{head},{tail}"
    return f"{sign}₹{s}"


def google_link(w: Watch, option: Option | None = None) -> str:
    depart, ret = w.depart, w.ret
    if w.flexible and option and option.legs:  # the cheapest dates found, with their flights
        depart = option.legs[0]["dep"][:10]
        ret = option.legs[-1]["dep"][:10] if len(option.legs) > 1 and w.ret else None
    elif w.flexible and option and option.flights and is_date(option.flights[0]):  # the cheapest dates found
        depart = option.flights[0]
        ret = option.flights[1] if len(option.flights) > 1 else None
    q = f"Flights from {w.origin} to {w.destination} on {depart}"
    if ret:
        q += f" through {ret}"
    q += " nonstop"
    return ("https://www.google.com/travel/flights?"
            + urllib.parse.urlencode({"q": q, "curr": "INR", "hl": "en", "gl": "IN"}))


def is_date(text: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(text)))


def describe_flights(flights, times) -> str:
    if flights and all(is_date(f) for f in flights):  # flexible-date result
        return "cheapest dates: " + " to ".join(times or flights)
    parts = []
    for code, t in zip(flights or (), times or ()):
        airline = AIRLINE_NAMES.get(code.split()[0], "")
        parts.append(f"{code}{' (' + airline + ')' if airline else ''} {t}")
    return " / ".join(parts) or "-"


CITY_NAMES = {"SIN": "Singapore", "HKT": "Phuket", "BKK": "Bangkok", "BLR": "Bengaluru", "DEL": "Delhi",
              "BOM": "Mumbai", "MAA": "Chennai", "HYD": "Hyderabad", "CCU": "Kolkata", "LKO": "Lucknow",
              "KNU": "Kanpur", "IXD": "Prayagraj", "IXR": "Ranchi", "VNS": "Varanasi", "GOI": "Goa", "GOX": "Goa",
              "DXB": "Dubai", "KUL": "Kuala Lumpur", "DPS": "Bali"}

# Tap buttons for a message, by its text (Telegram inline keyboard: rows of (label, url)).
_buttons: dict[str, list[list[tuple[str, str]]]] = {}


def esc(text) -> str:
    return _html.escape(str(text), quote=False)


def city_name(code: str) -> str:
    return CITY_NAMES.get(code, code)


def display_name(w) -> str:
    """What a trip is called in messages: its trip name (as on the dashboard), else the destination city."""
    trip = getattr(w, "trip", "") or getattr(w, "name", "")
    if isinstance(w, Combo):
        return w.name
    return trip if trip and not re.match(r"^[A-Z]{3}\b", trip) else city_name(w.destination)


def _day(d: str) -> str:
    return datetime.fromisoformat(d).strftime("%a %-d %b")


def dates_text(w: Watch) -> str:
    if w.depart_until:
        out = f"{_day(w.depart)} – {_day(w.depart_until)}"
        if w.ret:
            back = _day(w.ret) + (f" – {_day(w.return_until)}" if w.return_until and w.return_until != w.ret else "")
            return f"{out} → back {back}"
        return out
    return f"{_day(w.depart)} → {_day(w.ret)}" if w.ret else _day(w.depart)


def legs_text(option: Option | None) -> str:
    if not option:
        return ""
    if option.legs:
        return " · ".join(f"{leg['flight']} {leg['dep'][11:16]}" for leg in option.legs)
    if option.flights and all(is_date(f) for f in option.flights):
        return "cheapest dates " + " → ".join(_day(f) for f in option.flights)
    return " · ".join(option.flights)


def trip_url(trip_id: str) -> str | None:
    url = app_url()
    return f"{url}/#/trip/{urllib.parse.quote(trip_id)}" if url else None


def _card_buttons(trip_id: str, book: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    row = ([("Open trip", trip_url(trip_id))] if trip_url(trip_id) else []) + book
    return [row] if row else []


def event_message(kind: str, info: dict, w: Watch, st: dict, option: Option | None) -> str:
    """A clean alert card (Telegram HTML). Its tap buttons are kept in _buttons."""
    price = st.get("last")
    head = f"<b>{esc(display_name(w))}</b>" + (f" · {esc(w.who)}" if w.who else "")
    if kind in ("drop", "rise"):
        diff = price - info["ref"]
        arrow = "↓" if diff < 0 else "↑"
        line = f"<b>{inr(price)}</b>  {arrow} {inr(abs(diff))} ({abs(diff) / info['ref']:.0%})"
        if kind == "drop" and info.get("new_low"):
            line += " · lowest yet"
        icon = "🔻" if kind == "drop" else "🔺"
    elif kind == "target":
        icon, line = "🎯", f"<b>{inr(price)}</b> · at or below your {inr(w.target)} target"
    elif kind == "back":
        icon, line = "✅", f"<b>{inr(price)}</b> · available again"
    elif kind == "missing":
        icon, line = "⚠️", f"Not found in the last {st.get('misses')} checks (sold out or no longer direct)"
    else:
        return ""
    lines = [f"{icon} {head}", line, esc(dates_text(w))]
    if legs_text(option):
        lines.append(esc(legs_text(option)))
    text = "\n".join(lines)
    _buttons[text] = _card_buttons(w.id, [("Book", google_link(w, option))])
    return text


CHANGE_ALERT_RUPEES = 100  # priority watches: tell me about every move this big
BOOK_WINDOW_DAYS = 14
BOOK_MIN_SAVING = 300  # after a BOOK NOW, tell again when the price goes at least this much lower
BOOK_REARM_RUPEES = 500  # ... or when it rose this much and then came back down to a low
BOOK_SHARP_RUPEES = 1500  # a sharp drop since the previous check: this many rupees ...
BOOK_SHARP_PERCENT = 7  # ... or this percent, whichever is smaller
PROBLEM_HOURS = 6  # no new prices for this long: one "tracker problem" alert that day


def _recent_prices(history: list[dict], wid: str, now: datetime, google: dict | None = None) -> list[float]:
    """Prices seen in the last BOOK_WINDOW_DAYS: our own checks, plus Google's daily history when given."""
    since = (now - timedelta(days=BOOK_WINDOW_DAYS)).isoformat()
    out = [float(r["price"]) for r in history if r["watch_id"] == wid and r.get("price") and r["checked_at"] >= since]
    first_day = (now - timedelta(days=BOOK_WINDOW_DAYS)).date().isoformat()
    out += [float(p) for d, p in ((google or {}).get("history") or []) if d >= first_day and p]
    return out


def book_signal(price: float, prev: float | None, recent: list[float], usual_low: float | None,
                target: float | None, st: dict, now: datetime) -> dict | None:
    """Is this a price to book right away? Sensitive on purpose (an extra ping is
    better than a missed low). Yes when any of:
      - it is at or below the lowest price of the last 14 days, and lower than the previous check;
      - it fell sharply since the previous check (Rs 1,500 or 7%, whichever is smaller);
      - it is below Google's usual range for these dates;
      - it is at or below your target.
    Told once per low: again only if it goes lower, or after rising Rs 500+ and coming back."""
    reasons = {}
    low = min(recent) if len(recent) >= 3 else None
    if low is not None and price <= low and (prev is None or price < prev):
        reasons["low14"] = low
    if prev and prev - price >= min(BOOK_SHARP_RUPEES, prev * BOOK_SHARP_PERCENT / 100):
        reasons["sharp"] = prev
    if usual_low and price < usual_low:
        reasons["below_usual"] = usual_low
    if target and price <= target:
        reasons["target"] = target
    told, at = st.get("book_price"), st.get("book_at")
    st["since_book_high"] = max(st.get("since_book_high") or 0, price)
    if not reasons:
        return None
    if told and at and (now - datetime.fromisoformat(at)).days < BOOK_WINDOW_DAYS \
            and price > told - BOOK_MIN_SAVING and st["since_book_high"] < told + BOOK_REARM_RUPEES:
        return None  # already told about this low
    st["since_book_high"] = price
    return reasons


def book_message(name: str, who: str, price: float, reasons: dict, lines: list[str], trip_id: str,
                 book: list[tuple[str, str]], usual: tuple | None = None) -> str:
    """The loud one: its own Telegram message, sent the moment a trip hits a real low."""
    why = []
    if "target" in reasons:
        why.append(f"at or below your {inr(reasons['target'])} target")
    if "low14" in reasons:
        low = reasons["low14"]
        why.append(f"lowest in {BOOK_WINDOW_DAYS} days" + (f" (was {inr(low)})" if low > price else " (back at the low)"))
    if "sharp" in reasons:
        why.append(f"down {inr(reasons['sharp'] - price)} since the last check")
    if "below_usual" in reasons:
        why.append(f"below Google's usual {inr(usual[0])}–{inr(usual[1])}" if usual else "below Google's usual range")
    text = "\n".join([f"🟢 <b>BOOK NOW · {esc(name)}</b>" + (f" · {esc(who)}" if who else ""),
                      f"<b>{inr(price)}</b>  " + esc(" · ".join(why))] + [esc(x) for x in lines if x])
    _buttons[text] = _card_buttons(trip_id, book)
    return text


def price_24h_ago(history: list[dict], wid: str, now: datetime) -> float | None:
    cutoff = (now - timedelta(hours=24)).isoformat()
    best = None
    for row in history:
        if row["watch_id"] == wid and row["price"] and row["checked_at"] <= cutoff:
            best = float(row["price"])
    return best


def summary_message(watches, state, history, now, title) -> str:
    lines = [title, ""]
    for w in watches:
        st = state.get(w.id, {})
        lines.append(w.name)
        if "last" not in st:
            lines.append("  no price yet")
            continue
        change = ""
        old = price_24h_ago(history, w.id, now)
        if old:
            d = st["last"] - old
            change = " (no change in 24 h)" if abs(d) < 1 else f" ({'+' if d > 0 else '-'}{inr(abs(d))} in 24 h)"
        status = "  NOT FOUND on the last check" if st.get("misses") else ""
        lines.append(f"  {inr(st['last'])}{change} · low {inr(st['low'])} · high {inr(st['high'])}{status}")
        if (not w.flights or any(f == ANY or "|" in f for f in w.flights)) and st.get("last_flights"):
            if all(is_date(f) for f in st["last_flights"]):
                lines.append(f"  cheapest dates: {' to '.join(st['last_flights'])}")
            else:
                lines.append(f"  cheapest: {' / '.join(st['last_flights'])}")
    url = app_url()
    if url:
        lines += ["", f"Dashboard: {url}"]
    return "\n".join(lines).rstrip()


def daily_summary_message(active: list[Watch], combos: list, wstate: dict, history: list[dict],
                          latest: dict, now: datetime) -> str:
    """The once-a-day message: every trip, its price, the change since yesterday,
    and the book-or-wait word, soonest trip first. Telegram HTML."""
    today = now.date()
    items = []  # (depart, name, who, price, change, word, detail)
    for c in combos:
        st = wstate.get(c.id) or {}
        best = combo_best(c, wstate)
        old = price_24h_ago(history, c.id, now)
        detail = ""
        if best:
            _, out_w, back_w = best
            o, b = city_name(out_w.destination), city_name(back_w.origin)
            detail = f"{o} both ways" if o == b else f"to {o}, back from {b}"
            detail += f" · {_day(out_w.depart)} → {_day(back_w.depart)}"
        items.append((min(w.depart for w in c.outs), c.name, c.who, best[0] if best else None,
                      (best[0] - old) if best and old else None, "", detail))
    for w in active:
        if w.combo:
            continue  # shown inside its combined trip
        st = wstate.get(w.id) or {}
        price = st.get("last") if not st.get("misses") else None
        old = price_24h_ago(history, w.id, now)
        advice = book_or_wait((latest.get("google") or {}).get(w.search_id),
                              (latest.get("insights") or {}).get(w.search_id), w.depart, today)
        word = {"book": "Book now", "fair": "Fair", "wait": "Wait"}.get((advice or {}).get("verdict"), "")
        flights = st.get("last_flights") or []
        detail = dates_text(w)
        if flights and not all(is_date(f) for f in flights):
            detail = " / ".join(flights) + " · " + detail
        items.append((w.depart, display_name(w), w.who, price, (price - old) if price and old else None, word, detail))
    items.sort(key=lambda x: x[0])

    lines = [f"✈️ <b>Your flights</b> · {now.strftime('%a %-d %b')}", ""]
    moves = []
    for _, name, who, price, change, word, detail in items:
        lines.append(f"<b>{esc(name)}</b>" + (f" · {esc(who)}" if who else ""))
        if price is None:
            lines.append("No prices yet")
        else:
            if change is None or abs(change) < 1:
                move = "same as yesterday"
            else:
                move = f"{'↓' if change < 0 else '↑'} {inr(abs(change))} since yesterday"
                moves.append((abs(change), name, change))
            lines.append(f"<b>{inr(price)}</b> · {move}" + (f" · {word}" if word else ""))
        if detail:
            lines.append(esc(detail))
        lines.append("")
    if moves:
        _, name, change = max(moves)
        lines.append(f"Biggest move: <b>{esc(name)}</b> {'↓' if change < 0 else '↑'} {inr(abs(change))}")
    else:
        lines.append("No price changes since yesterday.")
    text = "\n".join(lines).rstrip()
    url = app_url()
    _buttons[text] = [[("Open dashboard", url)]] if url else []
    return text


def app_url() -> str | None:
    """The web dashboard's address, when running on Vercel."""
    if os.environ.get("APP_URL"):
        return os.environ["APP_URL"].rstrip("/")
    if os.environ.get("VERCEL_PROJECT_PRODUCTION_URL"):
        return "https://" + os.environ["VERCEL_PROJECT_PRODUCTION_URL"]
    return None


# --------------------------------------------------------------------------
# Alert channels
# --------------------------------------------------------------------------

def _telegram(token: str, chat_id: str, text: str, buttons: list | None = None) -> None:
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > 3900:
            chunks.append(current)
            current = ""
        current += line
    chunks.append(current)
    for i, chunk in enumerate(chunks):
        fields = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if buttons and i == len(chunks) - 1:
            fields["reply_markup"] = json.dumps({"inline_keyboard": [
                [{"text": label, "url": url} for label, url in row if url] for row in buttons]})
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Telegram answered HTTP {resp.status}")


def _telegram_document(token: str, chat_id: str, path: Path, caption: str) -> None:
    boundary = "----flighttracker" + os.urandom(8).hex()
    parts = []
    for name, value in (("chat_id", chat_id), ("caption", caption[:1000])):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"\r\n'
                  "Content-Type: text/html\r\n\r\n").encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument", data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Telegram answered HTTP {resp.status}")


def _email(text: str, attachment: Path | None = None) -> None:
    to = os.environ["EMAIL_TO"]
    sender = os.environ.get("EMAIL_FROM") or os.environ.get("EMAIL_USERNAME") or to
    username = os.environ.get("EMAIL_USERNAME") or sender
    msg = EmailMessage()
    msg["Subject"] = text.splitlines()[0][:120]
    msg["From"], msg["To"] = sender, to
    msg.set_content(text)
    if attachment:
        msg.add_attachment(attachment.read_bytes(), maintype="text", subtype="html", filename=attachment.name)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
        smtp.login(username, os.environ["EMAIL_PASSWORD"])
        smtp.send_message(msg)


def plain(text: str) -> str:
    """Telegram HTML to plain text (for email and the log)."""
    return _html.unescape(re.sub(r"<[^>]+>", "", text))


def send(text: str, dry_run: bool, attachment: Path | None = None, buttons: list | None = None) -> bool:
    """Print the message and send it (plus an optional file) to every configured channel.
    `text` is Telegram HTML; `buttons` are rows of (label, url) tap buttons."""
    print("\n----- message -----\n" + plain(text) + "\n" +
          "".join(f"[{label}] " for row in buttons or [] for label, _ in row) + "\n-------------------")
    if attachment:
        print(f"(attached: {attachment.name})")
    if dry_run:
        return True
    ok, used = True, False
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        used = True
        try:
            _telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"], text, buttons)
            if attachment:
                _telegram_document(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"],
                                   attachment, "Price dashboard: open this file to see charts of every watch.")
            log("  sent to Telegram")
        except Exception as e:
            ok = False
            log(f"  Telegram failed: {type(e).__name__}: {e}")
    if os.environ.get("EMAIL_TO") and os.environ.get("EMAIL_PASSWORD"):
        used = True
        try:
            _email(plain(text) + "".join(f"\n{label}: {url}" for row in buttons or [] for label, url in row),
                   attachment)
            log("  sent by email")
        except Exception as e:
            ok = False
            log(f"  email failed: {type(e).__name__}: {e}")
    if not used:
        log("  no alert channel configured (set TELEGRAM_* or EMAIL_* secrets); printed only")
    return ok


# --------------------------------------------------------------------------
# Storage helpers kept for scripts that use files directly
# --------------------------------------------------------------------------

def save_state(path: Path, state: dict) -> None:
    from store import _write_json_atomic
    _write_json_atomic(Path(path), state)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    print(msg, flush=True)


def _due(key: tuple, searches: dict, now_dt: datetime, every_minutes: float, force: bool) -> bool:
    """A search is due when never checked, last check failed, or it is older
    than the check interval (minus 5 minutes of slack for scheduler jitter)."""
    info = searches.get(search_id(key))
    if force or not info or not info.get("ok"):
        return True
    age = (now_dt - datetime.fromisoformat(info["checked_at"])).total_seconds()
    return age >= max(60.0, every_minutes * 60 - 300)


def _note_run(state: dict, now_dt: datetime, outcome: str) -> None:
    """Keep the last 24 hours of runs (time, checker, outcome) so /health can show
    whether checks are really happening and how often Google answers."""
    runs = [r for r in state.get("runs", []) if (now_dt - datetime.fromisoformat(r[0])).total_seconds() < 86400]
    runs.append([now_dt.isoformat(), CHECKER, outcome])
    state["runs"] = runs


def check(config: Path, store, *, summary: bool = False, force: bool = False, dry_run: bool = False,
          budget: float = RUN_BUDGET_SECONDS, dashboard_out: Path | None = None) -> dict:
    """Check the watches that are due, update the store, send alerts.

    Returns a small report: searches checked, alerts sent, exit code.
    """
    global _deadline, _last_problem
    _deadline = time.monotonic() + budget
    settings, watches = load_config(Path(config))
    state = store.load_state()
    now_dt = datetime.now(IST).replace(microsecond=0)
    now = now_dt.isoformat()
    report = {"checked": 0, "answered": 0, "alerts": 0, "exit_code": 0, "skipped_busy": False, "paused": False}
    active = [w for w in watches if w.last_date >= now_dt.date().isoformat()]
    gstat = state.setdefault("google", {})
    mine = gstat.setdefault("checkers", {}).setdefault(CHECKER, {})
    pause_until = mine.get("pause_until")
    if pause_until and not force and now_dt < datetime.fromisoformat(pause_until):
        log(f"Google refused {CHECKER} recently ({mine.get('last_problem', 'no answer')}); "
            f"pausing until {pause_until[11:16]} IST. Nothing searched this run.")
        report["paused"] = True
        if not dry_run:
            _note_run(state, now_dt, "paused")
            _maybe_daily_summary(settings, active, state, store, now_dt, dry_run, report)
            _maybe_problem_alert(settings, state, now_dt, dry_run, report)
            store.save_state(state)
        return report

    active = [w for w in watches if w.last_date >= now_dt.date().isoformat()]
    for w in watches:
        if w not in active:
            log(f"Skipping (departure has passed): {w.name}")

    needed: dict[tuple, set[tuple]] = {}
    for w in active:
        needed.setdefault(w.search_key, set())
        if w.flights:
            needed[w.search_key].add(w.flights)
    searches = state.setdefault("searches", {})
    for sid in [k for k in searches if k not in {search_id(k2) for k2 in needed}]:
        del searches[sid]  # search no longer used by any watch
    _outbound_windows.clear()
    for w in active:
        if w.ret and (w.out_depart or w.out_arrive):
            _outbound_windows.setdefault(w.search_key, []).append((w.out_depart, w.out_arrive))
    every: dict[tuple, float] = {}  # minutes between checks, per search
    for w in active:
        minutes = w.check_every_hours * 60 if w.check_every_hours else settings["check_every_minutes"]
        every[w.search_key] = min(every.get(w.search_key, minutes), minutes)
    due = [k for k in needed if _due(k, searches, now_dt, every[k], force)]
    _window_prices.clear()
    _window_prices.update({k: v for k, v in (state.get("window_prices") or {}).items()
                           if k in {search_id(k2) for k2 in needed}})
    _unfinished.clear()
    _answered_empty.clear()
    urgent = {w.search_key for w in active if w.priority}
    due.sort(key=lambda k: (k not in urgent, (searches.get(search_id(k)) or {}).get("checked_at", "")))  # urgent, then oldest

    results: dict[tuple, list[Option] | None] = {}
    incomplete: set[tuple] = set()
    refused = False
    google: dict[str, dict] = {}  # Google's price insight per search, from this run
    for i, key in enumerate(due):
        if out_of_time():
            log("Run time budget used up; the remaining searches wait for the next run.")
            break
        origin, destination, depart, ret = key
        log(f"Searching direct {origin}->{destination} {depart}" + (f" return {ret}" if ret else ""))
        if i:
            time.sleep(PAUSE_BETWEEN_SEARCHES)
        _google_insights.pop(key, None)
        _last_problem = None
        results[key] = fetch_options(key, settings, needed[key])
        if results[key] is None and key in _unfinished:  # a date-window search to finish next run
            del results[key]
            log("Run time budget used up; this search continues on the next run.")
            break
        if results[key] is None and key in _answered_empty:
            results[key] = []  # Google answered: nothing on sale for these dates yet
        if key in _google_insights:
            google[search_id(key)] = {"checked_at": now, **_google_insights.pop(key)}
            g = google[search_id(key)]
            log(f"  Google's usual price: {inr(g['low'])}-{inr(g['high'])}, {len(g['history'])} days of history")
        found = {o.flights for o in results[key] or []}
        if results[key] is not None and out_of_time() and not all_found(needed[key], found):
            # Cut short by the time budget: watched flights may simply not have
            # been reached, so do not count them as missing; retry next run.
            incomplete.add(key)
        searches[search_id(key)] = {"checked_at": now, "ok": results[key] is not None and key not in incomplete}
        n = len(results[key] or [])
        log(f"  {n} direct option(s)" if n else "  nothing on sale yet" if results[key] == [] else
            "  no answer from Google after retries")
        if results[key] is None:
            refused = True
            left = len(due) - i - 1
            if left:
                log(f"Google is not answering: stopping this run; {left} other search(es) wait.")
            break
    report["checked"] = len(results)
    report["answered"] = sum(1 for v in results.values() if v is not None)
    _note_run(state, now_dt, "answered" if report["answered"] else "refused" if results else "nothing due")
    state["window_prices"] = dict(_window_prices)
    if results:
        if report["answered"]:
            mine.update({"last_answer_at": now, "refused_runs": 0})
            mine.pop("pause_until", None)
            gstat.update({"last_answer_at": now, "refused_runs": 0, "answered_by": CHECKER})
        else:
            n_refused = mine.get("refused_runs", 0) + 1
            wait = BACKOFF_MINUTES[min(n_refused, len(BACKOFF_MINUTES)) - 1]
            mine.update({"refused_runs": n_refused, "last_problem": _last_problem or "no answer",
                         "last_problem_at": now, "pause_until": (now_dt + timedelta(minutes=wait)).isoformat()})
            gstat.update({"refused_runs": gstat.get("refused_runs", 0) + 1,
                          "last_problem": f"{CHECKER}: {mine['last_problem']}", "last_problem_at": now})
            log(f"No answer from Google for {CHECKER} ({mine['last_problem']}), {n_refused} run(s) in a row: "
                f"pausing {wait} minutes.")
        pauses = [c["pause_until"] for c in gstat["checkers"].values() if c.get("pause_until")]
        if pauses and len(pauses) == len(gstat["checkers"]):
            gstat["pause_until"] = min(pauses)  # the next time any checker will try
        else:
            gstat.pop("pause_until", None)

    messages, history_rows, event_rows = [], [], []
    # For the BOOK NOW signal: the last 14 days of prices, and Google's history from earlier runs.
    history = latest_before = None
    if any(v for v in results.values()):
        ids = [w.id for w in active] + [c.id for c in settings["combos"]]
        history = store.load_history(ids) if store.kind == "redis" else store.load_history()
        latest_before = store.load_latest()
    wstate = state.setdefault("watches", {})
    # "Google not answering" only when every route's latest attempt failed,
    # not when one stubborn route happens to be the only one due this run.
    all_failing = bool(searches) and not any(info.get("ok") for info in searches.values())
    if results and all_failing:
        state["failed_runs"] = state.get("failed_runs", 0) + 1
        log(f"No prices at all this check ({state['failed_runs']} in a row).")
        if state["failed_runs"] == BROKEN_RUNS_ALERT:
            messages.append(
                "broken:" f"🛑 Flight tracker: no prices from Google Flights for {BROKEN_RUNS_ALERT} checks in a row. "
                "Google may have changed something; the 'flights' library may need an update "
                "(edit requirements.txt). Your Google Flights alerts still work meanwhile.")
        if state["failed_runs"] >= BROKEN_RUNS_ALERT:
            report["exit_code"] = 2
    elif results:
        state["failed_runs"] = 0

    # Start-up: the first prices can take a few runs to arrive (each run checks
    # what fits in its time budget). New watches stay quiet for the first two
    # hours, and one overview is sent once every watch has a price.
    started = datetime.fromisoformat(state.setdefault("started_at", now))
    starting_up = (now_dt - started) < timedelta(hours=2)
    if results:
        log("")
    for w in active:
        if w.search_key not in results:
            continue  # not due this run
        options = results[w.search_key]
        if options is None:
            continue  # Google did not answer: not counted as "flight missing"
        option = pick(w, options)
        if option is None and w.search_key in incomplete:
            continue  # not reached before the time budget ran out
        prev_price = (wstate.get(w.id) or {}).get("last") if not (wstate.get(w.id) or {}).get("misses") else None
        st, events = evaluate(wstate.get(w.id), option.price if option else None,
                              option.flights if option else None, w.target, settings, now)
        wstate[w.id] = st
        history_rows.append({
            "checked_at": now, "watch_id": w.id,
            "price": f"{option.price:.0f}" if option else "",
            "flights": " / ".join(option.flights) if option else "",
            "status": "ok" if option else "not_found"})
        shown = f"{inr(option.price)}  {describe_flights(option.flights, option.times)}" if option else "NOT FOUND"
        log(f"{w.name}\n    {shown}")
        quiet = bool(w.combo) or (bool(w.quiet_until) and now_dt.date().isoformat() < w.quiet_until)
        if option and history is not None and not any(k == "baseline" for k, _ in events):
            g = google.get(w.search_id) or (latest_before.get("google") or {}).get(w.search_id)
            cheapest_kind = not w.flights or any(f == ANY or "|" in f for f in w.flights)
            recent = _recent_prices(history, w.id, now_dt, g if cheapest_kind else None)
            reasons = book_signal(option.price, prev_price, recent, (g or {}).get("low"), w.target, st, now_dt)
            if reasons:
                st.update(book_price=option.price, book_at=now)
                events = [(k, i) for k, i in events if k != "target"]  # the BOOK NOW message says it
                usual = (g["low"], g["high"]) if g and g.get("low") else None
                text = book_message(display_name(w), w.who, option.price, reasons,
                                    [dates_text(w), legs_text(option)], w.id, [("Book", google_link(w, option))], usual)
                event_rows.append({"checked_at": now, "watch_id": w.id, "kind": "book",
                                   "price": f"{option.price:.0f}", "reference": f"{reasons.get('low14', 0):.0f}"})
                if quiet:
                    log(f"    (no BOOK NOW alert: " + (f"goes to combo {w.combo!r})" if w.combo else f"quiet until {w.quiet_until})"))
                else:
                    messages.append("book:" + text)
        if w.priority and option and prev_price and abs(option.price - prev_price) >= CHANGE_ALERT_RUPEES \
                and not any(m.startswith("book:🟢") and display_name(w) in m for m in messages):
            diff = option.price - prev_price
            text = "\n".join([f"🔔 <b>{esc(display_name(w))}</b>" + (f" · {esc(w.who)}" if w.who else ""),
                              f"<b>{inr(option.price)}</b>  {'↓' if diff < 0 else '↑'} {inr(abs(diff))} since the last check "
                              f"({inr(prev_price)})", esc(dates_text(w)), esc(legs_text(option))])
            _buttons[text] = _card_buttons(w.id, [("Book", google_link(w, option))])
            messages.append("book:" + text)
        for kind, info in events:
            event_rows.append({
                "checked_at": now, "watch_id": w.id, "kind": kind,
                "price": f"{st['last']:.0f}" if kind != "missing" else "",
                "reference": f"{info['ref']:.0f}" if "ref" in info else ""})
            if kind == "baseline":
                if not starting_up:
                    messages.append("started:" + f"👀 Now watching: {w.name}\n{inr(st['last'])} · "
                                    f"{describe_flights(option.flights, option.times)}\n{google_link(w, option)}")
                continue
            if quiet:
                log(f"    (no alert: '{kind}' " + (f"goes to combo {w.combo!r})" if w.combo else f"is quiet until {w.quiet_until})"))
                continue
            messages.append(kind + ":" + event_message(kind, info, w, st, option))

    checked_ids = {w.id for w in active if w.search_key in results}
    for c in settings["combos"]:
        if not checked_ids & {w.id for w in c.outs + c.backs}:
            continue  # none of its flights were checked this run
        best = combo_best(c, wstate)
        if best is None:
            continue
        total, out_w, back_w = best
        flights = tuple((wstate[out_w.id].get("last_flights") or []) + (wstate[back_w.id].get("last_flights") or []))
        prev_total = (wstate.get(c.id) or {}).get("last")
        st, events = evaluate(wstate.get(c.id), total, flights, c.target, settings, now)
        wstate[c.id] = {**st, "out": out_w.id, "back": back_w.id}
        history_rows.append({"checked_at": now, "watch_id": c.id, "price": f"{total:.0f}",
                             "flights": " / ".join(flights), "status": "ok"})
        log(f"{c.name} (combined)\n    {inr(total)}  out {out_w.destination} {inr(wstate[out_w.id]['last'])}"
            f" + back from {back_w.origin} {inr(wstate[back_w.id]['last'])}")
        quiet = bool(c.quiet_until) and now_dt.date().isoformat() < c.quiet_until
        if history is not None and not any(k == "baseline" for k, _ in events):
            # the total's recent prices: our own checks, plus Google's daily history of the legs
            gl = {**(latest_before.get("google") or {}), **google}
            def daily(legs):
                out = {}
                for lw in legs:
                    for d, p in ((gl.get(lw.search_id) or {}).get("history") or []):
                        out[d] = min(out.get(d, p), p)
                return out
            going, coming = daily(c.outs), daily(c.backs)
            totals = {"history": [[d, going[d] + coming[d]] for d in set(going) & set(coming)]}
            reasons = book_signal(total, prev_total, _recent_prices(history, c.id, now_dt, totals), None, c.target,
                                  wstate[c.id], now_dt)
            if reasons:
                wstate[c.id].update(book_price=total, book_at=now)
                events = [(k, i) for k, i in events if k != "target"]
                lines = [f"Going: {city_name(out_w.destination)} · {' / '.join(wstate[out_w.id].get('last_flights') or [])}"
                         f" · {_day(out_w.depart)} · {inr(wstate[out_w.id]['last'])}",
                         f"Back: {city_name(back_w.origin)} · {' / '.join(wstate[back_w.id].get('last_flights') or [])}"
                         f" · {_day(back_w.depart)} · {inr(wstate[back_w.id]['last'])}"]
                text = book_message(c.name, c.who, total, reasons, lines, c.id,
                                    [("Book going", google_link(out_w)), ("Book back", google_link(back_w))])
                event_rows.append({"checked_at": now, "watch_id": c.id, "kind": "book", "price": f"{total:.0f}",
                                   "reference": f"{reasons.get('low14', 0):.0f}"})
                if not quiet:
                    messages.append("book:" + text)
        for kind, info in events:
            event_rows.append({"checked_at": now, "watch_id": c.id, "kind": kind, "price": f"{total:.0f}",
                               "reference": f"{info['ref']:.0f}" if "ref" in info else ""})
            text = combo_message(kind, info, c, wstate[c.id], out_w, back_w, wstate)
            if text and not quiet:
                messages.append(kind + ":" + text)

    known = {w.id for w in watches} | {c.id for c in settings["combos"]}
    for wid in [k for k in wstate if k not in known]:
        del wstate[wid]  # watch removed from watches.toml

    first_run = not state.get("overview_sent") and bool(active) and \
        (all("last" in wstate.get(w.id, {}) for w in active) or not starting_up)
    if first_run:
        state["overview_sent"] = True
    summary = summary and settings["daily_summary"]
    if first_run or summary:
        stamp = now_dt.strftime("%-d %b %Y, %H:%M IST")
        title = "✈️ Flight tracker started. Current direct prices:" if first_run and not summary \
            else f"✈️ Daily flight price summary ({stamp})"
        history = store.load_history()
        messages.append(("summary:" if summary else "started:") + esc(summary_message(active, wstate, history, now_dt, title)))

    # Dashboard-only comparisons, after the prices and only while time remains.
    insights = None
    if settings["insights"] and not dry_run and not refused:  # never while Google is refusing
        insights = refresh_insights(active, settings, store, now_dt)

    allowed = set(settings["alerts"]) | ({"summary"} if summary else set())
    kept = []
    for m in messages:
        kind, _, text = m.partition(":")
        if kind in allowed:
            kept.append(text)
        else:
            log(f"(not sent: '{kind}' alerts are off) {text.splitlines()[0]}")
    messages = kept

    dashboard_path = None
    if dry_run:
        log("\n(dry run: nothing saved)")
    else:
        if report["answered"]:  # the time of the latest prices, not of the latest attempt
            state["updated_at"] = now
        store.save_state(state)
        store.add_history(history_rows)
        store.add_events(event_rows)
        if any(v is not None for v in results.values()) or insights is not None:
            save_latest(store, results, now, insights, google, {search_id(w.search_key) for w in active})
        if dashboard_out:
            dashboard_path = build_dashboard_safely(Path(config), store, dashboard_out)

    attach = dashboard_path if (first_run or summary) and settings["send_dashboard"] else None
    loud = [m for m in messages if m.startswith(("🟢", "🔔"))]  # BOOK NOW and urgent moves: each its own message
    rest = [m for m in messages if not m.startswith(("🟢", "🔔"))]
    for text in loud:
        if not send(text, dry_run, None, _buttons.get(text)):
            report["exit_code"] = report["exit_code"] or 1
    if rest:
        if len(rest) == 1:
            text, buttons = rest[0], _buttons.get(rest[0])
        else:  # several at once: one message, one button
            text = "\n\n".join(rest)
            buttons = [[("Open dashboard", app_url())]] if app_url() else None
        if not send(text, dry_run, attach, buttons):
            report["exit_code"] = report["exit_code"] or 1
    report["alerts"] = len(messages)
    if not messages:
        log("\nNo alerts this time.")
    _maybe_daily_summary(settings, active, state, store, now_dt, dry_run, report)
    _maybe_problem_alert(settings, state, now_dt, dry_run, report)
    if (report.get("summary_sent") or report.get("problem_sent")) and not dry_run:
        store.save_state(state)
    return report


def _maybe_problem_alert(settings: dict, state: dict, now_dt: datetime, dry_run: bool, report: dict) -> None:
    """One message a day at most when no new prices have arrived for PROBLEM_HOURS,
    so you know to look at Google Flights yourself for anything urgent."""
    if "problem" not in settings["alerts"]:
        return
    last = state.get("updated_at")
    today = now_dt.date().isoformat()
    if not last or state.get("problem_sent_on") == today:
        return
    hours = (now_dt - datetime.fromisoformat(last)).total_seconds() / 3600
    if hours < PROBLEM_HOURS:
        return
    problem = ((state.get("google") or {}).get("last_problem") or "").split(": ", 1)[-1]
    text = (f"⚠️ <b>No new prices for {int(hours)} hours</b>\n"
            f"Google isn't answering the tracker{' (' + esc(problem) + ')' if problem else ''}. "
            "It keeps trying; check Google Flights yourself for anything urgent.")
    url = app_url()
    if send(text, dry_run, None, [[("Open dashboard", url)]] if url else None):
        state["problem_sent_on"] = today
        report["problem_sent"] = True


def library_update_note() -> str:
    """A line for the daily summary when a newer flights library is out (checked on PyPI)."""
    try:
        from importlib.metadata import version
        mine = version("flights")
        with urllib.request.urlopen("https://pypi.org/pypi/flights/json", timeout=8) as resp:
            latest = json.load(resp)["info"]["version"]
    except Exception:
        return ""
    def parts(v):
        return tuple(int(x) for x in re.findall(r"\d+", v)[:3])
    if parts(latest) > parts(mine):
        return f"🔧 Update available for the flight-price library: {latest} (running {mine}). Ask Claude to update."
    return ""


def _maybe_daily_summary(settings: dict, active: list[Watch], state: dict, store, now_dt: datetime,
                         dry_run: bool, report: dict) -> None:
    """Send the day's summary once, at the first check at or after summary_time (IST).
    Uses the latest prices even when Google is refusing, and says how fresh they are."""
    at = settings.get("summary_time") or ""
    today = now_dt.date().isoformat()
    if not at or now_dt.strftime("%H:%M") < at or state.get("summary_sent_on") == today:
        return
    combos = settings.get("combos", [])
    ids = [w.id for w in active] + [c.id for c in combos]
    history = store.load_history(ids) if store.kind == "redis" else store.load_history()
    text = daily_summary_message(active, combos, state.get("watches", {}), history, store.load_latest(), now_dt)
    note = library_update_note()
    if note:
        text += "\n\n" + esc(note)
    fresh = state.get("updated_at")
    if fresh and (now_dt - datetime.fromisoformat(fresh)).total_seconds() > 3 * 3600:
        text += f"\n<i>Prices last checked {datetime.fromisoformat(fresh):%-d %b, %H:%M}: Google has not been answering.</i>"
    if send(text, dry_run, None, _buttons.get(text.split("\n\n🔧")[0].split("\n<i>")[0])):
        state["summary_sent_on"] = today
        report["summary_sent"] = True


# --------------------------------------------------------------------------
# Date comparisons (dashboard only)
# --------------------------------------------------------------------------

def _cheapest_on(origin: str, destination: str, depart: str, ret: str | None, settings: dict) -> float | None:
    """Cheapest direct price for one date pair: one search page. For a round
    trip each outbound row already carries the cheapest round trip with it."""
    _tune_library()
    from fli.core.builders import build_flight_segments
    from fli.models import Airport, FlightSearchFilters, MaxStops, PassengerInfo, SortBy
    from fli.search import SearchFlights
    segments, trip_type = build_flight_segments(Airport[origin], Airport[destination], depart, ret)
    filters = FlightSearchFilters(
        trip_type=trip_type, passenger_info=PassengerInfo(adults=int(settings["adults"])),
        flight_segments=segments, stops=MaxStops.NON_STOP if settings["direct_only"] else MaxStops.ANY,
        sort_by=SortBy.CHEAPEST)
    rows = _shopping(SearchFlights(), filters, dict(currency=settings["currency"], country="IN", language="en"))
    if rows is None:
        raise NotAnswered("Google sent a page without results")
    prices = [r.price for r in rows if r.price is not None and not (settings["direct_only"] and r.stops)]
    return float(min(prices)) if prices else None


class NotAnswered(Exception):
    """Google sent no results page (refused, bot check): not the same as 'no flights'."""


def _price_on(origin: str, destination: str, depart: str, ret: str | None, settings: dict) -> tuple[bool, float | None]:
    """(answered, cheapest price) for one date pair, tried twice. A page that
    loads without flights is an answer: (True, None)."""
    for attempt in range(2):
        try:
            return True, _cheapest_on(origin, destination, depart, ret, settings)
        except NotAnswered as e:
            log(f"    {depart}{' to ' + ret if ret else ''}, try {attempt + 1}: {_problem(None)} ({e})")
        except Exception as e:
            log(f"    {depart}{' to ' + ret if ret else ''}, try {attempt + 1}: {_problem(e)}")
        if attempt == 0 and not out_of_time():
            time.sleep(RETRY_WAIT_SECONDS[0])
    return False, None


# Date-window round trips (leave on one of several days, return on one of
# several): one page per date pair. Prices are remembered for a couple of hours
# so a check that needs more pages than one run allows continues on the next run.
WINDOW_PRICE_HOURS = 2
# Google's search page only carries flights for dates up to about 8 months ahead
# (seen: yes at 244 days, no at 319); further out your browser loads them later,
# which the tracker cannot do. Loading those empty ~2 MB pages only gets the
# tracker throttled, so such dates are not searched until they come within range.
BOOKING_HORIZON_DAYS = 240
_window_prices: dict[str, dict[str, list]] = {}  # search id -> "depart|return" -> [price or None, unix time]
_unfinished: set[tuple] = set()  # window searches cut short by the run's time budget
_answered_empty: set[tuple] = set()  # window searches where Google answered: nothing on sale


def _days(first: str, last: str) -> list[str]:
    d, end, out = date.fromisoformat(first), date.fromisoformat(last), []
    while d <= end:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _search_windows(key: tuple, settings: dict) -> list[Option]:
    """Cheapest direct round trip leaving on any day of one window and coming
    back on any day of another; then the real flights for the cheapest pair."""
    origin, destination, dwin, rwin = key
    pairs = [(d, r) for d in _days(*dwin.split("..")) for r in _days(*rwin.split("..")) if r > d]
    last_day = (datetime.now(IST).date() + timedelta(days=BOOKING_HORIZON_DAYS)).isoformat()
    on_sale = [(d, r) for d, r in pairs if r <= last_day]
    if not on_sale:
        _answered_empty.add(key)
        opens = min(date.fromisoformat(r) for _, r in pairs) - timedelta(days=BOOKING_HORIZON_DAYS)
        log(f"    too far ahead for Google's page: searched from about {opens:%-d %b %Y}")
        return []
    pairs = on_sale
    memo = _window_prices.setdefault(search_id(key), {})
    priced, answered, unanswered = {}, False, 0
    for d, r in pairs:
        hit = memo.get(f"{d}|{r}")
        if hit and time.time() - hit[1] < WINDOW_PRICE_HOURS * 3600:
            answered = True
            if hit[0]:
                priced[(d, r)] = hit[0]
            continue
        if out_of_time():
            _unfinished.add(key)
            log(f"    {len(memo)} of {len(pairs)} date pairs priced so far; the rest on the next run")
            return []
        ok, price = _price_on(origin, destination, d, r, settings)
        if not ok:
            # For dates more than ~8 months away Google's page often comes without
            # flights (your browser loads them later), which looks like no answer.
            # Do not treat that as Google refusing (that would pause every trip):
            # after two such pages, stop for this run and show "no prices yet".
            unanswered += 1
            if unanswered >= 2 and not priced:
                _answered_empty.add(key)
                log("    Google's pages for these dates carry no prices yet (too far ahead); trying again later")
                return []
            continue
        answered = True
        memo[f"{d}|{r}"] = [price, time.time()]
        if price:
            priced[(d, r)] = price
        time.sleep(PAUSE_BETWEEN_DATES)
    if not priced:
        if answered:
            _answered_empty.add(key)
            log(f"    no direct flights on sale yet for any of the {len(pairs)} date pairs")
        return []
    (d, r), price = min(priced.items(), key=lambda kv: (kv[1], kv[0]))
    log(f"    cheapest dates: {d} to {r}, {inr(price)}; loading its flights")
    concrete = (origin, destination, d, r)
    _google_insights.pop(concrete, None)
    try:
        full = _search_once(concrete, settings, set()) if not out_of_time() else []
    except Exception as e:
        log(f"    flights for {d} to {r}: {_problem(e)}")
        full = []
    if concrete in _google_insights:
        _google_insights[key] = _google_insights.pop(concrete)
    if full:
        return full
    times = tuple(datetime.fromisoformat(x).strftime("%a %-d %b") for x in (d, r))
    return [Option(price=price, flights=(d, r), times=times)]  # the price, without flight details this time


def _date_grid(origin: str, destination: str, start: date, end: date, days: int | None,
               settings: dict) -> dict[tuple, float]:
    """Cheapest direct price per departure day (and return day) from start to end.

    Google's search page has no date grid, so each day costs one page load:
    callers ask only for the days they need (usually one at a time)."""
    out: dict[tuple, float] = {}
    d = start
    while d <= end:
        r = d + timedelta(days=days) if days else None
        dates = (d.isoformat(),) + ((r.isoformat(),) if r else ())
        _, price = _price_on(origin, destination, dates[0], r.isoformat() if r else None, settings)
        if price:
            out[dates] = price
        d += timedelta(days=1)
        if d <= end:
            time.sleep(PAUSE_BETWEEN_SEARCHES)
    return out


def trip_insights(w: Watch, settings: dict, today: date, grid_fn=None) -> dict | None:
    """How a watch's dates compare: the same trip on the same weekday within
    30 days either side, and leaving or returning one day earlier or later.
    Prices are the cheapest direct option on any airline for each date pair."""
    grid_fn = grid_fn or _date_grid
    dep = date.fromisoformat(w.depart)
    ret = date.fromisoformat(w.ret) if w.ret else None
    days = (ret - dep).days if ret else None
    first_day = today + timedelta(days=1)
    start, end = max(dep - timedelta(days=30), first_day), dep + timedelta(days=30)
    if end < first_day:
        return None
    # One page per date: the same weekday in each week of the window, then the
    # days around yours. Gentle on Google: a short pause between pages.
    grid: dict = {}
    d = start + timedelta(days=(dep.weekday() - start.weekday()) % 7)
    while d <= end:
        if out_of_time():
            return None  # finished on a later run
        grid.update(grid_fn(w.origin, w.destination, d, d, days, settings))
        d += timedelta(days=7)
    if not grid:
        return None

    def pair(d, r):
        return (d.isoformat(),) + ((r.isoformat(),) if r else ())
    similar = []
    for dates, price in sorted(grid.items()):
        if date.fromisoformat(dates[0]).weekday() == dep.weekday():
            similar.append({"depart": dates[0], "return": dates[1] if len(dates) > 1 else None, "price": price})
    wanted: dict = {}
    for dd in (-1, 0, 1):
        for rr in ((-1, 0, 1) if ret else (None,)):
            d = dep + timedelta(days=dd)
            r = ret + timedelta(days=rr) if ret else None
            if d < first_day or (r and r <= d):
                continue
            wanted.setdefault((r - d).days if r else None, []).append((d, r))
    nearby = []
    for length, pairs in wanted.items():
        for d, r in pairs:
            if pair(d, r) not in grid:
                if out_of_time():
                    return None  # finished on a later run
                grid.update(grid_fn(w.origin, w.destination, d, d, length, settings))
            nearby.append({"depart": d.isoformat(), "return": r.isoformat() if r else None,
                           "price": grid.get(pair(d, r))})
    nearby.sort(key=lambda x: (x["depart"], x["return"] or ""))
    yours = grid.get(pair(dep, ret))
    # Google's date grid occasionally returns a nonsense price (e.g. ₹413 for an
    # international round trip): drop anything under a quarter of the median.
    known = sorted(x["price"] for x in similar + nearby if x["price"])
    if known:
        floor = known[len(known) // 2] * 0.25
        for x in similar + nearby:
            if x["price"] is not None and x["price"] < floor:
                x["price"] = None
        similar = [x for x in similar if x["price"] is not None]
        if yours is not None and yours < floor:
            yours = None
    return {"days": days, "yours": yours, "similar": similar, "nearby": nearby}


def _median(values: list[float]) -> float | None:
    v = sorted(values)
    n = len(v)
    return None if not n else (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2)


def book_or_wait(google: dict | None, comparison: dict | None, depart: str, today: date) -> dict | None:
    """A transparent book-or-wait verdict (dashboard only).

    Not a forecast model: a score from 0 (book now) to 100 (waiting looks
    worthwhile) built from four signals, each returned as a plain reason:
    Google's typical range for the trip (12 months of route history), Google's
    last 60 days of prices, whether the dates are a peak compared with the same
    trip in other weeks, and the days left before departure.
    """
    if not google:
        return None
    days = (date.fromisoformat(depart) - today).days
    if days < 0:
        return None
    now, low, high = google["now"], google["low"], google["high"]
    score = 50.0
    reasons: list[dict] = []

    def add(points: float, text: str) -> None:
        nonlocal score
        score += points
        reasons.append({"text": text, "points": round(points),
                        "toward": "wait" if points > 0 else "book" if points < 0 else "neutral"})

    # Peak dates first: if the dates are a holiday or long weekend, "above the
    # typical range" is largely that same fact, so it counts for less.
    # And if most nearby weeks are above Google's range too, the whole season is
    # pricier than usual: "above the range" is not about your dates, so it also
    # counts for less, and the sentence says so (no "wait" next to "cheaper
    # than other weeks" without an explanation).
    peak_pct = cheap_pct = typical_week = None
    if comparison and comparison.get("yours") and comparison.get("similar"):
        others = [x["price"] for x in comparison["similar"] if x["depart"] != depart and x.get("price")]
        if len(others) >= 3:
            typical_week = _median(others)
            pct = (comparison["yours"] - typical_week) / typical_week
            if pct >= 0.25:
                peak_pct = pct
            elif pct <= -0.08:
                cheap_pct = -pct
    season_high = typical_week is not None and peak_pct is None and typical_week > high

    span = f"{inr(low)}–{inr(high)}"
    if now < low:
        add(-25, f"The cheapest fare for your dates ({inr(now)}) is below Google's typical range for this trip ({span}).")
    elif now > high:
        points = 20 + min(10, (now - high) / high * 50)
        if peak_pct is not None:
            add(points / 2, f"The cheapest fare for your dates ({inr(now)}) is above Google's typical range for this trip ({span}), "
                            "largely because of the peak dates.")
        elif season_high:
            add(points / 2, f"The cheapest fare for your dates ({inr(now)}) is above Google's typical range for this trip ({span}), but so are "
                            f"most weeks around it (typical {inr(typical_week)}): the whole season costs more "
                            "than usual right now.")
        else:
            add(points, f"The cheapest fare for your dates ({inr(now)}) is above Google's typical range for this trip ({span}).")
    else:
        pos = (now - low) / (high - low) if high > low else 0.5
        part = "lower" if pos < 0.34 else "middle" if pos < 0.67 else "upper"
        add((pos - 0.5) * 30, f"The cheapest fare for your dates ({inr(now)}) is in the {part} part of Google's typical range ({span}).")

    hist = [price for _, price in google.get("history") or []]
    if len(hist) >= 14:
        share_below = sum(1 for price in hist if price < now) / len(hist)
        if share_below <= 0.10:
            add(-15, f"Close to the lowest of the last {len(hist)} days ({inr(min(hist))}).")
        elif share_below >= 0.75:
            add(10, f"Higher than on {round(share_below * 100)}% of the last {len(hist)} days (lowest {inr(min(hist))}).")
        if len(hist) >= 8 and hist[-8]:
            change = (now - hist[-8]) / hist[-8]
            if change >= 0.05:
                add(-8, f"Up {round(change * 100)}% in the past week; rising fares often keep rising as the date nears.")
            elif change <= -0.05:
                add(8, f"Down {round(-change * 100)}% in the past week; the fall may continue.")

    if peak_pct is not None:
        add(-12, f"Your dates cost {round(peak_pct * 100)}% more than the same trip in other weeks: a peak "
                 "(holiday or long weekend), and peak dates rarely get cheaper closer in.")

    if cheap_pct is not None:
        add(-8, f"Your dates are {round(cheap_pct * 100)}% cheaper than the same trip in other weeks "
                f"({inr(typical_week)} in a typical week), so changing dates is unlikely to save.")

    if days < 21:
        add(-25, f"{days} days to go: fares usually rise in the last three weeks.")
    elif days < 54:
        add(-10, f"{days} days to go: on average fares are lowest about 54–78 days before departure, "
                 "so that window is closing.")
    elif days <= 90:
        add(0, f"{days} days to go: inside the usual cheapest window (about 54–78 days before departure).")
    else:
        add(10, f"{days} days to go: plenty of time for a lower fare to show up.")

    score = max(0, min(100, round(score)))
    if score < 40:
        verdict, title = "book", "Good time to book"
    elif score <= 60:
        verdict, title = "fair", "Fair time to book"
    else:
        verdict, title = "wait", "Wait for a better price"
    top = sorted((r for r in reasons if r["points"]), key=lambda r: -abs(r["points"]))
    return {"score": score, "verdict": verdict, "title": title, "reasons": reasons,
            "summary": top[0]["text"] if top else reasons[0]["text"],
            "range": [low, high], "now": now, "days": days}


def refresh_insights(active: list[Watch], settings: dict, store, now_dt: datetime) -> dict:
    """Recompute comparisons older than insights_every_hours, while the run's
    time budget lasts. Returns the full current set (old ones kept on failure)."""
    current = dict(store.load_latest().get("insights", {}))
    # Each date's price is remembered for a day, so a comparison (one page per
    # date) can be spread over several short runs without loading a page twice.
    prices = dict(current.pop(DATE_PRICES_KEY, None) or {})
    for k in [k for k, (_, at) in prices.items() if (now_dt - datetime.fromisoformat(at)).total_seconds() > 2 * 86400]:
        del prices[k]

    def remembered_grid(origin, destination, start, end, days, settings):
        if start != end:
            return _date_grid(origin, destination, start, end, days, settings)
        r = start + timedelta(days=days) if days else None
        dates = (start.isoformat(),) + ((r.isoformat(),) if r else ())
        k = "|".join((origin, destination) + dates)
        hit = prices.get(k)
        if hit and (now_dt - datetime.fromisoformat(hit[1])).total_seconds() < settings["insights_every_hours"] * 3600:
            return {dates: hit[0]}
        out = _date_grid(origin, destination, start, end, days, settings)
        if dates in out:
            prices[k] = [out[dates], now_dt.isoformat()]
        time.sleep(PAUSE_BETWEEN_DATES)
        return out
    wanted = {}
    for w in active:
        if not w.flexible:
            wanted.setdefault(w.search_id, w)
    for sid in [k for k in current if k not in wanted]:
        del current[sid]
    max_age = settings["insights_every_hours"] * 3600
    for sid, w in wanted.items():
        info = current.get(sid) or {}
        stamp = info.get("checked_at") if info.get("ok") else info.get("failed_at")
        if stamp and (now_dt - datetime.fromisoformat(stamp)).total_seconds() < (max_age if info.get("ok") else 3600):
            continue  # fresh enough (or failed less than an hour ago)
        if out_of_time():
            log("Date comparisons wait for the next run (time budget used).")
            break
        log(f"Comparing dates for {w.origin}->{w.destination} {w.depart}" + (f" to {w.ret}" if w.ret else ""))
        try:
            result = trip_insights(w, settings, now_dt.date(), grid_fn=remembered_grid)
        except ConfigError:
            raise
        except Exception as e:
            log(f"  date comparison failed: {type(e).__name__}: {e}")
            result = None
        if result:
            current[sid] = {"checked_at": now_dt.isoformat(), "ok": True, **result}
        elif out_of_time():
            log("  date comparison not finished: continues on the next run")
            break
        else:
            current[sid] = {**info, "ok": False, "failed_at": now_dt.isoformat()}  # keep the last good numbers
    current[DATE_PRICES_KEY] = prices
    return current


def probe(origin: str, destination: str, depart: str, ret: str | None = None) -> None:
    """Print what Google's search page carries for one search: which data parts are
    filled, how many flight rows, and the cheapest direct prices."""
    _tune_library()
    from fli.core.builders import build_flight_segments
    from fli.models import Airport, FlightSearchFilters, MaxStops, PassengerInfo, SortBy
    from fli.search import SearchFlights
    from fli.search._tfs import build_tfs, extract_payload, page_url
    segs, trip_type = build_flight_segments(Airport[origin], Airport[destination], depart, ret)
    f = FlightSearchFilters(trip_type=trip_type, passenger_info=PassengerInfo(adults=1), flight_segments=segs,
                            stops=MaxStops.NON_STOP, sort_by=SortBy.CHEAPEST)
    client = SearchFlights()
    url = page_url(build_tfs(f), "INR", "en", "IN")
    if os.environ.get("PROBE_SEARCH_PATH"):
        url = url.replace("/travel/flights?", "/travel/flights/search?")
    print(f"  url: {url[:90]}")
    resp = client.client.get(url, impersonate="chrome", allow_redirects=True)
    html = resp.text
    title = re.search(r"<title>(.*?)</title>", html, re.S)
    print(f"  final URL: {str(getattr(resp, 'url', ''))[:120]}")
    print(f"  title: {(title.group(1).strip() if title else '-')[:100]!r}; data blocks: "
          f"{re.findall(r'AF_initDataCallback[(][{]key: .(ds:[0-9]+)', html)}; signs: " +
          ", ".join(f"{k}={html.count(k)}" for k in ("unusual traffic", "/sorry/", "consent.google", "Before you continue",
                                                       "captcha", "Verifying", "ErrorResponse", "ds:1")))
    import os as _os
    for m in re.finditer(r"AF_initDataCallback[(][{]key: '(ds:[0-9]+)'.*?data:(.*?), sideChannel", html, re.S):
        blob = m.group(2)
        print(f"  {m.group(1)}: {len(blob)} chars; IATA {origin}={blob.count(chr(34) + origin + chr(34))} "
              f"{destination}={blob.count(chr(34) + destination + chr(34))}; 6E={blob.count(chr(34) + '6E' + chr(34))} "
              f"IX={blob.count(chr(34) + 'IX' + chr(34))}; start {blob[:160]!r}")
        if _os.environ.get("PROBE_DUMP"):
            Path(_os.environ["PROBE_DUMP"]).mkdir(exist_ok=True)
            (Path(_os.environ["PROBE_DUMP"]) / f"{origin}-{destination}-{m.group(1)}.json").write_text(blob)
    p = extract_payload(html) or []
    filled = [i for i, x in enumerate(p) if x is not None]
    rows = _shopping(client, f, dict(currency="INR", country="IN", language="en"))
    label = f"{origin}->{destination} {depart}" + (f" return {ret}" if ret else "")
    print(f"{label}: HTTP {resp.status_code}, {len(resp.text)} bytes, data parts {filled[:10]}, "
          f"rows {'refused' if rows is None else len(rows)}" +
          (f", cheapest {inr(min(r.price for r in rows if r.price))}" if rows else ""))


def run(args) -> int:
    if args.probe:
        for spec in args.probe:
            parts = spec.split(",")
            probe(*parts)
            time.sleep(3)
        return 0
    if args.test_notify:
        load_config(Path(args.config))
        ok = send("✈️ Test message from your flight tracker. Price alerts will arrive here.", False)
        return 0 if ok else 1
    store = open_store(Path(args.data_dir))
    if store.kind == "redis" and not args.dry_run and not store.acquire_lock(RUN_BUDGET_SECONDS + 120):
        log("Another check is running (Vercel or GitHub); nothing to do.")
        return 0
    try:
        report = check(Path(args.config), store, summary=args.summary, force=args.force, dry_run=args.dry_run,
                       dashboard_out=None if store.kind == "redis" else Path(args.dashboard))
    finally:
        if store.kind == "redis" and not args.dry_run:
            store.release_lock()
    return report["exit_code"]


def save_latest(store, results: dict, now: str, insights: dict | None = None,
                google: dict | None = None, keep: set[str] | None = None) -> None:
    """Every direct option per search at its latest successful check, plus
    the latest date comparisons."""
    latest = store.load_latest()
    searches = latest.get("searches", {})
    for key, options in results.items():
        if options is None:
            continue  # keep the previous snapshot for searches Google did not answer
        searches[search_id(key)] = {
            "checked_at": now,
            "options": [{"price": o.price, "flights": list(o.flights), "legs": list(o.legs)} for o in options],
        }
    merged_google = {k: v for k, v in (latest.get("google") or {}).items() if keep is None or k in keep}
    merged_google.update(google or {})
    store.save_latest({"updated_at": now, "searches": searches,
                       "insights": insights if insights is not None else latest.get("insights", {}),
                       "google": merged_google})


def build_dashboard_safely(config: Path, store, out: Path) -> Path | None:
    try:
        import dashboard
        dashboard.build(config, store, out)
        log(f"Dashboard written to {out}")
        return out
    except Exception as e:  # the dashboard must never stop alerts
        log(f"Dashboard not built: {type(e).__name__}: {e}")
        return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(HERE / "watches.toml"), help="watch list (default: watches.toml)")
    parser.add_argument("--data-dir", default=str(HERE / "data"), help="where prices are saved (default: data/)")
    parser.add_argument("--dashboard", default=str(HERE / "dashboard" / "index.html"),
                        help="where to write the dashboard page (default: dashboard/index.html)")
    parser.add_argument("--summary", action="store_true", help="also send a summary of every watch")
    parser.add_argument("--force", action="store_true", help="check every watch, even if checked recently")
    parser.add_argument("--dry-run", action="store_true", help="print only; send and save nothing")
    parser.add_argument("--test-notify", action="store_true", help="send a test message and exit")
    parser.add_argument("--probe", nargs="+", metavar="X",
                        help="show what Google's page returns for FROM TO DATE [RETURN] (diagnosis; saves and sends nothing)")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except ConfigError as e:
        log(f"Config problem: {e}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
