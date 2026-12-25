import logging
import time
from copy import deepcopy
from threading import RLock

from urllib3.exceptions import InvalidHeader
from urllib3.util import Retry

from config import STRATZ_TOKEN, TIER1_LEAGUES, is_allowed_tier1_league
from src.core import shared_http

logger = logging.getLogger(__name__)

STRATZ_GRAPHQL = "https://api.stratz.com/graphql"
DOTACONSTANTS_HEROES = "https://raw.githubusercontent.com/odota/dotaconstants/master/build/heroes.json"
DOTACONSTANTS_ITEMS = "https://raw.githubusercontent.com/odota/dotaconstants/master/build/items.json"
STRATZ_MIN_INTERVAL_SECONDS = 0.25
STRATZ_BLOCK_COOLDOWN_SECONDS = 300
MATCH_TTL_SECONDS = 90
CONSTANTS_TTL_SECONDS = 24 * 60 * 60

_match_cache: dict[int, tuple[float, dict]] = {}
_constants_cache: dict[str, tuple[float, dict]] = {}

_last_call_at = 0.0
_cooldown_until = 0.0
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


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


def _clean_text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _response_text(response) -> str:
    text = getattr(response, "text", "")
    return text if isinstance(text, str) else ""


def _response_header(response, name: str) -> str:
    headers = getattr(response, "headers", None)
    if not hasattr(headers, "get"):
        return ""
    try:
        value = headers.get(name)
    except Exception:
        return ""
    return value if isinstance(value, str) else ""


def has_stratz_token():
    return bool(STRATZ_TOKEN)


def _set_cooldown(seconds: float) -> None:
    global _cooldown_until
    with _state_lock:
        _cooldown_until = max(_cooldown_until, time.monotonic() + seconds)


def _wait_for_stratz_slot() -> bool:
    global _last_call_at
    with _state_lock:
        now = time.monotonic()
        if now < _cooldown_until:
            return False
        scheduled = max(now, _last_call_at + STRATZ_MIN_INTERVAL_SECONDS)
        _last_call_at = scheduled
        wait_seconds = scheduled - now
    if wait_seconds > 0:
        time.sleep(wait_seconds)
        with _state_lock:
            return time.monotonic() >= _cooldown_until
    return True


def stratz_graphql(query, variables=None):
    if not STRATZ_TOKEN:
        return None
    if not _wait_for_stratz_slot():
        return None

    response = shared_http.post_json(
        STRATZ_GRAPHQL,
        json_body={"query": query, "variables": variables or {}},
        headers={
            "Authorization": f"Bearer {STRATZ_TOKEN}",
            "User-Agent": "DotaWatchBot/2.1 contact:telegram:@dotawatch",
            "Accept": "application/json",
        },
        timeout=(3, 10),
    )
    if response is None:
        logger.warning("STRATZ request failed.")
        return None

    if response.status_code == 429:
        try:
            retry_after = Retry().get_retry_after(response)
        except (InvalidHeader, TypeError, ValueError, OverflowError):
            retry_after = None
        if not isinstance(retry_after, (int, float)) or retry_after <= 0:
            retry_after = 60
        retry_after = max(1, min(int(retry_after), 3600))
        _set_cooldown(retry_after)
        logger.warning("STRATZ rate limited. Cooling down for %ss.", retry_after)
        return None

    response_text = _response_text(response)
    if response.status_code == 403 and "different IP" in response_text:
        logger.warning("STRATZ token is locked to another IP. Create a new token on this server/PC.")
        _set_cooldown(STRATZ_BLOCK_COOLDOWN_SECONDS)
        return None

    if response.status_code == 403:
        content_type = _response_header(response, "content-type").lower()
        if "text/html" in content_type and "Just a moment" in response_text:
            logger.warning(
                "STRATZ request was blocked by Cloudflare challenge before GraphQL. "
                "Token may be valid, but this environment/IP cannot call api.stratz.com directly."
            )
            _set_cooldown(STRATZ_BLOCK_COOLDOWN_SECONDS)
            return None
        logger.warning("STRATZ returned HTTP 403. Cooling down for %ss.", STRATZ_BLOCK_COOLDOWN_SECONDS)
        _set_cooldown(STRATZ_BLOCK_COOLDOWN_SECONDS)
        return None

    if response.status_code != 200:
        logger.warning("STRATZ returned HTTP %s", response.status_code)
        return None

    try:
        data = response.json()
    except ValueError:
        logger.warning("STRATZ returned non-JSON response")
        return None

    if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
        logger.warning("STRATZ GraphQL response invalid or contains errors")
        return None

    return data.get("data")


def _fetch_constants_json(url: str):
    try:
        response = shared_http.get(url, timeout=(3, 10))
        if response is None:
            return {}
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("Constants fallback request failed (%s)", type(exc).__name__)
        return {}


def _constants(name, loader):
    with _state_lock:
        entry = _constants_cache.get(name)
        if entry and entry[0] > time.monotonic():
            return entry[1]
    data = loader()
    if data:
        with _state_lock:
            _constants_cache[name] = (time.monotonic() + CONSTANTS_TTL_SECONDS, data)
    return data


def get_hero_map():
    return _constants("heroes", _load_hero_map)


def _load_hero_map():
    query = """
    {
      constants {
        heroes {
          id
          shortName
          displayName
        }
      }
    }
    """
    data = stratz_graphql(query)
    constants = _dict_or_empty(_dict_or_empty(data).get("constants"))
    heroes = constants.get("heroes")
    hero_map = {}
    if isinstance(heroes, list):
        for hero in heroes:
            if not isinstance(hero, dict):
                continue
            hero_id = _stat(hero.get("id"))
            if not hero_id:
                continue
            hero_map[hero_id] = {
                "id": hero_id,
                "short_name": _clean_text(hero.get("shortName")),
                "display_name": _clean_text(hero.get("displayName")),
            }
    if hero_map:
        return hero_map

    fallback = _fetch_constants_json(DOTACONSTANTS_HEROES)
    for key, hero in fallback.items():
        if not isinstance(hero, dict):
            continue
        hero_id = _stat(hero.get("id", key))
        if not hero_id:
            continue
        name = _clean_text(hero.get("localized_name")) or _clean_text(hero.get("name"))
        short_name = _clean_text(hero.get("name")).replace("npc_dota_hero_", "")
        hero_map[hero_id] = {
            "id": hero_id,
            "short_name": short_name,
            "display_name": name,
        }
    return hero_map


def get_item_map():
    return _constants("items", _load_item_map)


def _load_item_map():
    query = """
    {
      constants {
        items {
          id
          shortName
          displayName
        }
      }
    }
    """
    data = stratz_graphql(query)
    constants = _dict_or_empty(_dict_or_empty(data).get("constants"))
    items = constants.get("items")
    item_map = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = _stat(item.get("id"))
            if not item_id:
                continue
            item_map[item_id] = {
                "id": item_id,
                "short_name": _clean_text(item.get("shortName")),
                "display_name": _clean_text(item.get("displayName")),
            }

    fallback = _fetch_constants_json(DOTACONSTANTS_ITEMS)
    for key, item in fallback.items():
        if not isinstance(item, dict):
            continue
        item_id = _stat(item.get("id", key))
        if not item_id:
            continue
        if item_id in item_map:
            continue
        short_name = _clean_text(item.get("name")) or (str(key) if key is not None else "")
        short_name = short_name.removeprefix("item_")
        item_map[item_id] = {
            "id": item_id,
            "short_name": short_name,
            "display_name": (
                _clean_text(item.get("dname"))
                or _clean_text(item.get("localized_name"))
                or _clean_text(item.get("name"))
            ),
        }
    return item_map


def _league_is_tier1(league):
    if not isinstance(league, dict):
        return False
    league_id = league.get("id")
    if league_id in (None, ""):
        league_id = league.get("leagueId")
    name = _clean_text(league.get("displayName")) or _clean_text(league.get("name"))
    return is_allowed_tier1_league(league_id, name)


def _preferred_player_name(steam_account):
    steam_account = _dict_or_empty(steam_account)
    pro = _dict_or_empty(steam_account.get("proSteamAccount"))
    return (
        _clean_text(pro.get("name"))
        or _clean_text(steam_account.get("name"))
        or "Anonymous"
    )


def _item_entry(item_id, item_map):
    if not isinstance(item_map, dict):
        return None
    item = item_map.get(_stat(item_id))
    if not isinstance(item, dict):
        return None
    return {
        "id": _stat(item.get("id")),
        "short_name": item.get("short_name") or "",
        "display_name": item.get("display_name") or "",
    }


def _player_buff_items(player, item_map):
    buffs = []
    if (_stat(player.get("aghanimsScepter")) or _stat(player.get("aghanims_scepter")) or 0) > 0:
        item = _item_entry(108, item_map)
        if item:
            buffs.append(item)
    if (_stat(player.get("aghanimsShard")) or _stat(player.get("aghanims_shard")) or 0) > 0:
        item = _item_entry(609, item_map)
        if item:
            buffs.append(item)
    if (_stat(player.get("moonshard")) or _stat(player.get("moonShard")) or 0) > 0:
        item = _item_entry(247, item_map)
        if item:
            buffs.append(item)
    return buffs


def get_live_matches():
    query = """
    {
      live {
        matches(request: { isCompleted: false, isLeague: true, take: 50 }) {
          matchId
          gameTime
          gameMinute
          gameState
          radiantScore
          direScore
          league { id name displayName }
          radiantTeam { id name tag logo }
          direTeam { id name tag logo }
        }
      }
    }
    """
    data = stratz_graphql(query)
    if not isinstance(data, dict):
        return None
    live = data.get("live")
    if not isinstance(live, dict):
        return None
    matches = live.get("matches")
    if not isinstance(matches, list):
        return None

    normalized = []
    for match in matches:
        if not isinstance(match, dict):
            continue
        league = _dict_or_empty(match.get("league"))
        if not _league_is_tier1(league):
            continue

        match_id = _stat(match.get("matchId"))
        if not match_id:
            match_id = _stat(match.get("id"))
        if not match_id:
            continue

        league_id = _stat(league.get("id"))
        if league_id is None:
            league_id = _stat(league.get("leagueId"))

        radiant = _dict_or_empty(match.get("radiantTeam"))
        dire = _dict_or_empty(match.get("direTeam"))
        game_time = _stat(match.get("gameTime"))
        if game_time is None:
            minute = _stat(match.get("gameMinute"))
            game_time = minute * 60 if minute is not None else 0
        normalized.append(
            {
                "match_id": match_id,
                "leagueid": league_id,
                "league_name": (
                    _clean_text(league.get("displayName"))
                    or _clean_text(league.get("name"))
                    or "Tier-1 Live"
                ),
                "radiant_name": (
                    _clean_text(radiant.get("name"))
                    or _clean_text(radiant.get("tag"))
                    or "Radiant"
                ),
                "dire_name": (
                    _clean_text(dire.get("name"))
                    or _clean_text(dire.get("tag"))
                    or "Dire"
                ),
                "radiant_team_id": _stat(radiant.get("id")),
                "dire_team_id": _stat(dire.get("id")),
                "radiant_score": _stat(match.get("radiantScore")),
                "dire_score": _stat(match.get("direScore")),
                "game_time": game_time,
                "game_state": match.get("gameState"),
            }
        )

    return normalized


def _stat(value) -> int | None:
    if isinstance(value, str):
        text = value.strip()
        if text.isdecimal():
            value = int(text)
        else:
            return None
    return value if type(value) is int and value >= 0 else None


def _side_kills(players: list[dict], side: bool) -> int | None:
    if len(players) != 10 or any(p.get("isRadiant") is None for p in players):
        return None
    kills = [p.get("kills") for p in players if p.get("isRadiant") is side]
    if len(kills) != 5 or None in kills:
        return None
    return sum(kills)


def normalize_match(match, league_name_override=None):
    if not isinstance(match, dict) or not match:
        return None

    hero_map = get_hero_map()
    if not isinstance(hero_map, dict):
        hero_map = {}
    item_map = get_item_map()
    if not isinstance(item_map, dict):
        item_map = {}
    radiant_team = _dict_or_empty(match.get("radiantTeam"))
    dire_team = _dict_or_empty(match.get("direTeam"))
    league = _dict_or_empty(match.get("league"))

    players = []
    raw_players = match.get("players")
    if not isinstance(raw_players, list):
        raw_players = []

    for idx, player in enumerate(raw_players):
        if not isinstance(player, dict):
            continue
        hero = _dict_or_empty(player.get("hero"))
        steam_account = _dict_or_empty(player.get("steamAccount"))
        side = player.get("isRadiant")

        items = []
        backpack = []
        for slot in range(6):
            entry = _item_entry(player.get(f"item{slot}Id"), item_map)
            if entry:
                items.append(entry)
        for slot in range(3):
            entry = _item_entry(player.get(f"backpack{slot}Id"), item_map)
            if entry:
                backpack.append(entry)
        neutral = _item_entry(player.get("neutral0Id"), item_map)
        additional_units = player.get("additional_units")

        players.append(
            {
                "index": idx,
                "isRadiant": side if isinstance(side, bool) else None,
                "hero_id": _stat(hero.get("id")),
                "hero_name": _clean_text(hero.get("displayName")),
                "hero_short_name": _clean_text(hero.get("shortName")),
                "kills": _stat(player.get("kills")),
                "deaths": _stat(player.get("deaths")),
                "assists": _stat(player.get("assists")),
                "last_hits": _stat(player.get("numLastHits")),
                "denies": _stat(player.get("numDenies")),
                "gold_per_min": _stat(player.get("goldPerMinute")),
                "xp_per_min": _stat(player.get("experiencePerMinute")),
                "net_worth": _stat(player.get("networth")),
                "hero_damage": _stat(player.get("heroDamage")),
                "hero_healing": _stat(player.get("heroHealing")),
                "tower_damage": _stat(player.get("towerDamage")),
                "name": _preferred_player_name(steam_account),
                "steam_name": _clean_text(steam_account.get("name")),
                "real_name": _clean_text(steam_account.get("realName")),
                "pro_name": _clean_text(
                    _dict_or_empty(steam_account.get("proSteamAccount")).get("name")
                ),
                "items": items,
                "backpack": backpack,
                "neutral_item": neutral,
                "buffs": _player_buff_items(player, item_map),
                "additional_units": deepcopy(additional_units) if isinstance(additional_units, list) else [],
            }
        )

    picks = []
    bans = []
    player_by_index = {player["index"]: player for player in players}
    raw_draft = match.get("pickBans")
    draft = [entry for entry in raw_draft if isinstance(entry, dict)] if isinstance(raw_draft, list) else []
    if all(_stat(entry.get("order")) is not None for entry in draft):
        draft.sort(key=lambda x: _stat(x.get("order")))
    for position, entry in enumerate(draft):
        is_pick = entry.get("isPick")
        is_radiant = entry.get("isRadiant")
        if not isinstance(is_pick, bool) or not isinstance(is_radiant, bool):
            continue
        hero_id = _stat(entry.get("heroId")) or _stat(entry.get("bannedHeroId"))
        if not hero_id:
            continue
        hero_meta = _dict_or_empty(hero_map.get(hero_id))
        order = _stat(entry.get("order"))
        item = {
            "order": order if order is not None else position,
            "is_radiant": is_radiant,
            "hero_id": hero_id,
            "hero_name": _clean_text(hero_meta.get("display_name")),
            "hero_short_name": _clean_text(hero_meta.get("short_name")),
        }
        if is_pick:
            player_index = _stat(entry.get("playerIndex"))
            player = player_by_index.get(player_index, {})
            item["player_name"] = player.get("name") or ""
            picks.append(item)
        else:
            bans.append(item)

    league_id = _stat(match.get("leagueId"))
    if league_id is None:
        league_id = _stat(league.get("id"))

    return {
        "match_id": _stat(match.get("id")),
        "duration": _stat(match.get("durationSeconds")),
        "radiant_win": match.get("didRadiantWin") if isinstance(match.get("didRadiantWin"), bool) else None,
        "radiant_score": _side_kills(players, True),
        "dire_score": _side_kills(players, False),
        "radiant_name": _clean_text(radiant_team.get("name")) or "Radiant",
        "dire_name": _clean_text(dire_team.get("name")) or "Dire",
        "leagueid": league_id,
        "league_name": league_name_override or _clean_text(league.get("displayName")) or _clean_text(league.get("name")),
        "radiant_team": {"id": _stat(radiant_team.get("id")), "logo_url": radiant_team.get("logo")},
        "dire_team": {"id": _stat(dire_team.get("id")), "logo_url": dire_team.get("logo")},
        "players": players,
        "picks": picks,
        "bans": bans,
    }


def get_match_details(match_id, league_name_override=None, *, refresh=False):
    """Cache independent snapshots briefly. A final read must never fall back to live data."""
    match_id = _coerce_int(match_id)
    if match_id is None or match_id <= 0:
        return None
    now = time.monotonic()
    with _state_lock:
        cached = _match_cache.get(match_id)
        if not refresh and isinstance(cached, tuple) and len(cached) == 2 and cached[0] > now:
            details = deepcopy(cached[1])
            if league_name_override:
                details["league_name"] = league_name_override
            return details
        _match_cache.pop(match_id, None)

    match = _fetch_match(match_id)
    if not isinstance(match, dict) or not match or _stat(match.get("id")) != match_id:
        return None
    details = normalize_match(match)
    if not details:
        return None
    with _state_lock:
        if len(_match_cache) >= 128:
            _match_cache.pop(next(iter(_match_cache)), None)
        _match_cache[match_id] = (time.monotonic() + MATCH_TTL_SECONDS, deepcopy(details))
    if league_name_override:
        details["league_name"] = league_name_override
    return details


def _fetch_match(match_id: int):
    query = """
    query($id: Long!) {
      match(id: $id) {
        id
        didRadiantWin
        durationSeconds
        leagueId
        league { id displayName name }
        radiantTeam { id name logo }
        direTeam { id name logo }
        players {
          isRadiant
          kills
          deaths
          assists
          numLastHits
          numDenies
          goldPerMinute
          experiencePerMinute
          networth
          heroDamage
          heroHealing
          towerDamage
          item0Id
          item1Id
          item2Id
          item3Id
          item4Id
          item5Id
          backpack0Id
          backpack1Id
          backpack2Id
          neutral0Id
          hero { id displayName shortName }
          steamAccount {
            name
            realName
            proSteamAccount { name realName }
          }
        }
        pickBans {
          isPick
          heroId
          bannedHeroId
          order
          isRadiant
          playerIndex
        }
      }
    }
    """
    data = stratz_graphql(query, {"id": int(match_id)})
    return data.get("match") if isinstance(data, dict) else None


def get_recent_tier1_leagues(take=80):
    query = """
    {
      leagues(request:{tiers:[PROFESSIONAL], take:80, skip:0, orderBy:LAST_MATCH_TIME_THEN_TIER}) {
        id
        displayName
        lastMatchDate
        hasLiveMatches
      }
    }
    """
    data = stratz_graphql(query)
    if not isinstance(data, dict):
        return []
    leagues = data.get("leagues")
    if not isinstance(leagues, list):
        return []
    result = []
    for league in leagues:
        if not isinstance(league, dict):
            continue
        league_id = _stat(league.get("id"))
        if not league_id:
            continue
        if _league_is_tier1({"id": league_id, "displayName": league.get("displayName")}):
            result.append(
                {
                    "leagueid": league_id,
                    "league_name": _clean_text(league.get("displayName")) or TIER1_LEAGUES.get(league_id),
                    "last_match_date": _stat(league.get("lastMatchDate")) or 0,
                    "has_live_matches": league.get("hasLiveMatches") is True,
                }
            )
    take = _coerce_int(take, 80)
    if take is None or take < 0:
        take = 0
    return result[:take]


def get_league_recent_matches(league_id, league_name=None, take=12):
    query = """
    query($leagueId:Int!, $take:Int!) {
      leagues(request:{leagueId:$leagueId, take:1, skip:0}) {
        id
        displayName
        matches(request:{take:$take, skip:0, isStats:true}) {
          id
          startDateTime
          durationSeconds
        }
      }
    }
    """
    league_id = _coerce_int(league_id)
    if league_id is None or league_id <= 0:
        return []
    take = _coerce_int(take, 12)
    if take is None or take < 0:
        take = 0
    data = stratz_graphql(query, {"leagueId": league_id, "take": take})
    if not isinstance(data, dict):
        return []
    leagues = data.get("leagues")
    if not isinstance(leagues, list) or not leagues:
        return []
    league = leagues[0]
    if not isinstance(league, dict):
        return []
    resolved_name = (
        league_name
        or _clean_text(league.get("displayName"))
        or TIER1_LEAGUES.get(league_id)
    )
    matches = []
    raw_matches = league.get("matches")
    for match in raw_matches if isinstance(raw_matches, list) else []:
        if not isinstance(match, dict):
            continue
        match_id = _stat(match.get("id"))
        if not match_id:
            continue
        matches.append(
            {
                "match_id": match_id,
                "leagueid": league_id,
                "league_name": resolved_name,
                "start_time": _stat(match.get("startDateTime")) or 0,
                "duration": _stat(match.get("durationSeconds")) or 0,
            }
        )
    return matches[:take]
