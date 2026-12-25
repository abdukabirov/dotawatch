from __future__ import annotations

import time

from config import (
    ACTIVE_LEAGUE_LOOKBACK_DAYS,
    LIVE_MATCHES_FETCH_LIMIT,
    RECENT_MATCHES_FETCH_LIMIT,
    SAFETY_MATCHES_FETCH_LIMIT,
    TIER1_LEAGUES,
    is_allowed_tier1_league,
    resolve_tier1_league_name,
)
from opendota_discovery import get_leagues, get_live_league_matches, get_recent_pro_matches
from src.bot.runtime_state import state
from storage import get_sent_set, get_tracked_live_matches

PROCESS_STARTED_AT = int(time.time())
RECOVERY_STARTUP_GRACE_SECONDS = 5 * 60
RECENT_FINISHED_SAFETY_LOOKBACK_SECONDS = 4 * 60 * 60


def _as_int(value, default: int = 0) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return int(text)
            except ValueError:
                pass
    return default


def _dict_rows(rows) -> list[dict]:
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def get_active_tier1_league_ids() -> set[int]:
    league_ids = set(TIER1_LEAGUES)
    for league in _dict_rows(get_leagues()):
        tier = str(league.get("tier") or "").strip().lower()
        league_id = _as_int(league.get("leagueid"))
        league_name = str(league.get("name") or "")
        if league_id > 0 and tier in {"professional", "premium"}:
            if is_allowed_tier1_league(league_id, league_name):
                league_ids.add(league_id)
    for match in _dict_rows(get_recent_pro_matches(league_ids, take=RECENT_MATCHES_FETCH_LIMIT)):
        league_id = _as_int(match.get("leagueid"))
        if league_id > 0 and is_allowed_tier1_league(league_id, match.get("league_name") or ""):
            league_ids.add(league_id)
    return league_ids


def get_recent_configured_matches() -> list[dict]:
    cutoff = int(time.time()) - ACTIVE_LEAGUE_LOOKBACK_DAYS * 24 * 60 * 60
    live_ids = {_as_int(match.get("match_id")) for match in get_live_configured_matches()}
    matches = get_recent_pro_matches(get_active_tier1_league_ids(), take=RECENT_MATCHES_FETCH_LIMIT)
    normalized = []
    for match in _dict_rows(matches):
        match_id = _as_int(match.get("match_id"))
        if match_id <= 0:
            continue
        if _as_int(match.get("start_time")) < cutoff:
            continue
        if match_id in live_ids:
            continue
        match["league_name"] = resolve_tier1_league_name(match.get("leagueid"), match.get("league_name"))
        normalized.append(match)
    return normalized


def get_raw_configured_live_rows() -> list[dict] | None:
    league_ids = get_active_tier1_league_ids()
    live_matches = get_live_league_matches(league_ids, take=LIVE_MATCHES_FETCH_LIMIT)
    if not isinstance(live_matches, list):
        return None
    rows = []
    for match in live_matches:
        if not isinstance(match, dict):
            continue
        match["league_name"] = resolve_tier1_league_name(match.get("leagueid"), match.get("league_name"))
        rows.append(match)
    return rows


def filter_current_live_matches(live_matches: list[dict]) -> list[dict]:
    now = int(time.time())
    filtered = []
    for match in _dict_rows(live_matches):
        if _as_int(match.get("match_id")) <= 0:
            continue
        deactivate_time = _as_int(match.get("deactivate_time"))
        last_update_time = _as_int(match.get("last_update_time"))
        if deactivate_time:
            continue
        if last_update_time and now - last_update_time > 15 * 60:
            continue
        filtered.append(match)
    return filtered


def get_finished_tracked_matches(current_live_ids: set[int]) -> list[dict]:
    """Candidates only. Confirm finality after the per-cycle limit is applied."""
    finished = []
    for match_id, match in get_tracked_live_matches(state).items():
        if match_id <= 0 or not isinstance(match, dict) or match_id in current_live_ids:
            continue
        finished.append(dict(match, match_id=match_id))
    return finished


def get_recently_deactivated_matches(raw_live_rows: list[dict] | None = None) -> list[dict]:
    now = int(time.time())
    sent = get_sent_set(state)
    tracked = get_tracked_live_matches(state)
    recovered = []
    rows = raw_live_rows if raw_live_rows is not None else (get_raw_configured_live_rows() or [])
    for match in _dict_rows(rows):
        match_id = _as_int(match.get("match_id"))
        if match_id <= 0 or match_id in sent or match_id in tracked:
            continue
        deactivate_time = _as_int(match.get("deactivate_time"))
        if not deactivate_time:
            continue
        if deactivate_time < PROCESS_STARTED_AT - RECOVERY_STARTUP_GRACE_SECONDS:
            continue
        if deactivate_time <= now and now - deactivate_time > 2 * 60 * 60:
            continue
        recovered.append(dict(match, match_id=match_id))
    recovered.sort(key=lambda item: _as_int(item.get("deactivate_time")), reverse=True)
    return recovered


def get_recent_finished_safety_matches(current_live_ids: set[int] | None = None) -> list[dict]:
    now = int(time.time())
    sent = get_sent_set(state)
    tracked = get_tracked_live_matches(state)
    live_ids = set()
    for value in current_live_ids or set():
        match_id = _as_int(value)
        if match_id > 0:
            live_ids.add(match_id)
    candidates = []

    recent = get_recent_pro_matches(get_active_tier1_league_ids(), take=SAFETY_MATCHES_FETCH_LIMIT)
    for match in _dict_rows(recent):
        match_id = _as_int(match.get("match_id"))
        if match_id <= 0:
            continue
        if match_id in sent or match_id in tracked or match_id in live_ids:
            continue

        start_time = _as_int(match.get("start_time"))
        if not start_time or now - start_time > RECENT_FINISHED_SAFETY_LOOKBACK_SECONDS:
            continue
        if start_time < PROCESS_STARTED_AT - RECOVERY_STARTUP_GRACE_SECONDS:
            continue

        league_id = _as_int(match.get("leagueid"))
        if not is_allowed_tier1_league(league_id, match.get("league_name") or ""):
            continue

        match["league_name"] = resolve_tier1_league_name(league_id, match.get("league_name"))
        candidates.append(match)

    candidates.sort(key=lambda item: _as_int(item.get("start_time")), reverse=True)
    return candidates


def get_live_configured_matches() -> list[dict]:
    return filter_current_live_matches(get_raw_configured_live_rows() or [])
