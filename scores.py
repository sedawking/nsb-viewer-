"""Shared team leaderboard store (ephemeral file on the Streamlit host).

Lives at /tmp/nsb_leaderboard.json so all browser sessions share it.
Resets whenever the Streamlit Cloud container restarts (typically after
inactivity or a redeploy).

Schema:
    {
      "created": <unix ts of first write>,
      "users": {
        "<user name>": {
          "attempts": int,
          "correct":  int,
          "points":   int,
          "streak_current": int,
          "streak_best":    int,
          "first_seen":  <unix ts>,
          "last_update": <unix ts>,
          "by_topic": {
            "<topic>": {"attempts": int, "correct": int, "points": int}
          }
        }
      }
    }
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

LB_PATH = Path(os.environ.get("NSB_LB_PATH", "/tmp/nsb_leaderboard.json"))


def _empty() -> dict[str, Any]:
    return {"created": time.time(), "users": {}}


def load() -> dict[str, Any]:
    if not LB_PATH.exists():
        return _empty()
    try:
        data = json.loads(LB_PATH.read_text())
        data.setdefault("users", {})
        data.setdefault("created", time.time())
        return data
    except (json.JSONDecodeError, OSError):
        return _empty()


def _atomic_save(data: dict[str, Any]) -> None:
    LB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LB_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(LB_PATH)


def _user_bucket(data: dict[str, Any], user: str) -> dict[str, Any]:
    users = data.setdefault("users", {})
    if user not in users:
        users[user] = {
            "attempts": 0,
            "correct": 0,
            "points": 0,
            "streak_current": 0,
            "streak_best": 0,
            "first_seen": time.time(),
            "last_update": time.time(),
            "by_topic": {},
        }
    return users[user]


def record_attempt(user: str, topic: str, correct: bool, points: int) -> None:
    """Record a single quiz answer against the shared leaderboard."""
    if not user:
        return
    data = load()
    u = _user_bucket(data, user)
    u["attempts"] += 1
    if correct:
        u["correct"] += 1
        u["points"] += points
        u["streak_current"] += 1
        if u["streak_current"] > u["streak_best"]:
            u["streak_best"] = u["streak_current"]
    else:
        u["streak_current"] = 0
    u["last_update"] = time.time()

    t = u["by_topic"].setdefault(topic, {"attempts": 0, "correct": 0, "points": 0})
    t["attempts"] += 1
    if correct:
        t["correct"] += 1
        t["points"] += points

    _atomic_save(data)


def leaderboard_rows(known_kids: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Return (known_kid_rows, guest_rows), each sorted by points desc.

    Known kids always show up (even with 0 attempts) so the podium is visible
    from the start. Guests only show up once they've answered something.
    """
    data = load()
    users = data.get("users", {})
    known_set = set(known_kids or [])

    def row(name: str, u: dict | None) -> dict:
        u = u or {"attempts": 0, "correct": 0, "points": 0, "streak_best": 0, "last_update": 0}
        return {
            "name": name,
            "points": u.get("points", 0),
            "attempts": u.get("attempts", 0),
            "correct": u.get("correct", 0),
            "accuracy": (u.get("correct", 0) / u.get("attempts", 1) * 100) if u.get("attempts") else 0.0,
            "streak_best": u.get("streak_best", 0),
            "last_update": u.get("last_update", 0),
            "by_topic": u.get("by_topic", {}),
        }

    kid_rows = [row(k, users.get(k)) for k in (known_kids or [])]
    guest_rows = [row(name, u) for name, u in users.items() if name not in known_set]

    kid_rows.sort(key=lambda r: (-r["points"], -r["accuracy"], r["name"]))
    guest_rows.sort(key=lambda r: (-r["points"], -r["accuracy"], r["name"]))
    return kid_rows, guest_rows


def reset_all() -> None:
    """Coach-only nuke button. Wipes the shared leaderboard."""
    _atomic_save(_empty())


def created_at_iso() -> str:
    data = load()
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(data.get("created", time.time())))
