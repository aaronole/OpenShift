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

APP_TITLE = "Stonebridge MockUp"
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
    @import url('https://fonts.googleapis.com/css2?family=Source+Sans+3:wght@600;700&display=swap');
    #MainMenu, footer {visibility: hidden;}
    .block-container {max-width: 1500px; padding-top: 1.5rem; padding-bottom: 3rem;}

    .sb-header {display:flex; align-items:center; justify-content:space-between; gap:24px; flex-wrap:wrap;
                padding-bottom:1rem; margin-bottom:1.2rem; border-bottom:1px solid #D9DEE2;}
    .sb-header .left {display:flex; align-items:center; gap:22px;}
    .sb-logo {height:64px; width:auto;}
    .sb-header h1 {font-family:'Source Sans 3','Source Sans Pro',sans-serif; font-weight:700; font-size:1.7rem;
                   letter-spacing:0.01em; text-transform:uppercase; color:#1D5066; padding:0; margin:0;}
    .sb-steps {display:flex; gap:6px; font-size:0.8rem; font-weight:600; letter-spacing:0.08em; text-transform:uppercase;}
    .sb-steps span {padding:6px 14px; border:1px solid #D9DEE2; border-radius:3px; background:#fff; color:#6B7780;}
    .sb-steps span.on {background:#1D5066; border-color:#1D5066; color:#fff;}
    .sb-steps span.done {color:#1D5066; border-color:#1D5066;}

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


def render_header(step):
    try:
        b64 = base64.b64encode(LOGO_PATH.read_bytes()).decode()
        logo = f'<img class="sb-logo" src="data:image/png;base64,{b64}" alt="Stonebridge Home Care Solutions">'
    except OSError:
        logo = ""
    order = [k for k, _ in STEPS]
    chips = ""
    for k, label in STEPS:
        cls = "on" if k == step else ("done" if order.index(k) < order.index(step) else "")
        chips += f'<span class="{cls}">{label}</span>'
    st.markdown(
        f'<div class="sb-header"><div class="left">{logo}<h1>{APP_TITLE}</h1></div>'
        f'<div class="sb-steps">{chips}</div></div>',
        unsafe_allow_html=True,
    )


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
    render_header("select")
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


def go(step):
    ss["step"] = step
    ss["sid"] += 1          # tells the board to start fresh with its new data


def reset_all():
    for k in ("dataset", "picked", "plan", "review", "html_debug"):
        ss.pop(k, None)
    go("select")


render_header(ss["step"])


# ==========================================
# 1 · SELECT
# ==========================================
def select_step():
    with st.container(border=True):
        st.subheader("Week")
        c1, c2 = st.columns([2, 3])
        with c1:
            week_label = st.selectbox("Week", options=list(core.WEEK_OPTIONS),
                                      index=list(core.WEEK_OPTIONS).index(core.DEFAULT_WEEK),
                                      label_visibility="collapsed")
        with c2:
            load = st.button("Load schedule from WellSky", type="primary" if "dataset" not in ss else "secondary")

        if load:
            status = st.status("Working with WellSky...", expanded=True)
            try:
                dataset, html = mc.load_week(WELLSKY_USERNAME, WELLSKY_PASSWORD, core.WEEK_OPTIONS[week_label],
                                             client_file=ss.get("client_override"), progress=status.write)
                ss["dataset"], ss["html_debug"] = dataset, html
                ss["picked"] = []
                status.update(label="Schedule loaded", state="complete", expanded=False)
            except core.FillsError as e:
                status.update(label="Couldn't finish", state="error", expanded=False)
                st.error(str(e))
            except Exception as e:
                log.exception("Load schedule failed")
                status.update(label="Couldn't finish", state="error", expanded=False)
                st.error("Something went wrong loading the schedule. Please try again.")
                with st.expander("Technical details (send these to your manager)"):
                    st.code(f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}")

    dataset = ss.get("dataset")
    if dataset:
        with st.container(border=True):
            st.subheader("Caregivers")
            if not dataset["caregivers"]:
                st.warning("The schedule loaded, but no caregiver names were found on the shifts. "
                           "Open the details below and send them to your manager.")
            picked = st.multiselect(
                "Caregivers", options=dataset["caregivers"], default=ss.get("picked", []),
                placeholder="Search for a caregiver…", label_visibility="collapsed",
                help="Type to search. Pick as many caregivers as you want to build schedules for.",
            )
            ss["picked"] = picked
            st.caption(f"{len(dataset['open_shifts'])} open shifts and {len(dataset['scheduled'])} scheduled shifts "
                       f"loaded for {mc.week_title(dataset['week_start']).lower()}.")
            if st.button("READY", type="primary", disabled=not picked):
                go("build")
                st.rerun()

    with st.expander("Sample data and troubleshooting"):
        if st.button("Use sample data (no WellSky)"):
            ss["dataset"], ss["picked"] = mc.demo_dataset(), []
            ss["html_debug"] = ""
            st.rerun()
        if ss.get("html_debug"):
            st.caption("How WellSky marks up one assigned shift (helps confirm caregiver names are read correctly):")
            st.code(mc.diagnose_html(ss["html_debug"]) or "No assigned shifts found.", language="html")
        up = st.file_uploader("Clients.xlsx (optional)", type=["xlsx"], key="client_override",
                              help="Normally not needed. If supplied, it's used instead of WellSky's client report.")


# ==========================================
# 2 · BUILD
# ==========================================
def build_step():
    dataset, picked = ss["dataset"], ss["picked"]
    st.caption("Drag open shifts (or click them) onto a caregiver's week. Drag the shifts in the caregiver's week "
               "to reorder them. Exact times come next; for now only the order matters.")
    value = board(mode="build", data=mc.board_data(dataset, picked), session=f"b{ss['sid']}",
                  key=f"board_build_{ss['sid']}", default=None)
    cols = st.columns([1, 1, 6])
    if cols[0].button("Back"):
        go("select")
        st.rerun()
    if cols[1].button("READY", type="primary"):
        plan = (value or {}).get("plan")
        ss["review"] = mc.build_review(dataset, picked, plan)
        go("review")
        st.rerun()


# ==========================================
# 3 · REVIEW
# ==========================================
def apply_edits(review, value):
    """Copy the times and priorities edited on the Review screen back into `review`."""
    if not value:
        return review
    edits = {}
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
    return review


def review_step():
    st.caption("Grey shifts are already scheduled; teal shifts are the ones you're offering. "
               "A red dot means no time fit, so please set one. Click any time to change it.")
    value = board(mode="review", data=ss["review"], session=f"r{ss['sid']}",
                  key=f"board_review_{ss['sid']}", default=None)
    cols = st.columns([1, 1, 6])
    if cols[0].button("Back"):
        go("build")
        st.rerun()
    if cols[1].button("READY", type="primary"):
        ss["review"] = apply_edits(ss["review"], value)
        go("send")
        st.rerun()


# ==========================================
# 4 · SEND
# ==========================================
def send_step():
    review = ss["review"]
    top = st.columns([1, 1, 1, 5])
    if top[0].button("Back"):
        go("review")
        st.rerun()
    if top[1].button("Start over"):
        reset_all()
        st.rerun()
    if len(review["caregivers"]) > 1:
        top[2].download_button("Save all (.pdf)", data=mc.schedule_pdf(review), file_name="Schedules.pdf",
                               mime="application/pdf", key="pdf_all")

    for cg in review["caregivers"]:
        with st.container(border=True):
            st.download_button("Save as PDF", data=mc.schedule_pdf(review, [cg["id"]]),
                               file_name=f"{cg['name']} schedule.pdf", mime="application/pdf",
                               key=f"pdf_{cg['id']}", type="primary")
            st.markdown(mc.schedule_html(review, cg), unsafe_allow_html=True)


{"select": select_step, "build": build_step, "review": review_step, "send": send_step}[ss["step"]]()
