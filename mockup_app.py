"""
Stonebridge MockUp - Streamlit app.

Run locally:   streamlit run mockup_app.py
Streamlit Cloud: create a second app from the same repo with this as the main file.
Uses the same secrets as the Fills Maker (APP_PASSWORD, WELLSKY_USERNAME, WELLSKY_PASSWORD).
"""

import base64
import hmac
import logging
import traceback
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

import fills_core as core
import mockup_core as mc

log = logging.getLogger(__name__)

APP_TITLE = "MockUp"
HERE = Path(__file__).parent
ICON_PATH = HERE / "favicon.png"
LOGO_PATH = HERE / "stonebridge-logo.png"


def load_icon():
    try:
        from PIL import Image
        return Image.open(ICON_PATH)
    except Exception:
        return None


st.set_page_config(page_title=APP_TITLE, page_icon=load_icon() or "📅", layout="wide")

try:
    APP_PASSWORD = st.secrets["APP_PASSWORD"]
    WELLSKY_USERNAME = st.secrets["WELLSKY_USERNAME"]
    WELLSKY_PASSWORD = st.secrets["WELLSKY_PASSWORD"]
except (KeyError, FileNotFoundError):
    st.error("This app isn't configured yet: APP_PASSWORD, WELLSKY_USERNAME and "
             "WELLSKY_PASSWORD need to be set in the app's secrets.")
    st.stop()

# the Build / Review screens live in ./mockup_board/index.html
board = components.declare_component("mockup_board", path=str(HERE / "mockup_board"))

# ==========================================
# STYLE
# ==========================================
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Source+Sans+3:wght@400;500;600;700&display=swap');
    #MainMenu, footer {visibility: hidden;}
    /* Streamlit's own top bar is 3.75rem tall and sits on top of the page, so the content starts just below it */
    .block-container {max-width: 1500px; padding-top: 4rem; padding-bottom: 0.75rem;}

    .sb-left {display:flex; align-items:center; gap:20px;}
    .sb-logo {height:56px; width:auto;}
    .sb-left h1 {font-family:'Source Sans 3','Source Sans Pro',sans-serif; font-weight:500; font-size:2.1rem;
                 letter-spacing:0; color:#1D5066; padding:0; margin:0; line-height:1;}
    .sb-sub {font-size:0.72rem; font-weight:400; letter-spacing:0.04em; color:#6B7780; margin-top:3px;}
    .sb-steps {display:flex; gap:6px; justify-content:flex-end; font-size:0.78rem; font-weight:600;
               letter-spacing:0.08em; text-transform:uppercase; white-space:nowrap;}
    .sb-steps span {padding:6px 12px; border:1px solid #D9DEE2; border-radius:3px; background:#fff; color:#6B7780;}
    .sb-steps span.on {background:#1D5066; border-color:#1D5066; color:#fff;}
    .sb-steps span.done {color:#1D5066; border-color:#1D5066;}
    .sb-rule {border-bottom:1px solid #D9DEE2; margin:0.6rem 0 0.9rem;}
    .block-container .stButton > button {padding:0.4rem 1rem;}

    /* caregiver chips in Stonebridge teal */
    [data-baseweb="tag"], div[data-testid="stMultiSelect"] [data-baseweb="tag"] {
        background-color:#1D5066 !important; background:#1D5066 !important; color:#fff !important; border-radius:3px;}
    [data-baseweb="tag"] *, div[data-testid="stMultiSelect"] [data-baseweb="tag"] * {
        color:#fff !important; fill:#fff !important; background-color:transparent !important;}

    h3 {font-size:0.8rem !important; font-weight:600 !important; letter-spacing:0.16em; text-transform:uppercase;
        color:#6B6B6B !important; padding-bottom:0.4rem !important;}
    div[data-testid="stVerticalBlockBorderWrapper"] {background:#fff; border:1px solid #D9DEE2 !important;
        border-radius:4px; box-shadow:0 1px 2px rgba(29,80,102,0.05);}
    div[data-baseweb="select"] > div, div[data-baseweb="input"] > div {border-radius:3px; border-color:#C9D0D5; background:#fff;}
    .stButton > button, .stDownloadButton > button {border-radius:3px; font-weight:500; letter-spacing:0.04em;
        padding:0.55rem 1.5rem; border:1px solid #1D5066; background:#fff; color:#1D5066; transition:all .15s ease;}
    .stButton > button:hover, .stDownloadButton > button:hover {background:#F1F5F7; border-color:#1D5066; color:#1D5066;}
    .stButton > button[kind="primary"] {background:#1D5066; color:#fff;}
    .stButton > button[kind="primary"]:hover {background:#163E50; color:#fff;}
    div[data-testid="stExpander"], div[data-testid="stStatus"] {border:1px solid #D9DEE2; border-radius:4px; background:#fff;}
    div[data-testid="stAlert"] {border-radius:4px;}
    iframe {border:0;}
    </style>
    """,
    unsafe_allow_html=True,
)

STEPS = [("select", "1 · Select"), ("build", "2 · Build"), ("review", "3 · Review"), ("send", "4 · Send")]


def brand_html():
    try:
        b64 = base64.b64encode(LOGO_PATH.read_bytes()).decode()
        logo = f'<img class="sb-logo" src="data:image/png;base64,{b64}" alt="Stonebridge Home Care Solutions">'
    except OSError:
        logo = ""
    return f'<div class="sb-left">{logo}<div><h1>{APP_TITLE}</h1><div class="sb-sub">an OpenShift tool</div></div></div>'


def steps_html(step):
    order = [k for k, _ in STEPS]
    chips = ""
    for k, label in STEPS:
        cls = "on" if k == step else ("done" if order.index(k) < order.index(step) else "")
        chips += f'<span class="{cls}">{label}</span>'
    return f'<div class="sb-steps">{chips}</div>'


def render_header(step, can_next=True):
    """Logo, the four steps, and Back / READY, which stay in the same spot on every step."""
    c1, c2, c3, c4 = st.columns([3.3, 3.9, 1, 1.3], vertical_alignment="center")
    c1.markdown(brand_html(), unsafe_allow_html=True)
    c2.markdown(steps_html(step), unsafe_allow_html=True)
    back = c3.button("Back", key="hdr_back", disabled=(step == "select"), use_container_width=True)
    nxt = c4.button("START OVER" if step == "send" else "READY", key="hdr_next", type="primary",
                    disabled=not can_next, use_container_width=True)
    st.markdown('<div class="sb-rule"></div>', unsafe_allow_html=True)
    return back, nxt


# ==========================================
# PASSWORD GATE
# ==========================================

def check_password():
    entered = st.session_state.get("password_input", "")
    ok = hmac.compare_digest(entered.encode(), APP_PASSWORD.encode())
    st.session_state["authed"] = ok
    st.session_state["password_wrong"] = not ok
    st.session_state["password_input"] = ""


if not st.session_state.get("authed"):
    st.markdown(brand_html(), unsafe_allow_html=True)
    st.markdown('<div class="sb-rule"></div>', unsafe_allow_html=True)
    left, _ = st.columns([1, 2])
    with left:
        st.text_input("Password", type="password", key="password_input", on_change=check_password)
        if st.session_state.get("password_wrong"):
            st.error("Incorrect password.")
    st.stop()

# ==========================================
# STATE
# ==========================================
ss = st.session_state
ss.setdefault("step", "select")
ss.setdefault("sid", 0)


NEXT_WEEK = core.WEEK_OPTIONS["Next week"]


def go(step):
    ss["step"] = step
    ss["sid"] += 1          # tells the board to start fresh with its new data


def reset_all():
    for k in ("dataset", "picked_ms", "plan", "review", "weeks", "load_error", "os_job", "review_memory"):
        ss.pop(k, None)
    go("select")


def board_value(kind):
    """The board's latest arrangement (it lives in the browser and is sent back on every change)."""
    return ss.get(f"board_{kind}_{ss['sid']}")


step = ss["step"]
can_next = (bool(ss.get("picked_ms")) and "dataset" in ss) if step == "select" else True
back_clicked, next_clicked = render_header(step, can_next)


# ==========================================
# 1 · SELECT
# ==========================================
def show_error(e, what):
    if isinstance(e, core.FillsError):
        st.error(str(e))
    else:
        log.exception("%s failed", what)
        st.error(f"Something went wrong {what}. Please try again.")
        with st.expander("Technical details (send these to your manager)"):
            st.code(f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}")


def load_caregivers_now():
    status = st.status("Loading caregivers from WellSky...", expanded=True)
    try:
        ss["dataset"] = mc.load_caregivers(WELLSKY_USERNAME, WELLSKY_PASSWORD, NEXT_WEEK, progress=status.write)
        ss["weeks"] = NEXT_WEEK
        ss.pop("picked_ms", None)
        ss.pop("load_error", None)
        status.update(label="Caregivers loaded", state="complete", expanded=False)
        return True
    except Exception as e:
        status.update(label="Couldn't finish", state="error", expanded=False)
        ss["load_error"] = str(e) if isinstance(e, core.FillsError) else "Something went wrong loading the caregivers."
        show_error(e, "loading the caregivers")
        return False


def ensure_open_shifts_job():
    """Start fetching open shifts right away (in the background) if we haven't."""
    if ss.get("os_job") is None:
        ss["os_job"] = mc.OpenShiftsJob(WELLSKY_USERNAME, WELLSKY_PASSWORD, NEXT_WEEK)
    return ss["os_job"]


def open_shifts_caption():
    job = ss.get("os_job")
    if job is None:
        return
    if job.status == "done":
        st.caption("Open shifts are ready.")
    elif job.status == "error":
        st.caption("Open shifts couldn't be loaded yet; READY will try again.")
    else:
        st.caption(f"Loading open shifts in the background: {job.last_message()}")


_live_caption = open_shifts_caption
if hasattr(st, "fragment"):
    try:
        _live_caption = st.fragment(run_every=2)(open_shifts_caption)
    except TypeError:
        _live_caption = open_shifts_caption


def finish_open_shifts(dataset):
    """Use the background job's result, waiting for it (with status) if it isn't done. True when ready."""
    import time
    job = ensure_open_shifts_job()
    status = None
    if not job.finished:
        status = st.status("Finishing loading open shifts and client details...", expanded=True)
        shown = None
        while not job.finished:
            msg = job.last_message()
            if msg != shown:
                status.write(msg)
                shown = msg
            time.sleep(1)
    if job.status == "done":
        dataset.update(job.result)
        if status:
            status.update(label="Open shifts loaded", state="complete", expanded=False)
        return True
    ss.pop("os_job", None)                     # so the next READY starts a fresh attempt
    if status:
        status.update(label="Couldn't finish", state="error", expanded=False)
    show_error(job.error, "loading the open shifts")
    return False


def select_step(next_clicked):
    ensure_open_shifts_job()          # starts at once, alongside the caregiver load
    if "dataset" not in ss:
        if ss.get("load_error"):
            st.error(ss["load_error"])
            if st.button("Try again"):
                ss.pop("load_error", None)
                st.rerun()
        elif load_caregivers_now():
            st.rerun()
        st.stop()

    dataset = ss["dataset"]
    names = {c["id"]: c["name"] for c in dataset["caregivers"]}
    with st.container(border=True):
        st.subheader("Caregivers")
        st.multiselect(
            "Caregivers", options=list(names), key="picked_ms",
            format_func=lambda cid: names[cid], placeholder="Search for a caregiver…",
            label_visibility="collapsed",
            help="Type to search. Pick as many caregivers as you want to build schedules for.",
        )
        st.caption(f"{len(names)} caregivers for the week of {mc.week_range(dataset['week_start'])}.")
        _live_caption()
        if next_clicked:
            ss["picked"] = list(ss.get("picked_ms", []))
            mc.load_schedules_for(dataset, ss["picked"])          # only the chosen caregivers' schedules
            if "open_shifts" not in dataset and not finish_open_shifts(dataset):
                return
            go("build")
            st.rerun()

    # tucked away in the bottom-right corner, well clear of the READY button
    st.markdown("<div style='height:42vh'></div>", unsafe_allow_html=True)
    _, corner = st.columns([5, 1])
    with corner:
        if st.button("Reload caregivers", key="reload", type="tertiary", help="Fetch the caregiver list from WellSky again"):
            ss.pop("dataset", None)
            st.rerun()


# ==========================================
# 2 · BUILD
# ==========================================
def build_step(back_clicked, next_clicked):
    dataset, picked = ss["dataset"], ss["picked"]
    value = board_value("build")
    if back_clicked or next_clicked:
        if value and value.get("plan"):
            ss["plan"] = value["plan"]
        if back_clicked:
            go("select")
        else:
            ss["review"] = apply_memory(mc.build_review(dataset, picked, ss.get("plan")))
            go("review")
        st.rerun()
    board(mode="build", data=mc.board_data(dataset, picked, ss.get("plan")), session=f"b{ss['sid']}",
          key=f"board_build_{ss['sid']}", default=None)


# ==========================================
# 3 · REVIEW
# ==========================================
def apply_memory(review):
    """Put back the time and priority edits made on an earlier visit to Review (for shifts that are still scheduled)."""
    memory = ss.get("review_memory") or {}
    for cg in review["caregivers"]:
        for day in cg["days"]:
            for it in day["items"]:
                m = memory.get((cg["id"], day["date"], it["ref"]))
                if m:
                    it["start"], it["end"], it["priority"] = m["start"], m["end"], m["priority"]
    return review


def apply_edits(review, value):
    """Copy the times and priorities edited on the Review screen back into `review`."""
    if not value:
        return review
    edits = {}
    memory = ss.get("review_memory") or {}
    for cg in value.get("caregivers", []):
        for day in cg["days"]:
            for it in day["items"]:
                edits[(cg["id"], day["date"], it["ref"])] = it
    for cg in review["caregivers"]:
        for day in cg["days"]:
            for it in day["items"]:
                e = edits.get((cg["id"], day["date"], it["ref"]))
                if e:
                    it["start"], it["end"], it["priority"] = e["start"], e["end"], bool(e["priority"])
                    key = (cg["id"], day["date"], it["ref"])
                    if (it["start"], it["end"]) != (it.get("auto_start"), it.get("auto_end")) or it["priority"]:
                        memory[key] = {"start": it["start"], "end": it["end"], "priority": it["priority"]}   # an edit worth keeping
                    else:
                        memory.pop(key, None)                                                                  # changed back to automatic
    ss["review_memory"] = memory
    return review


def review_step(back_clicked, next_clicked):
    if back_clicked or next_clicked:
        ss["review"] = apply_edits(ss["review"], board_value("review"))
        go("build" if back_clicked else "send")
        st.rerun()
    board(mode="review", data=ss["review"], session=f"r{ss['sid']}",
          key=f"board_review_{ss['sid']}", default=None)


# ==========================================
# 4 · SEND
# ==========================================
def send_step(back_clicked, next_clicked):
    if back_clicked:
        go("review")
        st.rerun()
    if next_clicked:
        reset_all()
        st.rerun()

    review = ss["review"]
    if len(review["caregivers"]) > 1:
        st.download_button("Save all (.pdf)", data=mc.schedule_pdf(review), file_name="Schedules.pdf",
                           mime="application/pdf", key="pdf_all")
    for cg in review["caregivers"]:
        with st.container(border=True):
            st.download_button("Save as PDF", data=mc.schedule_pdf(review, [cg["id"]]),
                               file_name=f"{cg['name']} schedule.pdf", mime="application/pdf",
                               key=f"pdf_{cg['id']}", type="primary")
            st.markdown(mc.schedule_html(review, cg), unsafe_allow_html=True)


if step == "select":
    select_step(next_clicked)
elif step == "build":
    build_step(back_clicked, next_clicked)
elif step == "review":
    review_step(back_clicked, next_clicked)
else:
    send_step(back_clicked, next_clicked)
