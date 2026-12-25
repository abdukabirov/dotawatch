import logging
import os
import time
from threading import Lock
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from config import STEAM_API_KEY
from src.core import shared_http

logger = logging.getLogger(__name__)

STEAM_LIVE_LEAGUE_GAMES = "https://api.steampowered.com/IDOTA2Match_570/GetLiveLeagueGames/v1/"
STEAM_LIVE_CACHE_TTL_SECONDS = 20
STEAM_ERROR_COOLDOWN_SECONDS = int(os.getenv("STEAM_ERROR_COOLDOWN_SECONDS", "60"))
_live_cache = {"expires_at": 0.0, "games": []}
_steam_blocked_until = 0.0
_steam_last_status: dict[str, object] = {}
_state_lock = Lock()
_request_lock = Lock()


def _coerce_int(value, default: int = 0) -> int:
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


def _redact_steam_key(text: object) -> str:
    value = str(text)
    if STEAM_API_KEY:
        value = value.replace(STEAM_API_KEY, "[redacted]")
    try:
        parts = urlsplit(value)
        if parts.query:
            query = urlencode(
                (key, "[redacted]" if key.lower() == "key" else item_value)
                for key, item_value in parse_qsl(parts.query, keep_blank_values=True)
            )
            value = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    except Exception:
        pass
    return value


def has_steam_api_key() -> bool:
    return bool(STEAM_API_KEY)


def get_steam_health() -> dict:
    with _state_lock:
        now = time.time()
        blocked_until = float(_steam_blocked_until or 0)
        last_status = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in _steam_last_status.items()
        }
    return {
        "blocked": blocked_until > now,
        "blocked_until": int(blocked_until) if blocked_until > now else 0,
        "blocked_remaining_seconds": max(0, int(blocked_until - now)),
        "last_status": last_status,
    }


def _cached_games(now: float) -> list[dict] | None:
    with _state_lock:
        expires_at = float(_live_cache.get("expires_at") or 0)
        if now < expires_at:
            games = _live_cache.get("games")
            return [game for game in games if isinstance(game, dict)] if isinstance(games, list) else []
    return None


def _active_cooldown(now: float) -> float:
    with _state_lock:
        return float(_steam_blocked_until or 0) if _steam_blocked_until > now else 0.0


def get_live_league_games() -> list[dict]:
    global _steam_blocked_until
    if not STEAM_API_KEY:
        return []

    now = time.time()
    cached = _cached_games(now)
    if cached is not None:
        return cached
    blocked_until = _active_cooldown(now)
    if blocked_until:
        with _state_lock:
            _steam_last_status["live"] = {
                "status": "cooldown",
                "time": int(now),
                "blocked_until": int(blocked_until),
            }
        logger.info("Steam cooldown active for %ss; skipped live games", int(blocked_until - now))
        return []

    with _request_lock:
        now = time.time()
        cached = _cached_games(now)
        if cached is not None:
            return cached
        blocked_until = _active_cooldown(now)
        if blocked_until:
            with _state_lock:
                _steam_last_status["live"] = {
                    "status": "cooldown",
                    "time": int(now),
                    "blocked_until": int(blocked_until),
                }
            logger.info("Steam cooldown active for %ss; skipped live games", int(blocked_until - now))
            return []

        response = shared_http.get(
            STEAM_LIVE_LEAGUE_GAMES,
            params={"key": STEAM_API_KEY, "format": "json"},
            timeout=20,
        )
        if response is None:
            with _state_lock:
                _steam_blocked_until = time.time() + STEAM_ERROR_COOLDOWN_SECONDS
                _steam_last_status["live"] = {
                    "status": "request_error",
                    "time": int(time.time()),
                    "blocked_until": int(_steam_blocked_until),
                }
            logger.warning("Steam live request failed. Cooling down for %ss.", STEAM_ERROR_COOLDOWN_SECONDS)
            return []

        if response.status_code != 200:
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                try:
                    cooldown_seconds = int(retry_after) if retry_after else STEAM_ERROR_COOLDOWN_SECONDS
                except (TypeError, ValueError, OverflowError):
                    cooldown_seconds = STEAM_ERROR_COOLDOWN_SECONDS
                cooldown_seconds = max(30, min(cooldown_seconds, 10 * 60))
            elif response.status_code >= 500:
                cooldown_seconds = STEAM_ERROR_COOLDOWN_SECONDS
            else:
                cooldown_seconds = 0
            with _state_lock:
                if cooldown_seconds:
                    _steam_blocked_until = time.time() + cooldown_seconds
                _steam_last_status["live"] = {
                    "status": response.status_code,
                    "time": int(time.time()),
                    "blocked_until": int(_steam_blocked_until) if cooldown_seconds else 0,
                }
            logger.warning("Steam live returned HTTP %s", response.status_code)
            return []

        try:
            data = response.json()
        except ValueError:
            with _state_lock:
                _steam_last_status["live"] = {"status": "invalid_json", "time": int(time.time())}
            logger.warning("Steam live returned invalid JSON.")
            return []

        result = data.get("result") if isinstance(data, dict) else None
        raw_games = result.get("games") if isinstance(result, dict) else None
        if not isinstance(raw_games, list):
            with _state_lock:
                _steam_last_status["live"] = {"status": "invalid_payload", "time": int(time.time())}
            logger.warning("Steam live returned an unexpected payload.")
            return []

        games = [game for game in raw_games if isinstance(game, dict)]
        with _state_lock:
            _steam_last_status["live"] = {"status": 200, "time": int(time.time())}
            _live_cache["games"] = games
            _live_cache["expires_at"] = now + STEAM_LIVE_CACHE_TTL_SECONDS
        return list(games)


def get_live_league_game(match_id: int) -> dict:
    target = _coerce_int(match_id)
    if target <= 0:
        return {}
    for game in get_live_league_games():
        if isinstance(game, dict) and _coerce_int(game.get("match_id")) == target:
            return game
    return {}
