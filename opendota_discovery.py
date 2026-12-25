import json
import logging
import os
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from urllib3.exceptions import InvalidHeader
from urllib3.util import Retry

from config import OPENDOTA_API_KEY, STATE_FILE, is_allowed_tier1_league
from src.core import shared_http

logger = logging.getLogger(__name__)

OPENDOTA_PRO_MATCHES = "https://api.opendota.com/api/proMatches"
OPENDOTA_LIVE = "https://api.opendota.com/api/live"
OPENDOTA_MATCH = "https://api.opendota.com/api/matches/{match_id}"
OPENDOTA_TEAM = "https://api.opendota.com/api/teams/{team_id}"
OPENDOTA_PLAYER = "https://api.opendota.com/api/players/{account_id}"
OPENDOTA_LEAGUE_MATCHES = "https://api.opendota.com/api/leagues/{league_id}/matches"
OPENDOTA_LEAGUES = "https://api.opendota.com/api/leagues"

OPENDOTA_429_COOLDOWN_SECONDS = int(os.getenv("OPENDOTA_429_COOLDOWN_SECONDS", "300"))
OPENDOTA_TRANSIENT_COOLDOWN_SECONDS = 120
OPENDOTA_REQUEST_TIMEOUT = (3, 10)
OPENDOTA_PRO_MATCHES_TTL_SECONDS = int(os.getenv("OPENDOTA_PRO_MATCHES_TTL_SECONDS", "900"))
OPENDOTA_LEAGUE_MATCHES_TTL_SECONDS = int(os.getenv("OPENDOTA_LEAGUE_MATCHES_TTL_SECONDS", "1800"))
OPENDOTA_LEAGUES_TTL_SECONDS = int(os.getenv("OPENDOTA_LEAGUES_TTL_SECONDS", "86400"))
OPENDOTA_TEAM_TTL_SECONDS = int(os.getenv("OPENDOTA_TEAM_TTL_SECONDS", "86400"))
OPENDOTA_PLAYER_TTL_SECONDS = int(os.getenv("OPENDOTA_PLAYER_TTL_SECONDS", "86400"))
OPENDOTA_MATCH_404_RETRY_SECONDS = int(os.getenv("OPENDOTA_MATCH_404_RETRY_SECONDS", "300"))
OPENDOTA_MATCH_ERROR_RETRY_SECONDS = int(os.getenv("OPENDOTA_MATCH_ERROR_RETRY_SECONDS", "180"))
# A quota applies to all endpoints; a transport error only affects one endpoint.
_opendota_blocked_until = 0.0
_endpoint_cooldowns: dict[str, float] = {}
_opendota_last_status: dict[str, dict] = {}
_persistent_lookup_cache_loaded = False
_persistent_lookup_cache: dict[str, dict[str, dict]] = {
    "teams": {},
    "players": {},
    "pro_matches": {},
    "league_matches": {},
    "leagues": {},
}
_match_retry_after: dict[int, int] = {}
_state_lock = RLock()


def _coerce_int(value, default=None):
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


def _text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if type(value) is int:
        return str(value)
    return ""


def _wanted_ids(values) -> set[int]:
    if values is None or isinstance(values, (str, bytes)):
        return set()
    try:
        iterator = iter(values)
    except TypeError:
        return set()
    wanted = set()
    for value in iterator:
        parsed = _coerce_int(value)
        if parsed is not None and parsed > 0:
            wanted.add(parsed)
    return wanted


def _field_int(row: dict, key: str, default: int = 0):
    raw = row.get(key)
    if raw is None or raw == "":
        return default
    return _coerce_int(raw)


def _live_int(row: dict, key: str, default: int = 0) -> int:
    raw = row.get(key)
    if raw is None or raw == "":
        return default
    parsed = _coerce_int(raw)
    if parsed is None:
        raise ValueError(f"Invalid integer field {key}")
    return parsed


def _lookup_cache_path() -> Path:
    return Path(STATE_FILE).parent / "opendota_lookup_cache.json"


def _load_persistent_lookup_cache() -> None:
    global _persistent_lookup_cache_loaded, _persistent_lookup_cache
    with _state_lock:
        if _persistent_lookup_cache_loaded:
            return
        _persistent_lookup_cache_loaded = True
        path = _lookup_cache_path()
        if not path.exists():
            return
        try:
            with path.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except (ValueError, OSError) as exc:
            logger.warning("Could not load OpenDota lookup cache (%s)", type(exc).__name__)
            return
        if not isinstance(data, dict):
            return
        teams = data.get("teams") if isinstance(data.get("teams"), dict) else {}
        players = data.get("players") if isinstance(data.get("players"), dict) else {}
        pro_matches = data.get("pro_matches") if isinstance(data.get("pro_matches"), dict) else {}
        league_matches = data.get("league_matches") if isinstance(data.get("league_matches"), dict) else {}
        leagues = data.get("leagues") if isinstance(data.get("leagues"), dict) else {}
        _persistent_lookup_cache = {
            "teams": teams,
            "players": players,
            "pro_matches": pro_matches,
            "league_matches": league_matches,
            "leagues": leagues,
        }


def _save_persistent_lookup_cache() -> None:
    with _state_lock:
        path = _lookup_cache_path()
        tmp_path = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=path.parent,
                prefix=path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = Path(f.name)
                json.dump(_persistent_lookup_cache, f, ensure_ascii=False, indent=2)
            tmp_path.replace(path)
        except (ValueError, OSError, TypeError) as exc:
            logger.warning("Could not save OpenDota lookup cache (%s)", type(exc).__name__)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _cached_payload(kind: str, key: str | int, ttl_seconds: int) -> object | None:
    _load_persistent_lookup_cache()
    with _state_lock:
        bucket = _persistent_lookup_cache.get(kind)
        if not isinstance(bucket, dict):
            return None
        payload = bucket.get(str(key))
        if not isinstance(payload, dict):
            return None
        updated_at = payload.get("updated_at")
        if type(updated_at) is int and 0 <= int(time.time()) - updated_at < ttl_seconds:
            return deepcopy(payload.get("data"))
        return None


def _stale_payload(kind: str, key: str | int) -> tuple[object | None, int]:
    _load_persistent_lookup_cache()
    with _state_lock:
        bucket = _persistent_lookup_cache.get(kind)
        if not isinstance(bucket, dict):
            return None, 0
        payload = bucket.get(str(key))
        if not isinstance(payload, dict):
            return None, 0
        updated_at = payload.get("updated_at")
        if type(updated_at) is not int or updated_at <= 0:
            return None, 0
        age_seconds = max(0, int(time.time()) - updated_at)
        return deepcopy(payload.get("data")), age_seconds


def _remember_payload(kind: str, key: str | int, data: object, max_items: int = 500) -> None:
    _load_persistent_lookup_cache()
    with _state_lock:
        bucket = _persistent_lookup_cache.get(kind)
        if not isinstance(bucket, dict):
            bucket = {}
            _persistent_lookup_cache[kind] = bucket
        bucket[str(key)] = {"updated_at": int(time.time()), "data": deepcopy(data)}
        if len(bucket) > max_items:
            for old_key in list(bucket.keys())[: len(bucket) - max_items]:
                bucket.pop(old_key, None)
        _save_persistent_lookup_cache()


def _endpoint_name(url: str) -> str:
    path = urlsplit(url).path.removeprefix("/api/")
    if path.startswith("leagues/") and path.endswith("/matches"):
        return "league_matches"
    return path.partition("/")[0] or "unknown"


def _with_api_key(url: str) -> str:
    if not OPENDOTA_API_KEY:
        return url
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("api_key", OPENDOTA_API_KEY)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def get_opendota_health() -> dict:
    with _state_lock:
        now = time.time()
        blocked_until = float(_opendota_blocked_until or 0)
        endpoint_cooldowns = {
            str(name): int(until)
            for name, until in _endpoint_cooldowns.items()
            if until > now
        }
        last_status = deepcopy(_opendota_last_status)
    return {
        "blocked": blocked_until > now,
        "blocked_until": int(blocked_until) if blocked_until > now else 0,
        "blocked_remaining_seconds": max(0, int(blocked_until - now)),
        "endpoint_cooldowns": endpoint_cooldowns,
        "last_status": last_status,
    }


def _get_json(url: str):
    global _opendota_blocked_until

    endpoint = _endpoint_name(url)
    safe_url = url.partition("?")[0]
    with _state_lock:
        now = time.time()
        blocked_until = max(
            float(_opendota_blocked_until or 0),
            float(_endpoint_cooldowns.get(endpoint, 0) or 0),
        )
        if blocked_until > now:
            _opendota_last_status[endpoint] = {
                "status": "cooldown",
                "url": safe_url,
                "time": int(now),
                "blocked_until": int(blocked_until),
            }
            logger.info(
                "OpenDota cooldown active for %ss; skipped %s",
                int(blocked_until - now),
                endpoint,
            )
            return None

    response = shared_http.get(_with_api_key(url), timeout=OPENDOTA_REQUEST_TIMEOUT)
    status_code = response.status_code if response is not None else None
    if status_code != 200:
        status = status_code if status_code is not None else "request_error"
        cooldown_seconds = 0
        if status_code == 429:
            cooldown_seconds = max(60, min(OPENDOTA_429_COOLDOWN_SECONDS, 10 * 60))
        elif status_code is None or 500 <= status_code < 600:
            cooldown_seconds = OPENDOTA_TRANSIENT_COOLDOWN_SECONDS
        else:
            logger.warning("OpenDota returned HTTP %s for %s", status_code, endpoint)
            with _state_lock:
                _opendota_last_status[endpoint] = {
                    "status": status,
                    "url": safe_url,
                    "time": int(time.time()),
                }
            return None

        if status_code in (429, 503):
            try:
                retry_after = Retry().get_retry_after(response)
            except (InvalidHeader, TypeError, ValueError, OverflowError):
                retry_after = None
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                minimum = 60 if status_code == 429 else OPENDOTA_TRANSIENT_COOLDOWN_SECONDS
                cooldown_seconds = max(minimum, retry_after)

        now = time.time()
        until = now + cooldown_seconds
        endpoint_status = {
            "status": status,
            "url": safe_url,
            "time": int(now),
            "blocked_until": int(until),
        }
        with _state_lock:
            _opendota_last_status[endpoint] = endpoint_status
            if status_code == 429:
                _opendota_blocked_until = max(float(_opendota_blocked_until or 0), until)
            else:
                _endpoint_cooldowns[endpoint] = max(
                    float(_endpoint_cooldowns.get(endpoint, 0) or 0), until
                )
        logger.warning("OpenDota unavailable for %s (%s); retrying after %ss", endpoint, status, int(cooldown_seconds))
        return None

    try:
        data = response.json()
    except ValueError:
        with _state_lock:
            _opendota_last_status[endpoint] = {
                "status": "invalid_json",
                "url": safe_url,
                "time": int(time.time()),
            }
        logger.warning("OpenDota returned invalid JSON for %s", endpoint)
        return None
    with _state_lock:
        _opendota_last_status[endpoint] = {
            "status": 200,
            "url": safe_url,
            "time": int(time.time()),
        }
    return data


def get_leagues() -> list[dict]:
    rows = _cached_payload("leagues", "latest", OPENDOTA_LEAGUES_TTL_SECONDS)
    if not isinstance(rows, list):
        rows = _get_json(OPENDOTA_LEAGUES) or []
        if isinstance(rows, list) and rows:
            _remember_payload("leagues", "latest", rows, max_items=1)
    return rows if isinstance(rows, list) else []


def get_cached_pro_matches(league_id: int) -> list[dict]:
    """Read recent results without triggering another request during a bot cycle."""
    wanted = _coerce_int(league_id)
    if wanted is None or wanted <= 0:
        return []
    rows = _cached_payload("pro_matches", "latest", OPENDOTA_PRO_MATCHES_TTL_SECONDS)
    if not isinstance(rows, list):
        return []
    return [
        row for row in rows
        if isinstance(row, dict) and _coerce_int(row.get("leagueid")) == wanted
    ]


def get_recent_pro_matches(league_ids: set[int] | list[int], take: int = 50) -> list[dict]:
    wanted = _wanted_ids(league_ids)
    if not wanted:
        return []

    rows = _cached_payload("pro_matches", "latest", OPENDOTA_PRO_MATCHES_TTL_SECONDS)
    if not isinstance(rows, list):
        rows = _get_json(OPENDOTA_PRO_MATCHES) or []
        if isinstance(rows, list) and rows:
            _remember_payload("pro_matches", "latest", rows, max_items=1)

    if not isinstance(rows, list):
        return []
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        league_id = _field_int(row, "leagueid", 0)
        match_id = _field_int(row, "match_id", 0)
        start_time = _field_int(row, "start_time", 0)
        if league_id is None or match_id is None or start_time is None:
            continue
        league_name = _text(row.get("league_name"))
        if league_id not in wanted and not is_allowed_tier1_league(league_id, league_name):
            continue
        if match_id <= 0:
            continue
        matches.append(
            {
                "match_id": match_id,
                "leagueid": league_id,
                "league_name": league_name,
                "start_time": start_time,
                "radiant_name": _text(row.get("radiant_name")) or "Radiant",
                "dire_name": _text(row.get("dire_name")) or "Dire",
                **{key: row[key] for key in (
                    "series_id", "series_type", "radiant_team_id", "dire_team_id",
                    "radiant_score", "dire_score", "radiant_win", "duration",
                ) if key in row},
            }
        )

    matches.sort(key=lambda item: _coerce_int(item.get("start_time"), 0) or 0, reverse=True)
    take = _coerce_int(take, 50)
    if take is None or take < 0:
        take = 0
    return matches[:take]


def get_live_league_matches(league_ids: set[int] | list[int], take: int = 50) -> list[dict] | None:
    """None means no trustworthy live snapshot. Only a successful list can be empty."""
    wanted = _wanted_ids(league_ids)
    if not wanted:
        return []

    rows = _get_json(OPENDOTA_LIVE)
    if not isinstance(rows, list):
        return None
    try:
        return _live_rows(rows, wanted, take)
    except (TypeError, ValueError, OverflowError):
        logger.warning("OpenDota live response contains invalid identifiers or statistics")
        return None


def _live_rows(rows: list, wanted: set[int], take: int) -> list[dict] | None:
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        match_id = _live_int(row, "match_id", 0)
        if match_id <= 0:
            return None
        league_id = _live_int(row, "league_id", 0)
        league_name = (
            _text(row.get("league_name"))
            or _text(row.get("league_name_raw"))
            or _text(row.get("league"))
        )
        if league_id not in wanted and not is_allowed_tier1_league(league_id, league_name):
            continue

        def scores(key: str):
            raw = row.get(key)
            if raw is None or raw == "":
                return None
            parsed = _coerce_int(raw)
            if parsed is None:
                raise ValueError(f"Invalid score field {key}")
            return parsed

        raw_players = row.get("players")
        players = (
            [player for player in raw_players if isinstance(player, dict)]
            if isinstance(raw_players, list)
            else []
        )
        matches.append(
            {
                "match_id": match_id,
                "leagueid": league_id,
                "league_name": league_name,
                "start_time": _live_int(row, "activate_time", 0),
                "game_time": _live_int(row, "game_time", 0),
                "last_update_time": _live_int(row, "last_update_time", 0),
                "deactivate_time": _live_int(row, "deactivate_time", 0),
                "radiant_name": _text(row.get("team_name_radiant")) or "Radiant",
                "dire_name": _text(row.get("team_name_dire")) or "Dire",
                "radiant_score": scores("radiant_score"),
                "dire_score": scores("dire_score"),
                "series_id": row.get("series_id"),
                "series_type": row.get("series_type"),
                "radiant_team_id": _live_int(row, "team_id_radiant", 0),
                "dire_team_id": _live_int(row, "team_id_dire", 0),
                "radiant_logo_id": _text(row.get("team_logo_radiant")),
                "dire_logo_id": _text(row.get("team_logo_dire")),
                "players": players,
            }
        )

    matches.sort(key=lambda item: _coerce_int(item.get("start_time"), 0) or 0, reverse=True)
    take = _coerce_int(take, 50)
    if take is None or take < 0:
        take = 0
    return matches[:take]


def get_match_snapshot(match_id: int) -> dict:
    match_id = _coerce_int(match_id)
    if match_id is None or match_id <= 0:
        return {}
    now = int(time.time())
    with _state_lock:
        retry_after = _coerce_int(_match_retry_after.get(match_id), 0) or 0
        if retry_after > now:
            _opendota_last_status["matches"] = {
                "status": "retry_wait",
                "url": OPENDOTA_MATCH.format(match_id=match_id),
                "time": now,
                "retry_after": retry_after,
            }
            return {}

    data = _get_json(OPENDOTA_MATCH.format(match_id=match_id)) or {}
    with _state_lock:
        status = (_opendota_last_status.get("matches") or {}).get("status")
        if isinstance(data, dict) and data and _coerce_int(data.get("match_id", match_id)) == match_id:
            _match_retry_after.pop(match_id, None)
            return data
        if status == 404:
            _match_retry_after[match_id] = int(time.time()) + OPENDOTA_MATCH_404_RETRY_SECONDS
        elif status not in (200, None, "cooldown"):
            _match_retry_after[match_id] = int(time.time()) + OPENDOTA_MATCH_ERROR_RETRY_SECONDS
    return {}


def get_league_matches(league_id: int, *, refresh: bool = False) -> list[dict]:
    league_id = _coerce_int(league_id)
    if league_id is None or league_id <= 0:
        return []
    rows = None if refresh else _cached_payload(
        "league_matches", league_id, OPENDOTA_LEAGUE_MATCHES_TTL_SECONDS
    )
    if not isinstance(rows, list):
        rows = _get_json(OPENDOTA_LEAGUE_MATCHES.format(league_id=league_id))
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return []
        _remember_payload("league_matches", league_id, rows, max_items=100)
    return [deepcopy(row) for row in rows if isinstance(row, dict)]


def get_team_info(team_id: int) -> dict:
    team_id = _coerce_int(team_id)
    if team_id is None or team_id <= 0:
        return {}
    cached = _cached_payload("teams", team_id, OPENDOTA_TEAM_TTL_SECONDS)
    if isinstance(cached, dict):
        return deepcopy(cached)
    data = _get_json(OPENDOTA_TEAM.format(team_id=team_id)) or {}
    if not isinstance(data, dict) or not data or _coerce_int(data.get("team_id", team_id)) != team_id:
        stale, age_seconds = _stale_payload("teams", team_id)
        if isinstance(stale, dict) and stale:
            logger.warning("Using stale cached team info for team_id=%s, age=%ss", team_id, age_seconds)
            return deepcopy(stale)
        return {}
    payload = {
        "team_id": _coerce_int(data.get("team_id"), team_id) or team_id,
        "name": _text(data.get("name")),
        "tag": _text(data.get("tag")),
        "logo_url": _text(data.get("logo_url")),
    }
    _remember_payload("teams", team_id, payload, max_items=3000)
    return dict(payload)


def clear_opendota_memory_cache() -> None:
    global _persistent_lookup_cache_loaded
    with _state_lock:
        _persistent_lookup_cache_loaded = False
        for bucket in _persistent_lookup_cache.values():
            if isinstance(bucket, dict):
                bucket.clear()


def get_player_info(account_id: int) -> dict:
    account_id = _coerce_int(account_id)
    if account_id is None or account_id <= 0:
        return {}
    cached = _cached_payload("players", account_id, OPENDOTA_PLAYER_TTL_SECONDS)
    if isinstance(cached, dict):
        return deepcopy(cached)
    data = _get_json(OPENDOTA_PLAYER.format(account_id=account_id)) or {}
    if not isinstance(data, dict) or not isinstance(data.get("profile"), dict):
        stale, age_seconds = _stale_payload("players", account_id)
        if isinstance(stale, dict) and stale:
            logger.warning("Using stale cached player info for account_id=%s, age=%ss", account_id, age_seconds)
            return deepcopy(stale)
        return {}
    profile = data.get("profile") or {}
    payload = {
        "account_id": account_id,
        "personaname": _text(profile.get("personaname")),
        "name": _text(profile.get("name")),
        "steamid": _text(profile.get("steamid")),
    }
    _remember_payload("players", account_id, payload, max_items=3000)
    return dict(payload)
