"""
MockUp engine: reads the weekly WellSky schedule, fits open shifts around a
caregiver's existing shifts, and draws the caregiver PDFs.

No Streamlit in here, so it can be tested on its own.
"""

import io
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta

from bs4 import BeautifulSoup

import fills_core as core

BUFFER_MINUTES = 15          # gap used when a shift doesn't say otherwise
UTAH_ONLY_BUFFER = 15        # clients tagged only Utah County need this much room between shifts
OTHER_BUFFER = 30            # every other client (any other area, or Utah County plus another) needs this much


def buffer_for(regions):
    """Minutes to keep between a fitted open shift and its neighbors, based on the client's area tags."""
    return UTAH_ONLY_BUFFER if list(regions or []) == ["Utah County"] else OTHER_BUFFER
ALL_REGIONS = list(core.REGIONS)
UNKNOWN_REGION = "Area unknown"

DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


# ==========================================
# TIME HELPERS
# ==========================================

_TIME_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([aApP])?(?:\.?[mM]\.?)?")


def parse_time_range(text: str):
    """'9:00 AM - 1:00 PM', '9a-1p', '5:30-6:30a' -> (540, 780), else None."""
    found = [m for m in _TIME_RE.findall(text or "") if m[1] or m[2]]
    if len(found) < 2:
        return None
    (h1, m1, a1), (h2, m2, a2) = found[0], found[1]
    if not a2:
        return None

    def to_min(h, m, ap):
        h = int(h) % 12
        if ap.lower() == "p":
            h += 12
        return h * 60 + int(m or 0)

    end = to_min(h2, m2, a2)
    if a1:
        start = to_min(h1, m1, a1)
    else:                                   # "5:30-6:30a": the first time shares the second's am/pm unless that runs backwards
        start = to_min(h1, m1, a2)
        if start > end:
            start = to_min(h1, m1, "a" if a2.lower() == "p" else "p")
    if end < start:
        end += 24 * 60
    return start, end


def fmt12(minutes):
    """540 -> '9:00 AM'. None -> ''."""
    if minutes is None:
        return ""
    minutes %= 24 * 60
    h, m = divmod(minutes, 60)
    return f"{(h + 11) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"


def fmt_short(minutes):
    """540 -> '9a', 570 -> '9:30a'."""
    if minutes is None:
        return ""
    h, m = divmod(minutes % (24 * 60), 60)
    return f"{(h + 11) % 12 + 1}{(':%02d' % m) if m else ''}{'a' if h < 12 else 'p'}"


def fmt_range(start, end):
    if start is None or end is None:
        return "Time TBD"
    return f"{fmt12(start)} – {fmt12(end)}"


def to_hhmm(minutes):
    if minutes is None:
        return ""
    h, m = divmod(minutes, 60)
    return f"{h:02d}:{m:02d}"


def from_hhmm(text):
    try:
        h, m = text.split(":")[:2]
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


# ==========================================
# READING THE WELLSKY PAGES
# ==========================================

CAREGIVERS_URL = core.BASE_URL + "/dashboard/live/weekly/caregivers/"
def _clean_name(text: str) -> str:
    """'Anderson, Collette' -> 'Collette Anderson'."""
    text = re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip(" ,-")
    if "," in text:
        last, first = (p.strip() for p in text.split(",", 1))
        text = f"{first} {last}".strip()
    return text


def _client_short(text: str) -> str:
    """'Smith, Jane' -> 'Jane S.'"""
    if "," in text:
        last, first = (p.strip() for p in text.split(",", 1))
        return core.short_name(last, first)
    return text


def _stamp(attr):
    """'2026-12-06 05:30:00-0700' -> datetime (WellSky's own local clock time)."""
    try:
        return datetime.strptime(attr[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _minutes(start_dt, end_dt):
    """(start, end) as minutes after midnight of the start day."""
    s = start_dt.hour * 60 + start_dt.minute
    if end_dt is None:
        return s, None
    e = int((end_dt - start_dt.replace(hour=0, minute=0, second=0)).total_seconds() // 60)
    return s, e


def _week_start(dates):
    earliest = min(dates)
    return earliest - timedelta(days=(earliest.weekday() + 1) % 7)


_ROW_START = re.compile(r"<tr\b[^>]*?\bclass\s*=\s*[\"'][^\"']*\bsched_row\b", re.I)
_ROW_ID = re.compile(r"data-caregiver-id\s*=\s*[\"'](\d+)[\"']", re.I)
_TAG_BODY = r"""(?:[^>"']|"[^"]*"|'[^']*')*"""        # tag attributes, allowing a ">" inside quoted values
_ROW_NAME = re.compile(r"person-name" + _TAG_BODY + r">\s*<a\b" + _TAG_BODY + r">(.*?)</a>", re.I | re.S)


def _row_slices(html: str) -> list:
    """The raw HTML of each schedule row (start of one row up to the start of the next)."""
    starts = [m.start() for m in _ROW_START.finditer(html)]
    return [html[st:(starts[i + 1] if i + 1 < len(starts) else len(html))] for i, st in enumerate(starts)]


def _week_start_from_html(html: str):
    m = re.search(r"day-data[^>]*data-start\s*=\s*[\"'](\d\d/\d\d/\d{4})", html)
    if not m:
        m = re.search(r"data-start\s*=\s*[\"'](\d\d/\d\d/\d{4})", html)
    if m:
        try:
            return datetime.strptime(m.group(1), "%m/%d/%Y").date()
        except ValueError:
            pass
    return None


def _names_by_beautifulsoup(html: str) -> list:
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for row in soup.find_all("tr", class_="sched_row"):
        cid = row.get("data-caregiver-id")
        person = row.find("div", class_="person-name")
        a_tag = person.find("a") if person else None
        if cid and a_tag and cid not in seen:
            seen.add(cid)
            out.append({"id": cid, "name": _clean_name(a_tag.get_text(" ", strip=True))})
    return out


def parse_caregiver_list(html: str) -> dict:
    """
    Select tab: only each caregiver's name and ID (plus the week), as quickly as possible.
    Schedules are read later, for just the caregivers who get picked.
    """
    out, seen = [], set()
    for chunk in _row_slices(html):
        mid, mname = _ROW_ID.search(chunk), _ROW_NAME.search(chunk)
        if not (mid and mname):
            continue
        cid = mid.group(1)
        if cid in seen:
            continue
        seen.add(cid)
        text = re.sub(r"<[^>]+>", " ", mname.group(1))
        text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)       # decodes &amp; etc.
        out.append({"id": cid, "name": _clean_name(text)})
    if not out or len(out) < len(_row_slices(html)) * 0.9 or any(re.search(r'[<>"=]', c['name']) for c in out):                        # regex missed some: use the careful parser
        out = _names_by_beautifulsoup(html)
    if not out:
        raise core.FillsError("No caregiver rows found on the caregiver schedule page.")
    out.sort(key=lambda c: c["name"].lower())
    week_start = _week_start_from_html(html)
    return {"week_start": week_start.isoformat() if week_start else None, "caregivers": out}


def parse_caregiver_schedules(html: str, ids) -> list:
    """Scheduled shifts for just the given caregiver IDs."""
    wanted = {str(i) for i in ids}
    scheduled = []
    for chunk in _row_slices(html):
        mid = _ROW_ID.search(chunk)
        if not mid or mid.group(1) not in wanted:
            continue
        cid = mid.group(1)
        wanted.discard(cid)
        row = BeautifulSoup(chunk, "html.parser").find("tr", class_="sched_row")
        if row is None:
            continue
        for event in row.find_all("div", class_="_event"):
            classes = " ".join(event.get("class", [])).upper()
            if "CANCEL" in classes or event.get("data-event-type", "shift") != "shift":
                continue
            start = _stamp(event.get("data-start"))
            if not start:
                continue
            s, e = _minutes(start, _stamp(event.get("data-end")))
            link = event.find("a", class_="name")
            client_text, client_id = "", ""
            if link:
                span = link.find("span", class_="time")
                client_text = link.get_text(" ", strip=True)
                if span:
                    client_text = client_text.replace(span.get_text(" ", strip=True), "", 1)
                m = re.search(r"/clients/(\d+)", link.get("href", "") or "")
                client_id = m.group(1) if m else ""
            client_text = re.sub(r"\s+", " ", client_text.replace("\xa0", " ")).strip()
            scheduled.append({
                "id": f"e{event.get('data-event-id') or len(scheduled)}_{len(scheduled)}",
                "open": False, "caregiver_id": cid,
                "client": _client_short(client_text),
                "client_id": client_id, "city": "", "regions": [],
                "date": start.strftime("%Y-%m-%d"), "start": s, "end": e,
            })
    return scheduled


def parse_caregivers(html: str) -> dict:
    """Everything at once (names plus every caregiver's schedule)."""
    data = parse_caregiver_list(html)
    data["scheduled"] = parse_caregiver_schedules(html, [c["id"] for c in data["caregivers"]])
    if not data["week_start"]:
        dates = [date.fromisoformat(e["date"]) for e in data["scheduled"]]
        if not dates:
            raise core.FillsError("Couldn't work out which week the caregiver page shows.")
        data["week_start"] = _week_start(dates).isoformat()
    return data


def parse_client_weekly(html: str) -> list:
    """
    The weekly *client* dashboard -> the open shifts, each with its client id and,
    for clients with several visits that day, which visit it is.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.find_all("tr", class_="sched_row")
    if not rows:
        raise core.FillsError("No client rows found on the schedule page.")

    events, n = [], 0
    for row in rows:
        person = row.find("div", class_="person-name")
        a_tag = person.find("a") if person else None
        if not a_tag:
            continue
        client_text = a_tag.get_text(strip=True)
        if "," not in client_text:
            continue
        last, first = (x.strip() for x in client_text.split(",", 1))
        client_id = row.get("data-client-id") or ""
        if not client_id:
            m = re.search(r"/clients/(\d+)", a_tag.get("href", "") or "")
            client_id = m.group(1) if m else ""

        for event in row.find_all("div", attrs={"data-start": True}):
            start = _stamp(event["data-start"])
            if not start:
                continue
            end_dt = _stamp(event.get("data-end"))
            if end_dt is None:
                span = event.find("span", class_="time")
                rng = parse_time_range(span.get_text(" ", strip=True)) if span else None
                s, e = (rng if rng else (start.hour * 60 + start.minute, None))
            else:
                s, e = _minutes(start, end_dt)
            n += 1
            events.append({
                "id": f"o{event.get('data-event-id') or n}_{n}",
                "open": core.has_shift_class(event.get("class")),
                "client": core.short_name(last, first), "client_id": client_id or client_text,
                "city": "", "regions": [], "date": start.strftime("%Y-%m-%d"), "start": s, "end": e,
            })

    by_client_day = {}
    for ev in events:
        by_client_day.setdefault((ev["client_id"], ev["date"]), []).append(ev)
    for group in by_client_day.values():
        group.sort(key=lambda e: e["start"] if e["start"] is not None else 0)
        for i, ev in enumerate(group, 1):
            ev["visit"] = i if len(group) > 1 else None
            ev["visits_total"] = len(group)
    return [e for e in events if e["open"]]


def load_caregivers(username, password, weeks, progress=None) -> dict:
    """Select tab: just the caregiver dashboard, so it's quick."""
    waiter = core.Waiter(progress)
    _session, html = core.login_and_fetch_weekly(username, password, weeks, waiter, url=CAREGIVERS_URL)
    waiter.say("Reading caregivers...")
    data = parse_caregiver_list(html)
    if not data["week_start"]:                        # rare: no day cells; fall back to the full parse
        data = parse_caregivers(html)
    data["html"] = html                               # kept so picked caregivers' schedules can be read later
    return data


def load_schedules_for(dataset, picked) -> None:
    """Read the picked caregivers' scheduled shifts from the saved page (only the ones not read yet)."""
    done = dataset.setdefault("schedules_read", [])
    todo = [c for c in picked if c not in done]
    if todo and dataset.get("html"):
        dataset.setdefault("scheduled", []).extend(parse_caregiver_schedules(dataset["html"], todo))
        done.extend(todo)
    dataset.setdefault("scheduled", [])


def load_open_shifts(username, password, weeks, progress=None) -> dict:
    """Build tab: the client dashboard's open shifts, plus each client's city and area from their profile."""
    waiter = core.Waiter(progress)
    session, html = core.login_and_fetch_weekly(username, password, weeks, waiter)
    waiter.say("Finding open shifts...")
    opens = parse_client_weekly(html)

    profiles = core.fetch_profiles(session, [o["client_id"] for o in opens if o["client_id"].isdigit()], waiter)
    for o in opens:
        prof = profiles.get(o["client_id"])
        if prof:
            o["city"] = prof["city"]
            o["regions"] = core.get_regions(prof["tags"], ALL_REGIONS)
        if not o["regions"]:
            o["regions"] = [UNKNOWN_REGION]
    return {"open_shifts": opens, "has_unknown_region": any(UNKNOWN_REGION in o["regions"] for o in opens)}


class OpenShiftsJob:
    """
    Fetches the open shifts in a background thread so it can run while the scheduler is still
    choosing caregivers. The thread never touches Streamlit; the page just checks on it.
    """

    def __init__(self, username, password, weeks):
        import threading
        self.status = "running"            # running | done | error
        self.result = None
        self.error = None
        self.messages = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, args=(username, password, weeks), daemon=True)
        self._thread.start()

    def _note(self, message):
        with self._lock:
            self.messages.append(str(message))

    def last_message(self):
        with self._lock:
            return self.messages[-1] if self.messages else "Starting..."

    def _run(self, username, password, weeks):
        try:
            result = load_open_shifts(username, password, weeks, progress=self._note)
            self.result, self.status = result, "done"
        except BaseException as e:              # shown to the user later, on the main thread
            self.error, self.status = e, "error"

    @property
    def finished(self):
        return self.status != "running"


# ==========================================
# SAMPLE DATA (for trying the app without WellSky)
# ==========================================

def demo_dataset(week_start=None) -> dict:
    if week_start is None:
        today = date.today()
        week_start = today + timedelta(days=(6 - today.weekday()) % 7 or 7)  # next Sunday
    ws = week_start

    def d(i):
        return (ws + timedelta(days=i)).isoformat()

    T = lambda h, m=0: h * 60 + m
    n = [0]
    names = ["Maria Alvarez", "James Okafor", "Priya Raman", "Tyler Brooks", "Hannah Lund", "Daniel Reyes"]
    cid = {name: str(100 + i) for i, name in enumerate(names)}

    def ev(open_, client, city, regions, day, s, e, cg=None, visit=None, total=1):
        n[0] += 1
        return {"id": f"{'o' if open_ else 'e'}{n[0]}", "open": open_, "client": client, "client_id": str(n[0]),
                "city": city, "regions": regions, "date": d(day), "start": s, "end": e,
                "caregiver_id": cid.get(cg), "visit": visit, "visits_total": total}

    U, S, W = "Utah County", "Salt Lake County", "Weber/Davis/Logan"
    sched = [
        ev(0, "Robert T.", "Provo", [U], 1, T(8), T(12), "Maria Alvarez"),
        ev(0, "Dana W.", "Provo", [U], 1, T(14), T(18), "Maria Alvarez"),
        ev(0, "Robert T.", "Provo", [U], 3, T(9), T(13), "Maria Alvarez"),
        ev(0, "Lena N.", "Orem", [U], 5, T(8), T(14), "Maria Alvarez"),
        ev(0, "Paul H.", "Salt Lake City", [S], 0, T(10), T(16), "James Okafor"),
        ev(0, "Greta L.", "Murray", [S], 2, T(7), T(11), "James Okafor"),
        ev(0, "Paul H.", "Salt Lake City", [S], 2, T(15), T(19), "James Okafor"),
        ev(0, "Greta L.", "Murray", [S], 4, T(8), T(12), "James Okafor"),
        ev(0, "Eva S.", "Sandy", [S], 1, T(9), T(15), "Priya Raman"),
        ev(0, "Eva S.", "Sandy", [S], 2, T(9), T(15), "Priya Raman"),
        ev(0, "Marco C.", "Draper", [S], 3, T(16), T(20), "Priya Raman"),
        ev(0, "Eva S.", "Sandy", [S], 6, T(9), T(13), "Priya Raman"),
        ev(0, "Hal J.", "Ogden", [W], 1, T(13), T(17), "Tyler Brooks"),
        ev(0, "Hal J.", "Ogden", [W], 4, T(13), T(17), "Tyler Brooks"),
        ev(0, "Fay C.", "Layton", [W], 5, T(9), T(12), "Tyler Brooks"),
        ev(0, "Abe B.", "Orem", [U], 0, T(8), T(12), "Hannah Lund"),
        ev(0, "Abe B.", "Orem", [U], 3, T(8), T(12), "Hannah Lund"),
        ev(0, "Kay O.", "Lehi", [U], 3, T(13), T(17), "Hannah Lund"),
        ev(0, "Abe B.", "Orem", [U], 5, T(10), T(16), "Hannah Lund"),
    ]
    opens = [
        ev(1, "Wes F.", "Provo", [U], 1, T(12, 30), T(14)),
        ev(1, "Vera D.", "Orem", [U], 1, T(18), T(21)),
        ev(1, "Bea W.", "Sandy", [S], 2, T(11, 30), T(14, 30)),
        ev(1, "Cal A.", "Salt Lake City", [S], 2, T(8), T(10), visit=1, total=2),
        ev(1, "Cal A.", "Salt Lake City", [S], 2, T(17), T(19), visit=2, total=2),
        ev(1, "Nina G.", "Provo", [U], 3, T(14), T(18)),
        ev(1, "Tom H.", "Orem", [U], 4, T(12, 30), T(16, 30)),
        ev(1, "Rae D.", "Ogden", [W], 4, T(17), T(20)),
        ev(1, "Owen P.", "Lehi", [U], 5, T(16), T(19)),
        ev(1, "Sue M.", "Sandy", [S], 6, T(13, 30), T(17, 30)),
        ev(1, "Ira K.", "Logan", [W], 0, T(13), T(17)),
        ev(1, "Mae R.", "Draper", [S], 3, T(9), T(11), visit=1, total=2),
        ev(1, "Mae R.", "Draper", [S], 3, T(15), T(17), visit=2, total=2),
    ]
    return {
        "week_start": ws.isoformat(),
        "caregivers": [{"id": cid[nm], "name": nm} for nm in names],   # includes caregivers with no shifts
        "scheduled": sched,
        "open_shifts": opens,
        "has_unknown_region": False,
        "demo": True,
    }


# ==========================================
# FITTING OPEN SHIFTS INTO A DAY
# ==========================================

def fit_day(items, buffer=BUFFER_MINUTES):
    """
    items: one day's shifts in the order the scheduler arranged them. Each is
      {"ref", "open": bool, "start", "end"}  (existing shifts: their times;
      open shifts: their original WellSky times).
    Returns {ref: (start, end) or None} for every open shift, where None means
    "doesn't fit, leave blank".

    Rules: an open shift sitting between two existing shifts is kept `buffer`
    minutes from at least one of them (`buffer`, or the shift's own "buffer" if it has one), on the side nearer its original time. With
    only one neighbor it keeps its original time unless that is closer than
    `buffer`. Several open shifts in a row are fitted as one block.
    """
    result = {}
    i, n = 0, len(items)
    while i < n:
        if not items[i]["open"]:
            i += 1
            continue
        j = i
        while j < n and items[j]["open"]:
            j += 1
        run = items[i:j]
        prev_end = items[i - 1]["end"] if i > 0 else None
        next_start = items[j]["start"] if j < n else None
        _fit_run(run, prev_end, next_start, buffer, result)
        i = j
    return result


def _fit_run(run, prev_end, next_start, default_buffer, result):
    durations = []
    for it in run:
        if it["start"] is None or it["end"] is None or it["end"] <= it["start"]:
            durations = None
            break
        durations.append(it["end"] - it["start"])
    if durations is None:
        for it in run:
            result[it["ref"]] = None
        return

    bufs = [it.get("buffer", default_buffer) for it in run]
    gaps = [max(bufs[k], bufs[k + 1]) for k in range(len(run) - 1)]     # room between open shifts in a row
    total = sum(durations) + sum(gaps)
    pref = run[0]["start"]
    lo = prev_end + bufs[0] if prev_end is not None else None
    hi = next_start - bufs[-1] if next_start is not None else None

    if lo is not None and hi is not None:
        if hi - lo < total:
            start = None
        else:
            flush_low, flush_high = lo, hi - total
            start = flush_low if abs(flush_low - pref) <= abs(flush_high - pref) else flush_high
    elif lo is not None:
        start = max(pref, lo)
    elif hi is not None:
        start = min(pref, hi - total)
    else:
        start = pref

    if start is not None and (start < 0 or start + total > 24 * 60):
        start = None
    if start is None:
        for it in run:
            result[it["ref"]] = None
        return
    t = start
    for k, (it, d) in enumerate(zip(run, durations)):
        result[it["ref"]] = (t, t + d)
        t += d + (gaps[k] if k < len(gaps) else 0)


# ==========================================
# BUILD -> REVIEW -> SEND DATA
# ==========================================

def board_data(dataset, picked, plan=None):
    """What the Build screen needs, as plain JSON."""
    ws = date.fromisoformat(dataset["week_start"])
    days = [{"date": (ws + timedelta(days=i)).isoformat(), "name": DAY_NAMES[i],
             "label": (ws + timedelta(days=i)).strftime("%b ") + str((ws + timedelta(days=i)).day)} for i in range(7)]
    regions = list(ALL_REGIONS)
    missing_area = sorted({o["client"] for o in dataset["open_shifts"] if UNKNOWN_REGION in o["regions"]})
    names = {c["id"]: c["name"] for c in dataset["caregivers"]}
    caregivers = []
    for cid in picked:
        shifts = [e for e in dataset["scheduled"] if e["caregiver_id"] == cid]
        shifts.sort(key=lambda e: (e["date"], e["start"] or 0))
        caregivers.append({"id": cid, "name": names.get(cid, cid), "shifts": shifts})
    return {"days": days, "regions": regions, "open_shifts": dataset["open_shifts"],
            "caregivers": caregivers, "plan": plan or {}, "missing_area": missing_area}


def build_review(dataset, picked, plan):
    """
    plan: {caregiver: {date: [ref, ...]}} from the Build screen (the order is the
    scheduler's). Returns the Review screen's data, with open shifts auto-timed.
    """
    open_by_id = {e["id"]: e for e in dataset["open_shifts"]}
    sched_by_id = {e["id"]: e for e in dataset["scheduled"]}
    ws = date.fromisoformat(dataset["week_start"])
    days = [(ws + timedelta(days=i)) for i in range(7)]
    names = {c["id"]: c["name"] for c in dataset["caregivers"]}
    out = []
    for name in picked:
        per_day = (plan or {}).get(name, {})
        day_cols = []
        for d in days:
            iso = d.isoformat()
            refs = per_day.get(iso)
            if refs is None:       # never touched: default to scheduled shifts in time order
                base = sorted((e for e in dataset["scheduled"] if e["caregiver_id"] == name and e["date"] == iso),
                              key=lambda e: e["start"] or 0)
                refs = [e["id"] for e in base]
            fit_in = []
            for r in refs:
                src = open_by_id.get(r) or sched_by_id.get(r)
                if src:
                    fit_in.append({"ref": r, "open": src["open"], "start": src["start"], "end": src["end"],
                                   "buffer": buffer_for(src.get("regions"))})
            fitted = fit_day(fit_in)
            items = []
            for it in fit_in:
                src = open_by_id.get(it["ref"]) or sched_by_id.get(it["ref"])
                t = fitted.get(it["ref"]) if src["open"] else (src["start"], src["end"])
                items.append({
                    "ref": it["ref"], "added": src["open"], "client": src["client"], "city": src["city"],
                    "visit": src.get("visit"), "visits_total": src.get("visits_total", 1),
                    "start": t[0] if t else None, "end": t[1] if t else None,
                    "auto_start": t[0] if t else None, "auto_end": t[1] if t else None,
                    "orig_start": src["start"], "orig_end": src["end"],
                    "priority": False,
                })
            day_cols.append({"date": iso, "items": items})
        out.append({"id": name, "name": names.get(name, name), "days": day_cols})
    return {
        "week_start": dataset["week_start"],
        "days": [{"date": d.isoformat(), "name": DAY_NAMES[i], "label": d.strftime("%b ") + str(d.day)}
                 for i, d in enumerate(days)],
        "caregivers": out,
    }


def week_range(week_start_iso):
    """'DEC 6 – DEC 12'"""
    ws = date.fromisoformat(week_start_iso)
    we = ws + timedelta(days=6)
    return f"{ws.strftime('%b').upper()} {ws.day} – {we.strftime('%b').upper()} {we.day}"


def week_title(week_start_iso):
    ws = date.fromisoformat(week_start_iso)
    we = ws + timedelta(days=6)
    return f"Week of {ws.strftime('%b')} {ws.day} – {we.strftime('%b')} {we.day}"


def item_status(item):
    """'priority' | 'added' | 'existing' for colouring."""
    if item["added"]:
        return "priority" if item.get("priority") else "added"
    return "existing"


def changed_time(item):
    return (not item["added"] and item["start"] is not None
            and (item["start"] != item["orig_start"] or item["end"] != item["orig_end"]))


def shift_hours(start, end):
    """Paid hours for one shift: its length, but never less than 1 hour."""
    if start is None or end is None or end <= start:
        return 0.0
    return max((end - start) / 60, 1.0)


def caregiver_hours(cg):
    """(total, original, additional, shifts missing a time). Original = scheduled shifts at their original times."""
    original = current = 0.0
    missing = 0
    for day in cg["days"]:
        for it in day["items"]:
            if it["added"]:
                if it["start"] is None:
                    missing += 1
                current += shift_hours(it["start"], it["end"])
            else:
                original += shift_hours(it["orig_start"], it["orig_end"])
                current += shift_hours(it["start"], it["end"])
    return current, original, current - original, missing


def fmt_hours(h):
    return f"{h:.2f}".rstrip("0").rstrip(".")


def hours_text(cg):
    total, original, additional, _ = caregiver_hours(cg)
    return f"Total: {fmt_hours(total)} hrs (Original {fmt_hours(original)} + Additional {fmt_hours(additional)})"


def visit_text(item):
    if item.get("visit"):
        return f"Visit {item['visit']} of {item['visits_total']}"
    return ""


# ==========================================
# PDF
# ==========================================

TEAL = (0x1D / 255, 0x50 / 255, 0x66 / 255)
GRAY_FILL = (0.89, 0.90, 0.91)
GRAY_TEXT = (0.15, 0.2, 0.23)
RED = (0x9B / 255, 0x1C / 255, 0x1C / 255)
MUTED = (0.42, 0.42, 0.42)


def schedule_pdf(review, caregiver_ids=None) -> bytes:
    """One landscape letter page per caregiver in `review` (all, or just caregiver_ids)."""
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    page_w, page_h = landscape(letter)
    c = canvas.Canvas(buf, pagesize=(page_w, page_h))
    for cg in review["caregivers"]:
        if caregiver_ids is not None and cg["id"] not in caregiver_ids:
            continue
        _draw_page(c, page_w, page_h, review, cg)
        c.showPage()
    c.save()
    return buf.getvalue()


def _tile_lines(item):
    """Text lines for one tile: [(text, bold, struck, muted)]."""
    lines = []
    if changed_time(item):
        lines.append((fmt_range(item["orig_start"], item["orig_end"]), False, True, True))
    lines.append((fmt_range(item["start"], item["end"]), True, False, False))
    lines.append((item["client"], False, False, False))
    if item["city"]:
        lines.append((item["city"], False, False, False))
    return lines


def _draw_page(c, pw, ph, review, cg):
    margin = 36
    top = ph - margin
    c.setFillColorRGB(*TEAL)
    c.setFont("Helvetica-Bold", 22)
    c.drawString(margin, top - 20, cg["name"])
    c.setFillColorRGB(*MUTED)
    c.setFont("Helvetica", 11)
    c.drawString(margin, top - 38, week_title(review["week_start"]))
    c.setFillColorRGB(*TEAL)
    c.setFont("Helvetica-Bold", 10)
    c.drawRightString(pw - margin, top - 20, "STONEBRIDGE HOME CARE SOLUTIONS")
    c.setFillColorRGB(*GRAY_TEXT)
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(pw - margin, top - 38, hours_text(cg))
    c.setStrokeColorRGB(*TEAL)
    c.setLineWidth(1.5)
    c.line(margin, top - 48, pw - margin, top - 48)

    legend_h = 30
    grid_top = top - 60
    grid_bottom = margin + legend_h
    gap = 5
    col_w = (pw - 2 * margin - 6 * gap) / 7
    head_h = 28
    avail = grid_top - grid_bottom - head_h - 6

    # shrink the type until the busiest day fits on the page
    from reportlab.pdfbase.pdfmetrics import stringWidth
    scale = 1.25
    while True:
        fs, pad = 8.5 * scale, 4.5 * scale
        lh = fs * 1.22
        worst, widest = 0, 0
        for day in cg["days"]:
            h = 0
            for it in day["items"]:
                lines = _tile_lines(it)
                h += len(lines) * lh + 2 * pad + 4
                for text, bold, _s, _m in lines:
                    widest = max(widest, stringWidth(text, "Helvetica-Bold" if bold else "Helvetica", fs))
            worst = max(worst, h)
        if (worst <= avail and widest <= col_w - 8) or scale < 0.45:
            break
        scale -= 0.05

    for i, (day, meta) in enumerate(zip(cg["days"], review["days"])):
        x = margin + i * (col_w + gap)
        c.setFillColorRGB(*TEAL)
        c.roundRect(x, grid_top - head_h, col_w, head_h, 2, stroke=0, fill=1)
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica-Bold", 10)
        c.drawCentredString(x + col_w / 2, grid_top - 12, meta["name"].upper())
        c.setFont("Helvetica", 8.5)
        c.drawCentredString(x + col_w / 2, grid_top - 23, meta["label"])
        y = grid_top - head_h - 6
        for it in sorted(day["items"], key=_sort_key):
            status = item_status(it)
            lines = _tile_lines(it)
            h = len(lines) * lh + 2 * pad
            if status == "existing":
                fill, ink = GRAY_FILL, GRAY_TEXT
            elif status == "priority":
                fill, ink = RED, (1, 1, 1)
            else:
                fill, ink = TEAL, (1, 1, 1)
            c.setFillColorRGB(*fill)
            c.roundRect(x, y - h, col_w, h, 2, stroke=0, fill=1)
            ty = y - pad - fs * 0.92
            for text, bold, struck, muted in lines:
                c.setFont("Helvetica-Bold" if bold else "Helvetica", fs)
                c.setFillColorRGB(*(MUTED if (muted and status == "existing") else ink))
                c.drawString(x + 4, ty, text)
                if struck:
                    w = c.stringWidth(text, "Helvetica", fs)
                    c.setStrokeColorRGB(*GRAY_TEXT)
                    c.setLineWidth(0.7)
                    c.line(x + 4, ty + fs * 0.3, x + 4 + w, ty + fs * 0.3)
                ty -= lh
            y -= h + 4

    # legend
    lx, ly = margin, margin + 6
    for label, fill in (("Scheduled shifts", GRAY_FILL), ("Added shifts", TEAL), ("High Priority", RED)):
        c.setFillColorRGB(*fill)
        c.roundRect(lx, ly, 14, 10, 2, stroke=0, fill=1)
        c.setFillColorRGB(*GRAY_TEXT)
        c.setFont("Helvetica", 9)
        c.drawString(lx + 19, ly + 1.5, label)
        lx += 19 + c.stringWidth(label, "Helvetica", 9) + 22
    c.setFillColorRGB(*MUTED)
    c.setFont("Helvetica-Oblique", 8)
    c.drawRightString(pw - margin, ly + 1.5, "Hours count a 1-hour minimum for each shift.")


def _sort_key(item):
    return (item["start"] if item["start"] is not None else 24 * 60)


def sorted_items(items):
    return sorted(items, key=_sort_key)


# ==========================================
# ON-SCREEN PREVIEW OF A SCHEDULE (matches the PDF)
# ==========================================

def schedule_html(review, cg) -> str:
    """The Send-tab view of one caregiver's week, as a block of HTML."""
    from html import escape
    cols = []
    for day, meta in zip(cg["days"], review["days"]):
        tiles = []
        for it in sorted_items(day["items"]):
            status = item_status(it)
            bg, ink, sub = {"existing": ("#E3E6E8", "#26323A", "#5F6B73"),
                            "added": ("#1D5066", "#FFFFFF", "#D3E4EC"),
                            "priority": ("#9B1C1C", "#FFFFFF", "#F3D3D3")}[status]
            was = ""
            if changed_time(it):
                was = (f'<div style="text-decoration:line-through;color:{sub};font-size:.8em">'
                       f'{escape(fmt_range(it["orig_start"], it["orig_end"]))}</div>')
            tiles.append(
                f'<div style="background:{bg};color:{ink};border-radius:3px;padding:6px 8px;margin-bottom:6px;line-height:1.3">'
                f'{was}<div style="font-weight:700">{escape(fmt_range(it["start"], it["end"]))}</div>'
                f'<div>{escape(it["client"])}</div><div style="color:{sub};font-size:.88em">{escape(it["city"] or "")}</div></div>')
        cols.append(
            '<div style="min-width:0"><div style="background:#1D5066;color:#fff;border-radius:3px;text-align:center;'
            f'padding:5px 0;margin-bottom:6px;font-weight:700;letter-spacing:.05em">{escape(meta["name"]).upper()}'
            f'<div style="font-weight:400;font-size:.85em;letter-spacing:0">{escape(meta["label"])}</div></div>{"".join(tiles)}</div>')
    legend = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:6px;margin-right:20px">'
        f'<span style="width:14px;height:10px;border-radius:2px;background:{c};display:inline-block"></span>{t}</span>'
        for t, c in (("Scheduled shifts", "#E3E6E8"), ("Added shifts", "#1D5066"), ("High Priority", "#9B1C1C")))
    return (
        '<div style="background:#fff;border:1px solid #D9DEE2;border-radius:4px;padding:18px 20px">'
        '<div style="display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid #1D5066;padding-bottom:8px;margin-bottom:12px">'
        f'<div><div style="font-size:1.5rem;font-weight:700;color:#1D5066">{escape(cg["name"])}</div>'
        f'<div style="color:#6B6B6B">{escape(week_title(review["week_start"]))}</div></div>'
        '<div style="text-align:right"><div style="font-weight:700;color:#1D5066;letter-spacing:.06em;font-size:.8rem">STONEBRIDGE HOME CARE SOLUTIONS</div>'
        f'<div style="font-weight:700;margin-top:4px">{escape(hours_text(cg))}</div></div></div>'
        f'<div style="display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px">{"".join(cols)}</div>'
        f'<div style="margin-top:12px;font-size:.88rem;color:#26323A;display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px">'
        f'<div>{legend}</div><div style="color:#6B6B6B;font-style:italic;font-size:.82rem">Hours count a 1-hour minimum for each shift.</div></div></div>')
