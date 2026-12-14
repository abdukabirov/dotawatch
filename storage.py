import json
import logging
import os
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Lock

from config import CHANNEL_ID, STATE_FILE

logger = logging.getLogger(__name__)
_save_lock = Lock()

DEFAULT_STATE = {
    "sent_matches": [],
    "previewed_matches": [],
    "announced_live_matches": [],
    "tracked_live_matches": {},
    "draft_cache": {},
    "match_posts": {},
    "deliveries": {},
}

DRAFT_CACHE_TTL_SECONDS = 24 * 60 * 60


def prune_draft_cache(state: dict, now: int | None = None, ttl_seconds: int = DRAFT_CACHE_TTL_SECONDS) -> None:
    cache = state.get("draft_cache")
    if not isinstance(cache, dict):
        state["draft_cache"] = {}
        return

    now = int(now or time.time())
    for key, payload in list(cache.items()):
        if not isinstance(payload, dict):
            cache.pop(key, None)
            continue

        updated_at = int(payload.get("updated_at") or 0)
        if updated_at and now - updated_at > ttl_seconds:
            cache.pop(key, None)


def _validate_state(data: dict) -> None:
    """Accept older ledgers, but never turn invalid publication history into empty lists."""
    if not isinstance(data, dict) or not data.keys() & DEFAULT_STATE.keys():
        raise ValueError("Unrecognized state file")
    for key in ("sent_matches", "previewed_matches", "announced_live_matches"):
        ids = data.get(key, [])
        if not isinstance(ids, list) or any(not str(i).isdecimal() or int(i) <= 0 for i in ids):
            raise ValueError(f"Invalid {key} history")
    for key in ("tracked_live_matches", "draft_cache", "match_posts", "deliveries"):
        entries = data.get(key, {})
        if not isinstance(entries, dict):
            raise ValueError(f"Invalid {key} mapping")
        for match_id, entry in entries.items():
            if not str(match_id).isdecimal() or int(match_id) <= 0 or not isinstance(entry, dict):
                raise ValueError(f"Invalid {key} entry")
            if key == "tracked_live_matches" and "match_id" in entry and str(entry["match_id"]) != str(match_id):
                raise ValueError("Tracked match ID mismatch")
            if key in ("match_posts", "deliveries"):
                for kind, record in entry.items():
                    if kind not in ("preview", "result") or not isinstance(record, dict):
                        raise ValueError(f"Invalid {key} record")
                    if key == "deliveries" and record.get("status") not in ("pending", "sending", "sent", "unknown"):
                        raise ValueError("Invalid delivery status")
                    if key == "match_posts" and not record.get("posted_at"):
                        raise ValueError("Missing publication timestamp")


def _read_state(path: Path) -> dict:
    with path.open("r", encoding="utf-8-sig") as f:
        data = json.load(f)
    _validate_state(data)
    return data


def load_state() -> dict:
    path = Path(STATE_FILE)
    state = deepcopy(DEFAULT_STATE)
    try:
        state.update(_read_state(path))
    except FileNotFoundError:
        if path.with_suffix(path.suffix + ".bak").exists():
            raise ValueError("Primary state missing with existing backup. Verify publication history before recovery.")
        return state
    for key in ("sent_matches", "previewed_matches", "announced_live_matches"):
        state[key] = [int(value) for value in state[key]]
    prune_draft_cache(state)
    return state


def _atomic_write(path: Path, data: dict) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)
    if os.name == "posix":
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def save_state(state: dict) -> None:
    with _save_lock:
        _save_state(state)


def _save_state(state: dict) -> None:
    path = Path(STATE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    _validate_state(state)
    prune_draft_cache(state)
    backup = path.with_suffix(path.suffix + ".bak")
    # A previous valid copy is useful for inspection, never an automatic rollback.
    if path.exists():
        _atomic_write(backup, _read_state(path))
    elif backup.exists():
        raise ValueError("Primary state disappeared, refusing to overwrite history")
    _atomic_write(path, state)


@contextmanager
def state_writer(state: dict):
    """Hold the single-writer lease across the entire bot/CLI lifetime, including Telegram I/O."""
    path = Path(STATE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Cannot acquire exclusive bot state lock") from exc
        current = load_state()
        state.clear()
        state.update(current)
        recovered = False
        for match_id, entries in state["deliveries"].items():
            for kind, attempt in entries.items():
                if attempt["status"] == "sending":
                    set_delivery_status(state, int(match_id), kind, "unknown")
                    logger.warning("Interrupted %s for match %s requires delivery review", kind, match_id)
                    recovered = True
        if recovered:
            save_state(state)
        yield


def delivery_status(state: dict, match_id: int, kind: str) -> str:
    key = str(int(match_id))
    attempt = state.get("deliveries", {}).get(key, {}).get(kind)
    if attempt:
        return attempt["status"]
    if has_match_posted(state, match_id, kind):
        return "sent"
    if kind == "result":
        sent = match_id in get_sent_set(state)
    else:
        sent = (match_id in get_previewed_set(state) or match_id in get_announced_live_set(state)
                or state.get("tracked_live_matches", {}).get(key, {}).get("preview_posted"))
    return "sent" if sent else "pending"


def set_delivery_status(state: dict, match_id: int, kind: str, status: str) -> None:
    record = state.setdefault("deliveries", {}).setdefault(str(int(match_id)), {})
    record[kind] = {"status": status, "updated_at": int(time.time()), "channel_id": CHANNEL_ID}


def get_sent_set(state: dict) -> set[int]:
    return {int(x) for x in state.get("sent_matches", [])}


def remember_sent_match(state: dict, match_id: int) -> None:
    sent = state.setdefault("sent_matches", [])
    if int(match_id) not in sent:
        sent.append(int(match_id))


def get_previewed_set(state: dict) -> set[int]:
    return {int(x) for x in state.get("previewed_matches", [])}


def remember_previewed_match(state: dict, match_id: int) -> None:
    previewed = state.setdefault("previewed_matches", [])
    if int(match_id) not in previewed:
        previewed.append(int(match_id))


def get_match_post_record(state: dict, match_id: int) -> dict:
    posts = state.get("match_posts") or {}
    payload = posts.get(str(int(match_id))) or {}
    return dict(payload) if isinstance(payload, dict) else {}


def has_match_posted(state: dict, match_id: int, kind: str) -> bool:
    record = get_match_post_record(state, match_id)
    posted = record.get(kind)
    return isinstance(posted, dict) and bool(posted.get("posted_at"))


def remember_match_post(state: dict, match_id: int, kind: str, details: dict, message_id: int | None = None) -> None:
    posts = state.setdefault("match_posts", {})
    key = str(int(match_id))
    record = dict(posts.get(key) or {})
    payload = {
        "posted_at": int(time.time()),
        "message_id": int(message_id) if message_id else None,
        "leagueid": int(details.get("leagueid") or details.get("league_id") or 0),
        "league_name": details.get("league_name") or "",
        "series_id": int(details.get("series_id") or 0),
        "series_type": details.get("series_type"),
        "best_of": details.get("best_of"),
        "game_number": details.get("game_number"),
        "radiant_name": details.get("radiant_name") or "",
        "dire_name": details.get("dire_name") or "",
        "radiant_team_id": int((details.get("radiant_team") or {}).get("id") or details.get("radiant_team_id") or 0),
        "dire_team_id": int((details.get("dire_team") or {}).get("id") or details.get("dire_team_id") or 0),
        "radiant_score": details.get("radiant_score"),
        "dire_score": details.get("dire_score"),
    }
    if kind == "result" and type(details.get("radiant_win")) is bool and details.get("start_time"):
        payload["start_time"] = int(details["start_time"])
        payload["radiant_win"] = details["radiant_win"]
    for field in ("series_score", "score_includes_current", "series_reliable"):
        if field in details:
            payload[field] = deepcopy(details[field])
    if kind in record:
        # Explicit story replays should preserve the prior Telegram message IDs.
        previous = dict(record[kind])
        payload["history"] = [*previous.pop("history", []), previous]
    record[kind] = payload
    posts[key] = record


def get_announced_live_set(state: dict) -> set[int]:
    return {int(x) for x in state.get("announced_live_matches", [])}


def remember_live_announcement(state: dict, match_id: int, max_items: int = 1000) -> None:
    announced = [int(x) for x in state.get("announced_live_matches", [])]
    if match_id not in announced:
        announced.append(int(match_id))
    state["announced_live_matches"] = announced[-max_items:]


def forget_live_announcement(state: dict, match_id: int) -> None:
    state["announced_live_matches"] = [
        int(x) for x in state.get("announced_live_matches", [])
        if int(x) != int(match_id)
    ]


def get_tracked_live_matches(state: dict) -> dict[int, dict]:
    tracked = state.get("tracked_live_matches") or {}
    normalized: dict[int, dict] = {}
    for match_id, payload in tracked.items():
        try:
            normalized[int(match_id)] = dict(payload or {})
        except Exception:
            continue
    return normalized


def upsert_tracked_live_match(state: dict, match_summary: dict) -> None:
    tracked = state.setdefault("tracked_live_matches", {})
    match_id = int(match_summary["match_id"])
    existing = dict(tracked.get(str(match_id)) or {})
    existing.update(match_summary)
    tracked[str(match_id)] = existing


def mark_tracked_live_preview_posted(state: dict, match_id: int) -> None:
    tracked = state.setdefault("tracked_live_matches", {})
    entry = tracked.get(str(int(match_id)))
    if entry is not None:
        entry["preview_posted"] = True


def remove_tracked_live_match(state: dict, match_id: int) -> None:
    tracked = state.setdefault("tracked_live_matches", {})
    tracked.pop(str(int(match_id)), None)


def get_cached_draft(state: dict, match_id: int) -> dict:
    cache = state.get("draft_cache") or {}
    payload = cache.get(str(int(match_id))) or {}
    return dict(payload) if isinstance(payload, dict) else {}


def remember_draft_cache(state: dict, match_id: int, players: list[dict], bans: list[dict], source: str = "", max_items: int = 500) -> None:
    if not players and not bans:
        return

    cache = state.setdefault("draft_cache", {})
    key = str(int(match_id))
    existing = dict(cache.get(key) or {})
    existing_players = existing.get("players") if isinstance(existing.get("players"), list) else []
    existing_bans = existing.get("bans") if isinstance(existing.get("bans"), list) else []

    if len(players or []) >= len(existing_players):
        existing["players"] = players or []
    if len(bans or []) >= len(existing_bans):
        existing["bans"] = bans or []
        existing["bans_source"] = source or existing.get("bans_source") or ""

    existing["updated_at"] = int(time.time())
    cache[key] = existing
    if len(cache) > max_items:
        for old_key in list(cache.keys())[: len(cache) - max_items]:
            cache.pop(old_key, None)
