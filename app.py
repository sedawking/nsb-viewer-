"""NSB Middle School Sample-Questions study tool.

Serves 10 questions at a time (toss-up / bonus pairs preserved) with topic,
kind, and format filters plus full-text search. Answers are hidden behind a
Reveal button so they aren't shipped to the client unless requested.

Designed for Streamlit Community Cloud / Hugging Face Spaces hosting.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

import streamlit as st

import scores  # shared team leaderboard store

# ---------------------------- config ----------------------------
PAGE_SIZE = int(os.environ.get("NSB_PAGE_SIZE", 10))
MIN_SECONDS_BETWEEN_PAGES = float(os.environ.get("NSB_MIN_PAGE_INTERVAL", 2.0))
MAX_QS_PER_HOUR = int(os.environ.get("NSB_MAX_QS_PER_HOUR", 400))
DATA_FILE = Path(__file__).parent / "all_questions_classified.jsonl"

# Known kids on the team. The login screen will show these as quick-pick
# buttons; anyone not on the list can still type a name.
KNOWN_KIDS = [k.strip() for k in os.environ.get(
    "NSB_KIDS",
    "Tanvish Bejjanki, Ramswarup Prasanna Kumar, Eric Han, Kartikeya Anumula, Edward Tan"
).split(",") if k.strip()]

# Admin password controls access to the attribution dashboard in the sidebar.
# Leave unset to disable the dashboard entirely.
ADMIN_PASSWORD = os.environ.get("NSB_ADMIN_PASSWORD", "")

TOPIC_ORDER = [
    "Math", "Physics", "Chemistry",
    "Life Sciences", "Earth and Space", "Energy",
]

st.set_page_config(
    page_title="NSB MS – Study Tool",
    page_icon="🧪",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ---------------------------- data ----------------------------
@st.cache_data(show_spinner=False)
def load_rows(_mtime: float, _size: int) -> list[dict]:
    """Cache keyed on (file mtime, file size) so a new JSONL invalidates the cache."""
    rows = []
    with DATA_FILE.open() as f:
        for line in f:
            r = json.loads(line)
            r["topic"] = r.get("topic6", r.get("topic"))
            rows.append(r)
    for r in rows:
        s, rd = _parse_set_round(r["source"])
        r["set_label"] = s
        r["round_label"] = rd
    # TOSS-UP then BONUS for each (source, number)
    rows.sort(key=lambda r: (r["source"], r["number"], 0 if r["kind"] == "TOSS-UP" else 1))
    return rows


def build_pair_index(rows: list[dict]) -> dict:
    """(source, number) -> list of rows sharing that key.
    Used to pull in a toss-up's matching bonus (or vice versa) when the
    subtopic / kind filter only catches one half of a pair."""
    from collections import defaultdict
    lookup: dict = defaultdict(list)
    for r in rows:
        lookup[(r["source"], r["number"])].append(r)
    return lookup


def expand_pairs(filtered: list[dict], pair_index: dict,
                 partner_ok=None) -> list[dict]:
    """Given a filtered list, return the same rows plus any missing TOSS-UP or
    BONUS partners (identified by same source+number), re-sorted so each pair
    sits together with TOSS-UP first.

    `partner_ok(row) -> bool` optionally gates which partners are allowed in.
    Used to avoid cross-topic bleed (e.g. a Physics bonus whose NSB-assigned
    toss-up was tagged Chemistry) when the user has an active topic filter.
    """
    keys = {(r["source"], r["number"]) for r in filtered}
    seen = {id(r) for r in filtered}
    out = list(filtered)
    for k in keys:
        for partner in pair_index.get(k, []):
            if id(partner) in seen:
                continue
            if partner_ok is not None and not partner_ok(partner):
                continue
            out.append(partner)
            seen.add(id(partner))
    out.sort(key=lambda r: (r["source"], r["number"], 0 if r["kind"] == "TOSS-UP" else 1))
    return out


def _data_cache_key():
    s = DATA_FILE.stat()
    return s.st_mtime, s.st_size


def _parse_set_round(source: str) -> tuple[str, str]:
    parts = source.split("/", 1)
    set_dir = parts[0]
    fname = parts[1] if len(parts) > 1 else ""
    if "Sample-Rounds" in set_dir:
        set_label = "Sample Rounds (Set 13)"
    else:
        m = re.search(r"Sample-[Ss]et-?(\d+)", set_dir)
        set_label = f"Set {m.group(1)}" if m else set_dir
    stem = fname.rsplit(".", 1)[0]
    patterns = [
        (r"[Rr]ound[-_ ]*(\d+[A-Za-z]?)", "Round {}"),
        (r"[Mm]s[_\- ]?[Rr]d[-_]?(\d+[A-Za-z]?)", "Round {}"),
        (r"(\d{1,2}[A-Za-z])_MS", "Round {}"),
        (r"m_round(\d{1,2})", "Round {}"),
        (r"sample_questions_r(\d+)", "Round {}"),
        (r"Set[-_]?(\d+)[-_]MS", "Round {}"),
        (r"MS[-_](\d+)", "Round {}"),
        (r"RegionalMS[-_]?(\d+)", "Round {}"),
        (r"^de(\d)", "Double Elim {}"),
        (r"^rr(\d)", "Round Robin {}"),
        (r"^2022[-_]MS[-_](\d+)", "Round {}"),
        (r"^2024[-_]MS[-_][Rr]ound[-_]?(\d+)", "Round {}"),
    ]
    for pat, fmt in patterns:
        m = re.search(pat, stem)
        if m:
            return set_label, fmt.format(m.group(1).upper())
    return set_label, stem


# ---------------------------- session ----------------------------
if "sid" not in st.session_state:
    st.session_state.sid = uuid.uuid4().hex[:8]
if "page" not in st.session_state:
    st.session_state.page = 1
if "last_page_at" not in st.session_state:
    st.session_state.last_page_at = 0.0
if "seen_log" not in st.session_state:
    st.session_state.seen_log = []  # list of timestamps when questions were served
if "reveal" not in st.session_state:
    st.session_state.reveal = {}  # id -> True
# Flashcard / Quiz state
if "fc_idx" not in st.session_state:
    st.session_state.fc_idx = 0
if "fc_flipped" not in st.session_state:
    st.session_state.fc_flipped = False
if "fc_order" not in st.session_state:
    st.session_state.fc_order = []
if "fc_filter_key" not in st.session_state:
    st.session_state.fc_filter_key = ""
if "quiz_history" not in st.session_state:
    # list of dicts: qid, kind, topic, subtopic, format, correct(bool),
    # user_answer, official_answer, question (short), source, round_label, points
    st.session_state.quiz_history = []
if "quiz_submitted" not in st.session_state:
    st.session_state.quiz_submitted = False
if "quiz_user_answer" not in st.session_state:
    st.session_state.quiz_user_answer = None
if "user_name" not in st.session_state:
    st.session_state.user_name = None
if "login_at" not in st.session_state:
    st.session_state.login_at = None
# Per-session "already seen" set of qids. A question counts as seen when the
# kid reveals the answer (Browse / Flashcards) or submits an answer (Quiz).
if "seen_qids" not in st.session_state:
    st.session_state.seen_qids = set()
# Per-session self-graded answers in Browse mode: {qid: "right" | "wrong"}.
# Used so a kid can't double-count the same question on the team leaderboard.
if "graded" not in st.session_state:
    st.session_state.graded = {}

# NSB official scoring — same in Browse (self-graded) and Quiz.
POINTS = {"TOSS-UP": 4, "BONUS": 10}

def _render_leaderboard(container, compact: bool = False):
    """Render the shared team leaderboard. `compact=True` is the sidebar form."""
    kid_rows, guest_rows = scores.leaderboard_rows(KNOWN_KIDS)
    medals = ["🥇", "🥈", "🥉"]
    with container:
        st.markdown(("#### " if compact else "### ") + "🏆 Team Leaderboard")
        if not any(r["attempts"] for r in kid_rows) and not guest_rows:
            st.caption("No one has scored yet — be the first! "
                       "(Quiz answers and Browse self-grades both count.)")
            return
        # Kids
        header = "| | Kid | Pts | Qs | Acc | 🏆 Best streak |" if not compact \
                 else "| | Kid | Pts | Qs | Acc |"
        sep    = "|---|---|---:|---:|---:|---:|" if not compact \
                 else "|---|---|---:|---:|---:|"
        lines = [header, sep]
        for i, r in enumerate(kid_rows):
            medal = medals[i] if i < 3 and r["attempts"] > 0 else "&nbsp;"
            name = r["name"] if not compact else (r["name"].split()[0] if " " in r["name"] else r["name"])
            if r["attempts"] == 0:
                acc = "—"
                streak = "—"
            else:
                acc = f"{r['accuracy']:.0f}%"
                streak = f"🔥 {r['streak_best']}"
            if compact:
                lines.append(f"| {medal} | {name} | **{r['points']}** | {r['attempts']} | {acc} |")
            else:
                lines.append(f"| {medal} | {name} | **{r['points']}** | {r['attempts']} ({r['correct']} ✓) | {acc} | {streak} |")
        st.markdown("\n".join(lines))
        if guest_rows and not compact:
            with st.expander(f"Guests ({len(guest_rows)})"):
                st.markdown("| Name | Pts | Qs | Acc |")
                st.markdown("|---|---:|---:|---:|")
                for r in guest_rows:
                    acc = f"{r['accuracy']:.0f}%" if r["attempts"] else "—"
                    st.markdown(f"| {r['name']} | **{r['points']}** | {r['attempts']} | {acc} |")
        st.caption(
            f"Shared across everyone on the site · board started {scores.created_at_iso()} "
            f"· resets on Streamlit Cloud container restart"
        )


# ---------------------------- login gate ----------------------------
if not st.session_state.user_name:
    st.title("🧪 NSB Middle School Study Tool")
    st.markdown("### Who's studying today?")
    st.caption("Pick your name so your coach can see your progress. If you're not listed, type your name below.")

    per_row = 2 if any(len(k) > 15 for k in KNOWN_KIDS) else 4
    cols = st.columns(per_row)
    for i, kid in enumerate(KNOWN_KIDS):
        if cols[i % per_row].button(kid, key=f"login_{kid}", use_container_width=True):
            st.session_state.user_name = kid
            st.session_state.login_at = time.time()
            st.rerun()

    st.markdown("---")
    other = st.text_input("Not listed? Type your name:")
    c1, c2 = st.columns([1, 3])
    if c1.button("Start studying ⟶", disabled=not other.strip(), type="primary"):
        st.session_state.user_name = other.strip()[:40]
        st.session_state.login_at = time.time()
        st.rerun()

    # Motivating pre-login leaderboard
    st.markdown("---")
    _render_leaderboard(st.container(), compact=False)
    st.stop()

rows = load_rows(*_data_cache_key())

# ---------------------------- sidebar ----------------------------
with st.sidebar:
    st.title("🧪 NSB MS Study")
    st.caption(f"{len(rows):,} questions across all 16 Sample Question Sets")
    # Who's logged in
    with st.container(border=True):
        st.markdown(f"👤 **{st.session_state.user_name}**")
        login_elapsed = int(time.time() - (st.session_state.login_at or time.time()))
        mins, secs = divmod(login_elapsed, 60)
        st.caption(f"studying for {mins}m {secs}s")
        if st.button("Switch user", use_container_width=True):
            # Keep nothing — fresh session for next user
            for k in list(st.session_state.keys()):
                del st.session_state[k]
            st.rerun()
    st.markdown("---")

    mode = st.radio("Mode", ["📖 Browse", "🎴 Flashcards", "✏️ Quiz"], horizontal=False)

    present_topics = [t for t in TOPIC_ORDER if any(r["topic"] == t for r in rows)]
    selected_topics = st.multiselect(
        "Topics",
        present_topics,
        default=[],
        placeholder="All topics — or pick 1 or more",
        help=(
            "Pick as many topics as you want (e.g. Physics + Life Sciences). "
            "Leave empty to study across all topics. "
            "The Sub-topic filter appears when you pick exactly one topic."
        ),
    )
    # Empty = all topics
    topics_filter = set(selected_topics) if selected_topics else set(present_topics)

    # Sub-topic dropdown appears only when exactly one topic is selected.
    # Counts use the question's PRIMARY subtopic so the number matches the
    # filtered question count exactly (no cross-counting).
    subtopic = "All"
    if len(selected_topics) == 1:
        from collections import Counter
        only_topic = selected_topics[0]
        sub_counts = Counter(
            r.get("subtopic", "Other / General") for r in rows if r["topic"] == only_topic
        )
        sub_options = ["All"] + [f"{name} ({n})" for name, n in sub_counts.most_common()]
        chosen = st.selectbox("Sub-topic", sub_options)
        subtopic = chosen.rsplit(" (", 1)[0] if chosen != "All" else "All"
    elif len(selected_topics) > 1:
        st.caption("💡 Sub-topic filter appears when exactly one topic is picked.")

    kind = st.selectbox("Question type", ["All", "TOSS-UP", "BONUS"])
    fmt = st.selectbox("Format", ["All", "Short Answer", "Multiple Choice"])
    search = st.text_input("Search text (question + answer)", "")

    st.markdown("---")
    pair_mode = st.checkbox(
        "🧩 Keep toss-up / bonus pairs together",
        value=False,
        help=(
            "Off by default so your Topic / Sub-topic filter is strict (only shows "
            "what you picked).\n\n"
            "Turn ON for NSB-style practice: for every matched toss-up, the "
            "bonus from the same round is pulled in even if it's about a different "
            "topic (e.g. a Physics toss-up might be paired with a Chemistry bonus). "
            "Pulled-in partners are tagged '🔗 partner' on their card."
        ),
    )
    if pair_mode and kind != "All":
        st.caption("⚠️ Pair mode is on, so the Question-type filter is relaxed to keep each pair intact.")

    st.markdown("---")
    # Session "seen" tracking
    seen_count = len(st.session_state.seen_qids)
    hide_seen = st.checkbox(
        f"🙈 Hide questions I've already seen ({seen_count} seen this session)",
        value=False,
        help=(
            "A question counts as 'seen' when you reveal its answer (Browse / "
            "Flashcards) or submit an answer (Quiz). Turn this on to drill only "
            "questions you haven't worked yet. Cleared when you log out."
        ),
    )
    if seen_count > 0 and st.button("↺ Reset my 'seen' list", use_container_width=True):
        st.session_state.seen_qids = set()
        st.rerun()

    st.markdown("---")
    _render_leaderboard(st.sidebar, compact=True)

    st.markdown("---")
    st.caption(f"Session **#{st.session_state.sid}**")
    st.caption(f"Served this hour: **{len([t for t in st.session_state.seen_log if time.time()-t<3600])}** / {MAX_QS_PER_HOUR}")

# ---------------------------- filter ----------------------------
q = search.strip().lower()

def _qid(r: dict) -> str:
    """Stable id for a question row (same shape as Browse/Flashcards/Quiz use)."""
    return f"{r['source']}|{r['kind']}|{r['number']}"


def match(r: dict) -> bool:
    if r["topic"] not in topics_filter: return False
    if subtopic != "All":
        # Primary subtopic only: every question appears in exactly one subtopic
        # (its best-scoring one). Prevents the same question from showing under
        # several related buckets.
        if r.get("subtopic", "Other / General") != subtopic:
            return False
    if kind  != "All" and r["kind"]  != kind:  return False
    if fmt   != "All" and r["format"] != fmt:  return False
    if q:
        hay = (r["question"] + " " + r["answer"] + " " + r["topic"] + " " + r["source"]).lower()
        if q not in hay: return False
    if hide_seen and _qid(r) in st.session_state.seen_qids:
        return False
    return True

filtered = [r for r in rows if match(r)]

# Tag primary matches (these passed the strict filter) so we can badge
# pulled-in partners in the UI when pair_mode expands the set.
primary_ids = {id(r) for r in filtered}

# Expand to full toss-up/bonus pairs if the user has that mode on.
# When a topic filter is active, only pull in partners that ALSO match the
# selected topic(s). This prevents cross-subject bleed where NSB happened to
# pair (say) a Chemistry toss-up with a Physics bonus under the same number.
pair_index = build_pair_index(rows)
if pair_mode and filtered:
    if selected_topics:
        _topic_set = set(selected_topics)
        partner_gate = lambda row: row["topic"] in _topic_set
    else:
        partner_gate = None  # no topic filter → allow all partners
    filtered = expand_pairs(filtered, pair_index, partner_ok=partner_gate)

total_pages = max(1, (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE)
st.session_state.page = min(max(1, st.session_state.page), total_pages)

# ---------------------------- header ----------------------------
st.markdown("## NSB Middle School – Sample Questions")

# Build a filter-signature so Flashcard/Quiz state resets when filters change
_topics_sig = ",".join(sorted(selected_topics)) if selected_topics else "ALL"
filter_sig = f"{_topics_sig}|{subtopic}|{kind}|{fmt}|{q}|{mode}|pair={pair_mode}|hs={hide_seen}"
def _build_shuffled_order(filtered_list, pair_on: bool) -> list[int]:
    """Return a SHUFFLED permutation of indices into `filtered_list`.
    When pair mode is on, shuffles whole TOSS-UP/BONUS pairs as a unit so
    partners stay adjacent. This is what Flashcards/Quiz open with so kids
    never see the deck in natural (same-round-in-a-row) order."""
    import random as _r
    n = len(filtered_list)
    if n == 0:
        return []
    if pair_on:
        chunks: list[list[int]] = []
        i = 0
        while i < n:
            cur = filtered_list[i]
            if i + 1 < n:
                nxt = filtered_list[i + 1]
                if (cur["source"] == nxt["source"]
                        and cur["number"] == nxt["number"]
                        and cur["kind"] != nxt["kind"]):
                    chunks.append([i, i + 1])
                    i += 2
                    continue
            chunks.append([i])
            i += 1
        _r.shuffle(chunks)
        return [j for ch in chunks for j in ch]
    order = list(range(n))
    _r.shuffle(order)
    return order


if filter_sig != st.session_state.fc_filter_key:
    st.session_state.fc_filter_key = filter_sig
    st.session_state.fc_idx = 0
    st.session_state.fc_flipped = False
    st.session_state.quiz_submitted = False
    st.session_state.quiz_user_answer = None
    # Auto-shuffle on every filter/mode change so kids never see the same
    # "first 10 from Sample Set 1 Round 1" over and over.
    st.session_state.fc_order = _build_shuffled_order(filtered, pair_mode)

# ensure order list is in sync with filter result size
if len(st.session_state.fc_order) != len(filtered):
    st.session_state.fc_order = _build_shuffled_order(filtered, pair_mode)

# ---------------------------- render ----------------------------
# ---------------------------- helpers for flashcard/quiz ----------------------------
CHOICE_SPLIT = re.compile(r"\n\s*([WXYZ])\)\s*", re.IGNORECASE)


def parse_mc(question_text: str) -> tuple[str, list[tuple[str, str]]]:
    """For a Multiple Choice question, return (stem, [(letter, choice_text), ...])."""
    parts = CHOICE_SPLIT.split(question_text)
    # Split result: [stem, 'W', 'wtext', 'X', 'xtext', ...]
    stem = parts[0].strip()
    choices = []
    for i in range(1, len(parts) - 1, 2):
        letter = parts[i].upper()
        text = parts[i + 1].strip()
        choices.append((letter, text))
    return stem, choices


def extract_correct_letter(answer: str) -> str | None:
    """Pull the W/X/Y/Z letter out of an MC answer like 'W) STATIONARY'."""
    m = re.match(r"\s*([WXYZ])\)", answer, re.IGNORECASE)
    return m.group(1).upper() if m else None


def normalize_short_answer(s: str) -> str:
    """Lowercase, strip punctuation and whitespace for fuzzy comparison."""
    s = re.sub(r"\(.*?\)", " ", s)  # drop parenthetical notes like (ACCEPT: XYZ)
    s = re.sub(r"\bACCEPT\b.*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDO\s*NOT\s*ACCEPT\b.*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[^a-zA-Z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def collect_acceptable(answer: str) -> list[str]:
    """Return the main answer and any ACCEPT alternatives, normalized."""
    main = normalize_short_answer(answer)
    accepts = []
    for m in re.finditer(r"ACCEPT\s*:?\s*([^;)\n]+)", answer, re.IGNORECASE):
        accepts.append(normalize_short_answer(m.group(1)))
    # Also split on commas inside the main
    alts = [a.strip() for a in main.split(",") if a.strip()]
    out = [main] + accepts + alts
    return [a for a in out if a]


def is_correct_short(user: str, answer: str) -> bool:
    u = normalize_short_answer(user)
    if not u:
        return False
    for a in collect_acceptable(answer):
        if u == a:
            return True
        # also accept if user's answer is a prefix match or contained
        if len(u) >= 3 and (u in a or a in u):
            return True
    return False


def render_question(r: dict, idx: int, is_primary: bool = True):
    with st.container(border=True):
        meta_bits = [
            f"**{r['topic']}**",
            f"_{r.get('subtopic','Other / General')}_",
            r["set_label"],
            r["round_label"],
            f"{r['kind']} #{r['number']}",
            r["format"],
        ]
        if not is_primary:
            meta_bits.insert(0, "🔗 **partner** (pulled in by pair mode)")
        if r.get("category_raw") and r["category_raw"].lower() != r["topic"].lower():
            meta_bits.append(f"orig: `{r['category_raw']}`")
        st.caption(" · ".join(meta_bits))
        st.markdown(r["question"])
        qid = _qid(r)
        if st.session_state.reveal.get(qid):
            st.success(f"**Answer:** {r['answer']}")
            # ---- Self-grade (feeds the Team Leaderboard) --------------------
            pts = POINTS.get(r["kind"], 0)
            graded = st.session_state.graded.get(qid)
            if graded is None:
                st.caption(f"Did you get it? ({r['kind']} = **{pts} pts**)")
                gcols = st.columns([1, 1, 3])
                if gcols[0].button("✅ I got it right",
                                   key=f"right-{st.session_state.page}-{idx}",
                                   use_container_width=True):
                    st.session_state.graded[qid] = "right"
                    try:
                        scores.record_attempt(
                            user=st.session_state.user_name,
                            topic=r["topic"],
                            correct=True,
                            points=pts,
                        )
                    except Exception:
                        pass
                    st.rerun()
                if gcols[1].button("❌ I got it wrong",
                                   key=f"wrong-{st.session_state.page}-{idx}",
                                   use_container_width=True):
                    st.session_state.graded[qid] = "wrong"
                    try:
                        scores.record_attempt(
                            user=st.session_state.user_name,
                            topic=r["topic"],
                            correct=False,
                            points=0,
                        )
                    except Exception:
                        pass
                    st.rerun()
            elif graded == "right":
                st.markdown(f":green[✅ **+{pts} pts** added to the team board]")
            else:
                st.markdown(":red[❌ Marked wrong — streak reset, no points]")
        else:
            if st.button("👁 Reveal answer", key=f"rev-{st.session_state.page}-{idx}"):
                st.session_state.reveal[qid] = True
                st.session_state.seen_qids.add(qid)
                st.rerun()

# =================================================================
# MODE: BROWSE
# =================================================================
if mode.startswith("📖") or mode == "Browse":
    col1, col2, col3 = st.columns([2, 1, 1])
    col1.markdown(
        f"**{len(filtered):,}** matching questions · page **{st.session_state.page}** of **{total_pages}** · {PAGE_SIZE} per page"
    )

    cols = st.columns([1, 1, 1, 1])
    if cols[0].button("⟵ Prev", disabled=st.session_state.page <= 1, use_container_width=True):
        st.session_state.page -= 1
        st.rerun()
    if cols[1].button("Next ⟶", disabled=st.session_state.page >= total_pages, use_container_width=True):
        st.session_state.page += 1
        st.rerun()
    # Jump: include the current page in the widget key so a FRESH widget is
    # created on every Prev/Next/Random click. This is the only reliable way
    # to make `value=` win over stored widget state on reruns (the dreaded
    # `value=`+`key=` footgun in Streamlit).
    jump_key = f"jump_{filter_sig}_p{st.session_state.page}_t{total_pages}"
    jump_to = cols[2].number_input(
        "Jump to page", min_value=1, max_value=total_pages,
        value=int(st.session_state.page),
        key=jump_key,
        label_visibility="collapsed",
    )
    if jump_to != st.session_state.page:
        st.session_state.page = int(jump_to)
        st.rerun()
    if cols[3].button("🎲 Random page", use_container_width=True, disabled=total_pages <= 1):
        import random
        # Pick a page that's NOT the current one, so "random" always moves you.
        candidates = [p for p in range(1, total_pages + 1) if p != st.session_state.page]
        if candidates:
            st.session_state.page = random.choice(candidates)
            st.rerun()

    # rate-limit gates
    now = time.time()
    dt = now - st.session_state.last_page_at
    if dt < MIN_SECONDS_BETWEEN_PAGES and st.session_state.last_page_at > 0:
        time.sleep(MIN_SECONDS_BETWEEN_PAGES - dt)

    served_this_hour = len([t for t in st.session_state.seen_log if now - t < 3600])
    page_slice = filtered[(st.session_state.page - 1) * PAGE_SIZE : st.session_state.page * PAGE_SIZE]
    if served_this_hour + len(page_slice) > MAX_QS_PER_HOUR:
        remaining = max(0, MAX_QS_PER_HOUR - served_this_hour)
        st.warning(
            f"You've viewed {served_this_hour} questions in the last hour "
            f"(limit {MAX_QS_PER_HOUR}). Only showing {remaining} this page. "
            f"Come back later for more."
        )
        page_slice = page_slice[:remaining]

    st.session_state.last_page_at = time.time()
    st.session_state.seen_log.extend([time.time()] * len(page_slice))
    st.session_state.seen_log = [t for t in st.session_state.seen_log if time.time() - t < 3600]

    prev_round = None
    prev_pair = None
    for i, r in enumerate(page_slice):
        round_key = (r["source"], r["set_label"], r["round_label"])
        if round_key != prev_round:
            st.markdown(f"### {r['set_label']} — {r['round_label']}")
            prev_round = round_key
            prev_pair = None
        pair_key = (r["source"], r["number"])
        if pair_mode and pair_key != prev_pair:
            # Small divider so the student visually sees "a new pair begins"
            st.markdown(f"**— Pair #{r['number']} —**")
            prev_pair = pair_key
        render_question(r, i, is_primary=(id(r) in primary_ids))

# =================================================================
# MODE: FLASHCARDS
# =================================================================
elif mode.startswith("🎴") or mode == "Flashcards":
    import random as _rand

    if not filtered:
        if hide_seen and st.session_state.seen_qids:
            st.success(f"🎉 You've seen every question matching your filters! "
                       f"({len(st.session_state.seen_qids)} seen this session.) "
                       f"Turn off **🙈 Hide seen** or hit **↺ Reset my 'seen' list** "
                       f"in the sidebar to go through them again.")
        else:
            st.info("No questions match your filters. Loosen the filters in the sidebar.")
    else:
        n = len(filtered)
        idx = min(st.session_state.fc_idx, n - 1)
        r = filtered[st.session_state.fc_order[idx]]

        c_top = st.columns([2, 1, 1, 1])
        c_top[0].markdown(f"**Card {idx + 1} / {n}** · {r['topic']} · {r.get('subtopic','')}")
        if c_top[1].button("🔀 Shuffle", help="Reshuffle the whole deck and start at card 1"):
            st.session_state.fc_order = _build_shuffled_order(filtered, pair_mode)
            st.session_state.fc_idx = 0
            st.session_state.fc_flipped = False
            st.rerun()
        if c_top[2].button("🎲 Random card", help="Jump to a random card without reshuffling",
                           disabled=n <= 1):
            candidates = [i for i in range(n) if i != idx]
            st.session_state.fc_idx = _rand.choice(candidates)
            st.session_state.fc_flipped = False
            st.rerun()
        c_top[3].caption(f"{r.get('set_label','')} · {r.get('round_label','')} · {r['kind']} #{r['number']}")

        # The card
        with st.container(border=True):
            st.caption("QUESTION" if not st.session_state.fc_flipped else "ANSWER")
            if not st.session_state.fc_flipped:
                st.markdown(f"### {r['question']}")
            else:
                st.markdown(f"### {r['question']}")
                st.success(f"**Answer:** {r['answer']}")

        c_bot = st.columns([1, 1, 1])
        if c_bot[0].button("⟵ Previous card", disabled=idx == 0, use_container_width=True):
            st.session_state.fc_idx = max(0, idx - 1)
            st.session_state.fc_flipped = False
            st.rerun()
        flip_label = "👁 Reveal answer" if not st.session_state.fc_flipped else "🙈 Hide answer"
        if c_bot[1].button(flip_label, use_container_width=True):
            st.session_state.fc_flipped = not st.session_state.fc_flipped
            if st.session_state.fc_flipped:
                st.session_state.seen_qids.add(_qid(r))
            st.rerun()
        if c_bot[2].button("Next card ⟶", disabled=idx >= n - 1, use_container_width=True):
            st.session_state.fc_idx = min(n - 1, idx + 1)
            st.session_state.fc_flipped = False
            st.rerun()

# =================================================================
# MODE: QUIZ
# =================================================================
elif mode.startswith("✏️") or mode == "Quiz":
    import random as _rand
    from collections import defaultdict as _dd

    # NSB official points (defined at module top-level).

    def _streaks(hist):
        """Return (current, best) streaks of correct answers in history order."""
        cur = best = 0
        for h in hist:
            if h["correct"]:
                cur += 1
                best = max(best, cur)
            else:
                cur = 0
        return cur, best

    if not filtered:
        if hide_seen and st.session_state.seen_qids:
            st.success(f"🎉 You've worked every question matching your filters! "
                       f"({len(st.session_state.seen_qids)} seen this session.) "
                       f"Turn off **🙈 Hide seen** or hit **↺ Reset my 'seen' list** "
                       f"in the sidebar to redo them.")
        else:
            st.info("No questions match your filters. Loosen the filters in the sidebar.")
    else:
        n = len(filtered)
        idx = min(st.session_state.fc_idx, n - 1)
        r = filtered[st.session_state.fc_order[idx]]
        qid = f"{r['source']}|{r['kind']}|{r['number']}"

        # ---------- scoreboard ----------
        hist = st.session_state.quiz_history
        attempted = len(hist)
        correct = sum(1 for h in hist if h["correct"])
        points_earned = sum(h["points"] for h in hist if h["correct"])
        points_possible = sum(POINTS.get(h["kind"], 0) for h in hist)
        cur_streak, best_streak = _streaks(hist)
        pct = (correct / attempted * 100) if attempted else 0.0

        st.markdown(f"**Question {idx + 1} / {n}** · {r['topic']} · {r.get('subtopic','')}")

        m = st.columns(5)
        m[0].metric("Score (NSB)", f"{points_earned}", f"of {points_possible} possible" if points_possible else "0")
        m[1].metric("Correct", f"{correct}/{attempted}", f"{pct:.0f}%" if attempted else "—")
        m[2].metric("Current streak", f"🔥 {cur_streak}")
        m[3].metric("Best streak", f"🏆 {best_streak}")
        m[4].metric(
            "This question",
            f"{POINTS.get(r['kind'], 0)} pts",
            r["kind"],
            delta_color="off",
        )

        # progress bar through the deck
        st.progress(idx / max(1, n - 1), text=f"Deck progress: {idx + 1} / {n}")

        # per-topic breakdown
        if attempted:
            with st.expander("📊 Score breakdown by topic / sub-topic / question type"):
                def _agg(key: str):
                    buckets = _dd(lambda: {"c": 0, "a": 0, "pts": 0, "poss": 0})
                    for h in hist:
                        k = h.get(key) or "—"
                        buckets[k]["a"] += 1
                        buckets[k]["poss"] += POINTS.get(h["kind"], 0)
                        if h["correct"]:
                            buckets[k]["c"] += 1
                            buckets[k]["pts"] += h["points"]
                    return buckets

                for label, key in [("Topic", "topic"), ("Sub-topic", "subtopic"), ("Question type", "kind"), ("Format", "format")]:
                    buckets = _agg(key)
                    st.markdown(f"**By {label.lower()}**")
                    rows_md = ["| " + label + " | Correct | % | NSB pts |", "|---|---:|---:|---:|"]
                    for k, v in sorted(buckets.items(), key=lambda x: -x[1]["c"]):
                        p = (v["c"] / v["a"] * 100) if v["a"] else 0
                        rows_md.append(f"| {k} | {v['c']}/{v['a']} | {p:.0f}% | {v['pts']}/{v['poss']} |")
                    st.markdown("\n".join(rows_md))

        ctl = st.columns([1, 1, 1])
        if ctl[0].button("🔀 Shuffle deck", help="Reshuffle all questions and start at #1"):
            st.session_state.fc_order = _build_shuffled_order(filtered, pair_mode)
            st.session_state.fc_idx = 0
            st.session_state.quiz_submitted = False
            st.session_state.quiz_user_answer = None
            st.rerun()
        if ctl[1].button("🎲 Random question",
                         help="Jump to a random question without reshuffling",
                         disabled=n <= 1):
            candidates = [i for i in range(n) if i != idx]
            st.session_state.fc_idx = _rand.choice(candidates)
            st.session_state.quiz_submitted = False
            st.session_state.quiz_user_answer = None
            st.rerun()
        if ctl[2].button("↺ Reset score"):
            st.session_state.quiz_history = []
            st.session_state.quiz_submitted = False
            st.session_state.quiz_user_answer = None
            st.rerun()

        # ---------- question card ----------
        with st.container(border=True):
            st.caption(f"{r['kind']} · {r['format']} · worth {POINTS.get(r['kind'], 0)} pts · {r.get('set_label','')} · {r.get('round_label','')}")

            def _record(is_ok: bool, user_answer):
                st.session_state.quiz_user_answer = user_answer
                st.session_state.quiz_submitted = True
                st.session_state.seen_qids.add(qid)
                # Update the shared team leaderboard (ephemeral /tmp file).
                try:
                    scores.record_attempt(
                        user=st.session_state.user_name,
                        topic=r["topic"],
                        correct=is_ok,
                        points=POINTS.get(r["kind"], 0) if is_ok else 0,
                    )
                except Exception:
                    # Leaderboard failure must never break quiz flow.
                    pass
                st.session_state.quiz_history.append({
                    "user": st.session_state.user_name,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "qid": qid, "kind": r["kind"], "topic": r["topic"],
                    "subtopic": r.get("subtopic"), "format": r["format"],
                    "correct": is_ok, "user_answer": user_answer,
                    "official_answer": r["answer"],
                    "question": r["question"][:200],
                    "source": r["source"], "round_label": r.get("round_label"),
                    "points": POINTS.get(r["kind"], 0) if is_ok else 0,
                })

            if r["format"] == "Multiple Choice":
                stem, choices = parse_mc(r["question"])
                st.markdown(f"### {stem}")
                letters = [l for l, _ in choices]
                labels = {l: f"{l}) {t}" for l, t in choices}
                picked = st.radio(
                    "Your answer:",
                    letters,
                    format_func=lambda l: labels.get(l, l),
                    key=f"quiz_mc_{qid}_{idx}",
                    index=(letters.index(st.session_state.quiz_user_answer)
                           if (st.session_state.quiz_submitted and st.session_state.quiz_user_answer in letters)
                           else None),
                )
                if st.button(
                    "✅ Check answer",
                    key=f"check_mc_{idx}",
                    disabled=picked is None or st.session_state.quiz_submitted,
                ):
                    correct_letter = extract_correct_letter(r["answer"])
                    is_ok = (picked == correct_letter)
                    _record(is_ok, picked)
                    st.rerun()

                if st.session_state.quiz_submitted:
                    if not st.session_state.quiz_history:
                        # state drift (e.g. after Reset score before next question) — recover
                        st.session_state.quiz_submitted = False
                        st.rerun()
                    correct_letter = extract_correct_letter(r["answer"])
                    if st.session_state.quiz_user_answer == correct_letter:
                        st.success(f"✅ Correct! +{POINTS.get(r['kind'], 0)} pts · Answer: **{r['answer']}**")
                    else:
                        st.error(
                            f"❌ You picked **{st.session_state.quiz_user_answer})** · "
                            f"Correct answer: **{r['answer']}**"
                        )
            else:  # Short Answer
                st.markdown(f"### {r['question']}")
                user_in = st.text_input(
                    "Your answer:",
                    key=f"quiz_sa_{qid}_{idx}",
                    disabled=st.session_state.quiz_submitted,
                )
                if st.button(
                    "✅ Check answer",
                    key=f"check_sa_{idx}",
                    disabled=not user_in or st.session_state.quiz_submitted,
                ):
                    ok = is_correct_short(user_in, r["answer"])
                    _record(ok, user_in)
                    st.rerun()

                if st.session_state.quiz_submitted:
                    if not st.session_state.quiz_history:
                        st.session_state.quiz_submitted = False
                        st.rerun()
                    last = st.session_state.quiz_history[-1]
                    if is_correct_short(st.session_state.quiz_user_answer or "", r["answer"]):
                        st.success(
                            f"✅ Correct! +{POINTS.get(r['kind'], 0)} pts · "
                            f"Official answer: **{r['answer']}**"
                        )
                    else:
                        st.error(
                            f"❌ You wrote **{st.session_state.quiz_user_answer}** · "
                            f"Official answer: **{r['answer']}**"
                        )
                        if st.button(
                            "I was right — give me the point",
                            key=f"override_{idx}",
                            help="Manual override if the fuzzy match was too strict",
                        ):
                            pts = POINTS.get(r["kind"], 0)
                            last["correct"] = True
                            last["points"] = pts
                            # Mirror the correction to the shared leaderboard:
                            # undo the previous wrong attempt and record a correct one.
                            try:
                                scores.record_attempt(
                                    user=st.session_state.user_name,
                                    topic=r["topic"],
                                    correct=True,
                                    points=pts,
                                )
                                # The original wrong attempt was already counted —
                                # subtract 1 attempt to avoid double-counting.
                                data = scores.load()
                                u = data["users"].get(st.session_state.user_name)
                                if u:
                                    u["attempts"] = max(0, u["attempts"] - 1)
                                    t = u["by_topic"].get(r["topic"])
                                    if t:
                                        t["attempts"] = max(0, t["attempts"] - 1)
                                    scores._atomic_save(data)
                            except Exception:
                                pass
                            st.rerun()

        c_bot = st.columns([1, 1, 1])
        if c_bot[0].button("⟵ Previous", disabled=idx == 0, use_container_width=True):
            st.session_state.fc_idx = max(0, idx - 1)
            st.session_state.quiz_submitted = False
            st.session_state.quiz_user_answer = None
            st.rerun()
        if c_bot[1].button("⏭ Skip (don't count)", use_container_width=True, disabled=idx >= n - 1):
            st.session_state.fc_idx = min(n - 1, idx + 1)
            st.session_state.quiz_submitted = False
            st.session_state.quiz_user_answer = None
            st.rerun()
        if c_bot[2].button(
            "Next question ⟶",
            use_container_width=True,
            disabled=idx >= n - 1 or not st.session_state.quiz_submitted,
        ):
            st.session_state.fc_idx = min(n - 1, idx + 1)
            st.session_state.quiz_submitted = False
            st.session_state.quiz_user_answer = None
            st.rerun()

        # ---------- end-of-deck summary ----------
        if idx == n - 1 and st.session_state.quiz_submitted:
            st.markdown("---")
            st.markdown("## 🏁 Deck complete!")
            s = st.columns(4)
            s[0].metric("Final NSB score", f"{points_earned} pts")
            s[1].metric("Correct", f"{correct}/{attempted}")
            s[2].metric("Accuracy", f"{pct:.0f}%")
            s[3].metric("Best streak", f"🏆 {best_streak}")

        # ---------- review wrong answers ----------
        wrong = [h for h in hist if not h["correct"]]
        if wrong:
            with st.expander(f"📝 Review wrong answers ({len(wrong)})"):
                for i, h in enumerate(wrong, 1):
                    st.markdown(
                        f"**{i}. [{h['topic']} · {h['kind']}]** "
                        f"{h['question']}\n\n"
                        f"Your answer: `{h['user_answer']}`  →  "
                        f"Correct: **{h['official_answer']}**"
                    )
                    st.caption(f"from {h['source']} · {h.get('round_label','')}")
                    st.divider()
                # CSV export
                import csv, io
                buf = io.StringIO()
                w = csv.DictWriter(buf, fieldnames=["topic","subtopic","kind","format","question","user_answer","official_answer","source","round_label"])
                w.writeheader()
                for h in wrong:
                    w.writerow({k: h.get(k, "") for k in w.fieldnames})
                st.download_button(
                    "Download wrong answers (CSV)",
                    buf.getvalue(),
                    file_name="nsb_wrong_answers.csv",
                    mime="text/csv",
                )

# ---------------------------- admin dashboard ----------------------------
if ADMIN_PASSWORD:
    with st.sidebar:
        st.markdown("---")
        with st.expander("👩‍🏫 Coach / admin"):
            pw = st.text_input("Admin password", type="password", key="admin_pw")
            if pw and pw == ADMIN_PASSWORD:
                hist = st.session_state.quiz_history
                if not hist:
                    st.info("No quiz attempts yet in this session.")
                else:
                    from collections import Counter as _C
                    import csv as _csv, io as _io

                    users = _C(h["user"] for h in hist)
                    st.markdown(f"**{len(hist)}** quiz attempts in this session · {len(users)} user(s)")
                    for u, n in users.most_common():
                        uh = [h for h in hist if h["user"] == u]
                        c = sum(1 for h in uh if h["correct"])
                        pts = sum(h["points"] for h in uh if h["correct"])
                        pct = (c / len(uh) * 100) if uh else 0
                        st.markdown(f"• **{u}** — {c}/{len(uh)} correct ({pct:.0f}%) · {pts} NSB pts")

                    # CSV export
                    buf = _io.StringIO()
                    cols = ["user", "at", "topic", "subtopic", "kind", "format",
                            "correct", "points", "user_answer", "official_answer",
                            "question", "source", "round_label"]
                    w = _csv.DictWriter(buf, fieldnames=cols)
                    w.writeheader()
                    for h in hist:
                        w.writerow({k: h.get(k, "") for k in cols})
                    st.download_button(
                        "Download full log (CSV)",
                        buf.getvalue(),
                        file_name=f"nsb_log_{time.strftime('%Y%m%d_%H%M')}.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )

                st.markdown("---")
                st.markdown("**🏆 Team leaderboard controls**")
                kid_rows, _ = scores.leaderboard_rows(KNOWN_KIDS)
                total_pts = sum(r["points"] for r in kid_rows)
                total_qs  = sum(r["attempts"] for r in kid_rows)
                st.caption(f"Currently tracking {len(kid_rows)} kids · "
                           f"{total_qs} Quiz attempts · {total_pts} NSB pts")
                if st.button("🧹 Reset team leaderboard", type="secondary",
                             help="Nukes all team scores. Use only when starting a new study week."):
                    scores.reset_all()
                    st.success("Leaderboard cleared.")
                    st.rerun()
            elif pw:
                st.error("Wrong password")

# ---------------------------- footer / watermark ----------------------------
st.markdown("---")
st.caption(
    f"👤 {st.session_state.user_name} · "
    f"Session {st.session_state.sid} · "
    f"{time.strftime('%Y-%m-%d %H:%M:%S')} · "
    f"page {st.session_state.page}/{total_pages} · "
    f"source PDFs: science.osti.gov NSB Middle-School Sample Questions"
)

# ---------------------------- deterrents (JS) ----------------------------
# Block Ctrl+P / Ctrl+S / right-click. Deterrent only; screenshots still work.
st.markdown(
    """
    <style>
      @media print { body { display: none !important; } }
    </style>
    <script>
      document.addEventListener('contextmenu', e => e.preventDefault());
      document.addEventListener('keydown', e => {
        const k = (e.key || '').toLowerCase();
        if ((e.metaKey || e.ctrlKey) && (k === 'p' || k === 's' || k === 'u')) {
          e.preventDefault();
        }
      });
    </script>
    """,
    unsafe_allow_html=True,
)
