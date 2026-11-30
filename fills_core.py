"""
fills_core.py - the engine behind Stonebridge Fills Maker.

Logs into WellSky, reads the live weekly schedule, matches clients to regions
using the client list, and builds one printable Excel calendar per region.
Everything is done in memory (no files are written to disk).
"""

import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# ==========================================
# CONFIG
# ==========================================

WEEKLY_URL = "https://stonebridgesouth.clearcareonline.com/dashboard/live/weekly/"

# Week choices shown in the app -> the ?weeks= value WellSky expects
WEEK_OPTIONS = {
    "Current week": 0,
    "Next week": 1,
    "Two weeks out": 2,
}
DEFAULT_WEEK = "Next week"

# How patient the app is when WellSky is slow or briefly unavailable.
REQUEST_TIMEOUT = (15, 120)       # (connect, read) seconds allowed for ONE attempt
TOTAL_PATIENCE_SECONDS = 600      # keep retrying for up to this long (10 minutes), then report a problem
RETRY_PAUSE_START = 3             # seconds before the first retry...
RETRY_PAUSE_MAX = 30              # ...doubling each time, up to this many seconds
RETRY_STATUS_CODES = (429, 500, 502, 503, 504)   # WellSky "busy, try again" responses

# Event classes that count as "needs coverage"
SHIFT_CLASSES = ("OPEN_SHIFT", "CANCELLED_BY_OFFICE")

# Keyed by the label shown in the app
REGIONS = {
    "Weber/Davis/Logan": {
        "title": "Weber/Davis/Logan Fills",
        "tags": ["Weber/Davis Counties", "Cache/Box Elder Counties"],
        "filename": "Weber-Davis-Logan Fills.xlsx",
    },
    "Salt Lake County": {
        "title": "Salt Lake County Fills",
        "tags": ["Salt Lake County"],
        "filename": "Salt Lake County Fills.xlsx",
    },
    "Utah County": {
        "title": "Utah County Fills",
        "tags": ["Utah County"],
        "filename": "Utah County Fills.xlsx",
    },
}

DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
MIN_GRID_ROWS = 6
REQUIRED_CLIENT_COLUMNS = ["Last Name", "First Name", "City", "Tags"]


class FillsError(Exception):
    """A problem the user can understand and act on."""


class Waiter:
    """
    Sends requests to WellSky and keeps trying when WellSky is slow or briefly
    unavailable, until it works or TOTAL_PATIENCE_SECONDS has passed (one shared
    clock for the whole run). Problems that retrying can't fix (wrong password,
    a rejected security token, page not found) are handed straight back.

    progress: optional function that receives short status messages for the screen.
    """

    def __init__(self, progress=None):
        self.progress = progress
        self.deadline = time.monotonic() + TOTAL_PATIENCE_SECONDS

    def say(self, message: str):
        if self.progress:
            try:
                self.progress(message)
            except Exception:
                pass            # a display problem must never break the run

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    def send(self, session, method: str, url: str, **kwargs):
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = session.request(method, url, **kwargs)
                if resp.status_code not in RETRY_STATUS_CODES:
                    return resp
                problem = f"WellSky is busy (HTTP {resp.status_code})"
            except requests.Timeout:
                problem = "WellSky is slow to respond"
            except (requests.ConnectionError, requests.exceptions.ChunkedEncodingError):
                problem = "The connection to WellSky dropped"

            pause = min(RETRY_PAUSE_MAX, RETRY_PAUSE_START * 2 ** (attempt - 1))
            if time.monotonic() + pause >= self.deadline:
                raise FillsError(
                    f"{problem}, and it still hasn't worked after "
                    f"{TOTAL_PATIENCE_SECONDS // 60} minutes of trying. "
                    "Please try again in a few minutes."
                )
            self.say(f"{problem}. Trying again in {pause:g} seconds (attempt {attempt + 1})...")
            time.sleep(pause)


# ==========================================
# HELPERS
# ==========================================

def ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def short_name(last: str, first: str) -> str:
    """'Smith', 'Jane' -> 'Jane S.'"""
    return f"{first} {last[0]}." if last else first


def get_regions(tags: str, selected: list[str]) -> list[str]:
    return [
        name
        for name in selected
        if any(phrase in tags for phrase in REGIONS[name]["tags"])
    ]


# ==========================================
# WELLSKY LOGIN + FETCH
# ==========================================

def looks_like_schedule(resp) -> bool:
    return "sched_row" in resp.text and "login" not in resp.url.lower()


def _login_form_submit(session, resp, username: str, password: str, waiter):
    """Fill in and submit the login form found in resp; returns nothing."""
    soup = BeautifulSoup(resp.text, "html.parser")
    pw_input = soup.find("input", {"type": "password"})
    form = pw_input.find_parent("form") if pw_input else None
    if not form:
        raise FillsError("Couldn't find the WellSky login form.")

    data = {}
    for inp in form.find_all(["input", "select", "textarea"]):
        name = inp.get("name")
        itype = (inp.get("type") or "").lower()
        if not name or itype in ("submit", "button", "image", "file"):
            continue
        if itype in ("checkbox", "radio") and not inp.has_attr("checked"):
            continue
        data[name] = inp.get("value", "")

    user_input = None
    for inp in form.find_all("input"):
        if inp is pw_input:
            break
        if (inp.get("type") or "text").lower() in ("text", "email") and inp.get("name"):
            user_input = inp
    if user_input is None:
        raise FillsError("Couldn't find the username field on the WellSky login form.")

    data[user_input["name"]] = username
    data[pw_input["name"]] = password

    action = urljoin(resp.url, form.get("action") or resp.url)
    if (form.get("method") or "post").lower() == "get":
        waiter.send(session, "GET", action, params=data)
    else:
        waiter.send(session, "POST", action, data=data)


def login_and_fetch_weekly(username: str, password: str, weeks: int = 1, waiter=None, url: str = None):
    """
    Log into WellSky the way a browser would and return
    (logged-in requests.Session, weekly schedule HTML).
    weeks: 0 = current week, 1 = next week, 2 = two weeks out.
    """
    waiter = waiter or Waiter()
    url = url or WEEKLY_URL
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0 (StonebridgeFillsMaker)"

    waiter.say("Logging into WellSky...")
    try:
        resp = waiter.send(session, "GET", url, params={"weeks": weeks})
        resp.raise_for_status()
        if not looks_like_schedule(resp):
            _login_form_submit(session, resp, username, password, waiter)
            waiter.say("Fetching the schedule...")
            resp = waiter.send(session, "GET", url, params={"weeks": weeks})
            resp.raise_for_status()
    except requests.RequestException as e:
        raise FillsError(f"Couldn't reach WellSky: {e}") from e

    if not looks_like_schedule(resp):
        raise FillsError(
            "Logged into WellSky, but didn't get the schedule back. "
            "The WellSky login saved in the app may be wrong or expired."
        )
    return session, resp.text


# ==========================================
# CLIENT DETAILS FROM EACH CLIENT'S WELLSKY PROFILE
# ==========================================
# Much faster and more reliable than the Client Cities report: only the clients
# with open shifts are looked up, a few at a time, and remembered for half a day.

PROFILE_CACHE_SECONDS = 12 * 60 * 60
PROFILE_WORKERS = 6
_PROFILE_CACHE = {}          # client id -> (fetched at, {"city", "tags"})


def parse_profile(html: str) -> dict:
    """A client's profile page -> {"city": "Provo", "tags": "HHA, Medicaid, UC2, Utah County"}."""
    soup = BeautifulSoup(html, "html.parser")
    tags_el, city_el = soup.find(id="profile-tags"), soup.find(id="profile-city")
    tags = re.sub(r"\s+", " ", tags_el.get_text(" ", strip=True)) if tags_el else ""
    tags = re.sub(r"^\s*Tags:\s*", "", tags)
    city = re.sub(r"\s+", " ", city_el.get_text(" ", strip=True)).split(",")[0].strip() if city_el else ""
    return {"city": city, "tags": tags}


def fetch_profile(session, client_id: str, waiter) -> dict:
    cached = _PROFILE_CACHE.get(client_id)
    if cached and time.time() - cached[0] < PROFILE_CACHE_SECONDS:
        return cached[1]
    try:
        resp = waiter.send(session, "GET", f"{BASE_URL}/clients/{client_id}/")
    except requests.RequestException as e:
        raise FillsError(f"Couldn't reach WellSky: {e}") from e
    if "login" in resp.url.lower():
        raise FillsError("WellSky logged the app out while it was reading client profiles. Please try again.")
    profile = parse_profile(resp.text) if resp.status_code == 200 else {"city": "", "tags": ""}
    _PROFILE_CACHE[client_id] = (time.time(), profile)
    return profile


def fetch_profiles(session, client_ids, waiter) -> dict:
    """{client id: {"city", "tags"}} for every id, a few at a time."""
    ids = sorted(set(client_ids))
    out, done = {}, 0

    def one(cid):
        w = Waiter()                 # its own helper, on the same overall clock
        w.deadline = waiter.deadline
        return cid, fetch_profile(session, cid, w)

    waiter.say(f"Reading {len(ids)} client profiles...")
    with ThreadPoolExecutor(max_workers=PROFILE_WORKERS) as pool:
        for fut in as_completed([pool.submit(one, cid) for cid in ids]):
            cid, prof = fut.result()
            out[cid] = prof
            done += 1
            if done % 10 == 0 and done < len(ids):
                waiter.say(f"Read {done} of {len(ids)} client profiles...")
    return out


def client_lookup_from_profiles(session, html: str, waiter) -> dict:
    """
    {(last, first): {"city", "tags"}} for every client on the weekly page who has
    an open shift, read from each client's own profile.
    """
    soup = BeautifulSoup(html, "html.parser")
    wanted = {}                      # (last, first) lowercase -> client id
    for row in soup.find_all("tr", class_="sched_row"):
        if not row.find("div", class_=has_shift_class):
            continue
        person = row.find("div", class_="person-name")
        a_tag = person.find("a") if person else None
        if not a_tag or "," not in a_tag.get_text():
            continue
        last, first = (x.strip() for x in a_tag.get_text(strip=True).split(",", 1))
        cid = row.get("data-client-id") or ""
        if not cid:
            m = re.search(r"/clients/(\d+)", a_tag.get("href", "") or "")
            cid = m.group(1) if m else ""
        if cid.isdigit():
            wanted[(last.lower(), first.lower())] = cid

    profiles = fetch_profiles(session, wanted.values(), waiter)
    return {name: profiles[cid] for name, cid in wanted.items() if profiles.get(cid, {}).get("tags") or profiles.get(cid, {}).get("city")}


# ==========================================
# CLIENT LIST FROM WELLSKY (the "Client Cities" report)
# ==========================================

BASE_URL = "https://stonebridgesouth.clearcareonline.com"
CLIENT_REPORT_PAGE = BASE_URL + "/reports/custom/extreme/#/saved/clients/202119"
CLIENT_REPORT_POLL_SECONDS = 2

# Exactly what WellSky's "Run Report" button sends for the Client Cities report
CLIENT_REPORT_PAYLOAD = {
    "id": "clients",
    "report_name": "Client Cities",
    "group_by": None,
    "filters": [{
        "key": "patient__deactivated",
        "type": "BooleanField",
        "operator": "is",
        "inclusion": "include",
        "input": "False",
        "allow_delete": True,
    }],
    "fields": ["last_name", "first_name", "city", "patient__profile__tags__id"],
}


CSRF_COOKIE_NAMES = ("cc_csrftokenator", "csrftoken")  # WellSky's is the first


def _csrf_token(session) -> str:
    cookies = list(session.cookies)
    for name in CSRF_COOKIE_NAMES:
        for cookie in cookies:
            if cookie.name == name:
                return cookie.value
    for cookie in cookies:          # last resort: anything that looks like a CSRF cookie
        if "csrf" in cookie.name.lower():
            return cookie.value
    return ""


def _find_csrf_token(session, waiter) -> str:
    """CSRF token from the session cookie, else from the report page itself."""
    token = _csrf_token(session)
    if token:
        return token
    try:
        page = waiter.send(session, "GET", CLIENT_REPORT_PAGE.split("#")[0])
    except requests.RequestException:
        return ""
    token = _csrf_token(session)
    if token:
        return token
    m = (re.search(r'name=["\']csrfmiddlewaretoken["\'][^>]*value=["\']([^"\']+)', page.text)
         or re.search(r'name=["\']csrf-token["\'][^>]*content=["\']([^"\']+)', page.text))
    return m.group(1) if m else ""


def fetch_client_lookup(session, waiter=None) -> dict:
    """
    Run the Client Cities report in WellSky (start it, wait for it to finish,
    download the rows) and return {(last, first): {city, tags}}.
    """
    waiter = waiter or Waiter()
    headers = {
        "Origin": BASE_URL,
        "Referer": CLIENT_REPORT_PAGE.split("#")[0],
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
    }
    csrf = _find_csrf_token(session, waiter)
    if csrf:
        headers["X-CSRFToken"] = csrf

    waiter.say("Starting the client report in WellSky...")
    try:
        resp = waiter.send(
            session, "POST", f"{BASE_URL}/api/reports/generate/clients",
            json=CLIENT_REPORT_PAYLOAD, headers=headers,
        )
        if resp.status_code >= 400:
            snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", resp.text)).strip()[:300]
            raise FillsError(
                f"WellSky wouldn't start the client report (HTTP {resp.status_code}). "
                f"WellSky said: {snippet or '(no message)'} "
                f"[security token sent: {'yes' if csrf else 'no'}; "
                f"cookies in session: {sorted(c.name for c in session.cookies)}]"
            )
        report_id = resp.json()["id"]

        waiter.say("Waiting for WellSky to finish the client report...")
        body = None
        polls = 0
        while True:
            polls += 1
            r = waiter.send(session, "GET", f"{BASE_URL}/api/reports/data/{report_id}",
                            headers=headers)
            if r.status_code == 200:
                body = r.json()
                status = body.get("status")
                if status == 2:
                    break
                if status not in (1, None):
                    raise FillsError(f"WellSky's client report ended with status {status}.")
            elif r.status_code != 404:
                raise FillsError(f"WellSky returned HTTP {r.status_code} while fetching the client report.")
            if waiter.expired():
                raise FillsError(
                    f"WellSky's client report still wasn't finished after "
                    f"{TOTAL_PATIENCE_SECONDS // 60} minutes. Please try again in a few minutes."
                )
            if polls % 15 == 0:
                waiter.say("Still waiting for the client report...")
            time.sleep(CLIENT_REPORT_POLL_SECONDS)
    except requests.RequestException as e:
        raise FillsError(f"Couldn't reach WellSky: {e}") from e
    except (ValueError, KeyError) as e:
        raise FillsError("WellSky sent back something unexpected for the client report.") from e

    rows = body.get("data")
    try:
        if isinstance(rows, str):
            rows = json.loads(rows)
        lookup = {}
        for row in rows:
            key = (
                str(row.get("last_name") or "").strip().lower(),
                str(row.get("first_name") or "").strip().lower(),
            )
            lookup[key] = {
                "city": str(row.get("city") or "").strip(),
                "tags": str(row.get("patient__profile__tags__id") or "").strip(),
            }
    except (ValueError, TypeError, AttributeError) as e:
        raise FillsError("Couldn't read the client report data from WellSky.") from e

    if not lookup:
        raise FillsError("WellSky's client report came back empty.")
    return lookup


# ==========================================
# CLIENT LIST
# ==========================================

def build_client_lookup(client_file) -> dict:
    """client_file: a path or file-like object. -> {(last, first): {city, tags}}"""
    try:
        df = pd.read_excel(client_file).fillna("")
    except Exception as e:
        raise FillsError(f"Couldn't read the client file as an Excel sheet: {e}") from e

    missing = [c for c in REQUIRED_CLIENT_COLUMNS if c not in df.columns]
    if missing:
        raise FillsError(
            "The client file is missing these columns: " + ", ".join(missing)
            + ". Make sure it's the right report."
        )

    lookup = {}
    for _, row in df.iterrows():
        key = (
            str(row["Last Name"]).strip().lower(),
            str(row["First Name"]).strip().lower(),
        )
        lookup[key] = {
            "city": str(row["City"]).strip(),
            "tags": str(row["Tags"]).strip(),
        }
    return lookup


# ==========================================
# PARSING
# ==========================================

def has_shift_class(css_classes) -> bool:
    return bool(css_classes) and any(c in css_classes for c in SHIFT_CLASSES)


def extract_shifts(html: str, client_lookup: dict, selected: list[str]):
    """Returns (shifts, sorted list of schedule clients missing from the client file)."""
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.find_all("tr", class_="sched_row")
    if not rows:
        raise FillsError("No client rows found on the schedule page.")

    shifts = []
    unmatched = set()

    for row in rows:
        person_div = row.find("div", class_="person-name")
        a_tag = person_div.find("a") if person_div else None
        if not a_tag:
            continue

        client_text = a_tag.get_text(strip=True)
        if "," not in client_text:
            continue
        last, first = (x.strip() for x in client_text.split(",", 1))

        info = client_lookup.get((last.lower(), first.lower()))
        if not info:
            # Only worth flagging if the client actually has a shift needing coverage
            if row.find("div", class_=has_shift_class):
                unmatched.add(client_text)
            continue

        regions = get_regions(info["tags"], selected)
        if not regions:
            continue

        for event in row.find_all("div", class_=has_shift_class):
            start = event.get("data-start")
            if not start:
                continue
            try:
                dt = datetime.strptime(start[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue

            time_span = event.find("span", class_="time")
            time_text = time_span.get_text(strip=True) if time_span else ""

            for region in regions:
                shifts.append({
                    "region": region,
                    "datetime": dt,
                    "day": dt.strftime("%A"),
                    "client": short_name(last, first),
                    "city": info["city"],
                    "time": time_text,
                })

    return shifts, sorted(unmatched)


# ==========================================
# WORKBOOKS
# ==========================================

def build_headers(shifts: list[dict]) -> list[str]:
    """One header per weekday, Sunday..Saturday, so columns always line up."""
    if not shifts:
        return list(DAYS)
    earliest = min(s["datetime"] for s in shifts).date()
    sunday = earliest - timedelta(days=(earliest.weekday() + 1) % 7)
    headers = []
    for i, day in enumerate(DAYS):
        d = sunday + timedelta(days=i)
        headers.append(f"{day}\n{d.strftime('%b')}. {ordinal(d.day)}")
    return headers


def build_workbook_bytes(region: str, shifts: list[dict], headers: list[str]) -> bytes:
    day_data = {d: [] for d in DAYS}
    for s in shifts:
        if s["region"] == region:
            day_data[s["day"]].append(s)
    for items in day_data.values():
        items.sort(key=lambda x: x["datetime"])

    grid_rows = max(MIN_GRID_ROWS, max(len(v) for v in day_data.values()))

    wb = Workbook()
    ws = wb.active
    ws.title = "Open Shifts"
    ws.oddHeader.center.text = f"&B&16{REGIONS[region]['title']}"

    thin = Side(border_style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    header_fill = PatternFill(fill_type="solid", fgColor="D9D9D9")

    for col, text in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=text)
        cell.font = Font(bold=True, size=14)
        cell.alignment = center
        cell.fill = header_fill
        cell.border = border
    ws.row_dimensions[1].height = 65

    for col, day in enumerate(DAYS, start=1):
        for i in range(grid_rows):
            row_num = i + 2
            cell = ws.cell(row=row_num, column=col)
            cell.alignment = center
            cell.font = Font(size=12)
            cell.border = border
            if i < len(day_data[day]):
                s = day_data[day][i]
                cell.value = f"{s['client']}\n{s['city']}\n{s['time']}"
            ws.row_dimensions[row_num].height = 85

    for col in range(1, len(DAYS) + 1):
        ws.column_dimensions[get_column_letter(col)].width = 24

    ws.freeze_panes = "A2"
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = "1:1"
    ws.print_options.horizontalCentered = True

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ==========================================
# ONE CALL FOR THE APP
# ==========================================

def make_fills(selected: list[str], wellsky_username: str, wellsky_password: str,
               client_file=None, weeks: int = 1, progress=None) -> dict:
    """
    Returns {
        "files": {region_label: (filename, xlsx_bytes)},
        "counts": {region_label: number_of_open_shifts},
        "unmatched": [clients on the schedule but not in the client list],
    }
    Each client's city and area tags come from their WellSky profile, unless a
    Clients.xlsx file is supplied as a manual override.

    If WellSky is slow or briefly unavailable, requests are retried for up to
    TOTAL_PATIENCE_SECONDS. progress: optional function that receives short
    status messages while that happens.
    """
    waiter = Waiter(progress)
    session, html = login_and_fetch_weekly(wellsky_username, wellsky_password, weeks, waiter)
    if client_file is not None:
        lookup = build_client_lookup(client_file)
    else:
        lookup = client_lookup_from_profiles(session, html, waiter)
        if not lookup and "data-client-id" in html and "OPEN_SHIFT" in html:
            # profiles gave nothing back (WellSky's page layout may have changed): use the slower report instead
            waiter.say("Couldn't read the client profiles. Using WellSky's client report instead...")
            lookup = fetch_client_lookup(session, waiter)

    waiter.say("Building the spreadsheets...")
    shifts, unmatched = extract_shifts(html, lookup, selected)
    headers = build_headers(shifts)

    files, counts = {}, {}
    for region in selected:
        files[region] = (
            REGIONS[region]["filename"],
            build_workbook_bytes(region, shifts, headers),
        )
        counts[region] = sum(1 for s in shifts if s["region"] == region)

    return {"files": files, "counts": counts, "unmatched": unmatched}
