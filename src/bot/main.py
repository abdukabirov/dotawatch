import argparse
import asyncio
import logging
from time import monotonic

from formatter import series_context_is_reliable as _series_context_is_reliable
from src.bot.teams import SIDES, align_sides, apply_snapshot as _apply_official_snapshot_result, team_id as _series_team_id
from config import CHECK_INTERVAL_MINUTES
from config import LIVE_ANNOUNCE_ENABLED, LIVE_CHECK_ENABLED, MAX_MATCHES_PER_CHECK, POST_DELAY_SECONDS
from config import STATE_FILE
from config import TEAM_LOGO_OVERRIDES
from config import TIER1_LEAGUES
from config import is_allowed_tier1_league
from config import resolve_tier1_league_name
from opendota_discovery import (
    get_cached_pro_matches,
    get_league_matches,
    get_match_snapshot,
    get_opendota_health,
    get_player_info,
    get_team_info,
)
from src.bot.discovery import (
    filter_current_live_matches,
    get_finished_tracked_matches,
    get_live_configured_matches,
    get_raw_configured_live_rows,
    get_recent_configured_matches,
    get_recent_finished_safety_matches,
    get_recently_deactivated_matches,
)
from src.bot.posting import send_historical_preview_post, send_live_preview_post, send_recovery_preview_post, send_result_post
from src.bot.readiness import (
    MIN_PREVIEW_BANS,
    has_complete_draft,
    has_enough_bans,
    log_result_asset_quality,
    result_asset_gaps,
    result_ready,
    snapshot_has_final_result,
)
from src.bot.runtime_state import bot, state, validate_runtime_config
from src.bot.scheduler import run_interval_scheduler
from src.core.logger import setup_logging
from steam_fetcher import get_live_league_game
from storage import (
    get_announced_live_set,
    get_cached_draft,
    get_match_post_record,
    get_previewed_set,
    get_sent_set,
    get_tracked_live_matches,
    remember_draft_cache,
    delivery_status,
    load_state,
    state_writer,
    remember_previewed_match,
    save_state,
    upsert_tracked_live_match,
)
from stratz_fetcher import (
    get_item_map,
    get_hero_map,
    get_match_details,
)

logger = logging.getLogger(__name__)

_result_attempted_at: dict[int, float] = {}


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


def _first_present_int(*values, default=None):
    for value in values:
        resolved = _coerce_int(value)
        if resolved is not None:
            return resolved
    return default


def _first_positive_int(*values, default=0):
    for value in values:
        resolved = _coerce_int(value)
        if resolved is not None and resolved > 0:
            return resolved
    return default


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dict_list(value) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _require_match_id(match_summary: dict) -> int:
    match_id = _coerce_int(match_summary.get("match_id"))
    if match_id is None or match_id <= 0:
        raise ValueError("Invalid match identifier")
    return match_id


def _entry_is_radiant(entry: dict) -> bool | None:
    for key in ("isRadiant", "is_radiant"):
        if type(entry.get(key)) is bool:
            return entry[key]
    team = _coerce_int(entry.get("team"))
    if team in (0, 1):
        return team == 0
    return None


def _apply_logo_fallback(details: dict, match_summary: dict | None = None) -> dict:
    match_summary = align_sides(match_summary or {}, details)
    radiant_team = details.get("radiant_team")
    if not isinstance(radiant_team, dict):
        radiant_team = {}
        details["radiant_team"] = radiant_team
    dire_team = details.get("dire_team")
    if not isinstance(dire_team, dict):
        dire_team = {}
        details["dire_team"] = dire_team

    radiant_id = _first_positive_int(radiant_team.get("id"), match_summary.get("radiant_team_id"), default=0)
    dire_id = _first_positive_int(dire_team.get("id"), match_summary.get("dire_team_id"), default=0)
    if radiant_id in TEAM_LOGO_OVERRIDES and not radiant_team.get("logo_url"):
        radiant_team["id"] = radiant_id
        radiant_team["logo_url"] = TEAM_LOGO_OVERRIDES[radiant_id]
    if radiant_id and not radiant_team.get("logo_url"):
        radiant_info = _dict_or_empty(get_team_info(radiant_id))
        radiant_team["id"] = radiant_id
        radiant_team["logo_url"] = radiant_info.get("logo_url") or radiant_team.get("logo_url") or ""
    if not radiant_team.get("logo_url"):
        radiant_logo_id = str(match_summary.get("radiant_logo_id") or match_summary.get("team_logo_radiant") or "").strip()
        if radiant_logo_id:
            radiant_team["logo_url"] = f"https://steamusercontent-a.akamaihd.net/ugc/{radiant_logo_id}/"
    if radiant_id and not radiant_team.get("logo_url"):
        radiant_team["logo_url"] = f"https://steamcdn-a.akamaihd.net/apps/dota2/images/team_logos/{radiant_id}.png"
    if dire_id in TEAM_LOGO_OVERRIDES and not dire_team.get("logo_url"):
        dire_team["id"] = dire_id
        dire_team["logo_url"] = TEAM_LOGO_OVERRIDES[dire_id]
    if dire_id and not dire_team.get("logo_url"):
        dire_info = _dict_or_empty(get_team_info(dire_id))
        dire_team["id"] = dire_id
        dire_team["logo_url"] = dire_info.get("logo_url") or dire_team.get("logo_url") or ""
    if not dire_team.get("logo_url"):
        dire_logo_id = str(match_summary.get("dire_logo_id") or match_summary.get("team_logo_dire") or "").strip()
        if dire_logo_id:
            dire_team["logo_url"] = f"https://steamusercontent-a.akamaihd.net/ugc/{dire_logo_id}/"
    if dire_id and not dire_team.get("logo_url"):
        dire_team["logo_url"] = f"https://steamcdn-a.akamaihd.net/apps/dota2/images/team_logos/{dire_id}.png"
    return details


def _resolved_match_league_name(match_summary: dict, snapshot: dict | None = None) -> str:
    match_summary = _dict_or_empty(match_summary)
    snapshot = _dict_or_empty(snapshot)
    league_id = _first_positive_int(
        match_summary.get("leagueid"),
        match_summary.get("league_id"),
        snapshot.get("leagueid"),
        default=0,
    )
    league_name = (
        match_summary.get("league_name")
        or snapshot.get("league_name")
        or match_summary.get("league_title")
        or snapshot.get("league_title")
        or match_summary.get("tournament_name")
        or snapshot.get("tournament_name")
        or match_summary.get("event_name")
        or snapshot.get("event_name")
    )
    return resolve_tier1_league_name(league_id, league_name)


def _preferred_player_name(account_id: int, fallback_name: str = "Player") -> str:
    info = _dict_or_empty(get_player_info(_coerce_int(account_id, 0) or 0))
    value = info.get("name") or info.get("personaname") or fallback_name or "Player"
    return str(value).strip() or "Player"


def _series_type(value: object) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip() in ("0", "1", "2", "3"):
        return int(value)
    return None


def _opendota_series_best_of(series_type: int | None) -> int | None:
    # OpenDota's series_type 3 is used for BO2 (confirmed for match 8886572854).
    return {0: 1, 1: 3, 2: 5, 3: 2}.get(series_type)


def _steam_series_best_of(series_type: int | None) -> int | None:
    return {0: 1, 1: 3, 2: 5}.get(series_type)


def _supplement_series_rows(rows: list[dict], league: int, series_id: int) -> list[dict]:
    """Fill gaps by match ID. League rows always take precedence."""
    rows = [row for row in rows if isinstance(row, dict)]
    known = {_first_positive_int(row.get("match_id"), default=0) for row in rows}
    saved = []
    posts_by_match = state.get("match_posts", {})
    if isinstance(posts_by_match, dict):
        for mid, posts in posts_by_match.items():
            if not isinstance(posts, dict):
                continue
            saved_id = _first_positive_int(mid, default=0)
            result = posts.get("result")
            if not saved_id or not isinstance(result, dict):
                continue
            if (_first_positive_int(result.get("leagueid"), default=0) == league
                    and _first_positive_int(result.get("series_id"), default=0) == series_id
                    and result.get("posted_at")):
                saved.append(dict(result, match_id=saved_id))
    extra = []
    cached_rows = get_cached_pro_matches(league)
    if not isinstance(cached_rows, list):
        cached_rows = []
    for game in (*cached_rows, *saved):
        if not isinstance(game, dict):
            continue
        mid = _coerce_int(game.get("match_id"))
        if (type(mid) is int and mid > 0 and mid not in known
                and _first_positive_int(game.get("series_id"), default=0) == series_id
                and type(game.get("start_time")) is int and game["start_time"] > 0
                and type(game.get("radiant_win")) is bool):
            extra.append(game)
            known.add(mid)
    return rows + extra


def _build_series_context(
    match_id: int,
    league_id: int | None,
    snapshot: dict | None = None,
    match_summary: dict | None = None,
    include_series_score: bool = False,
    include_current_match_in_score: bool = True,
    *,
    refresh: bool = False,
) -> dict:
    snapshot, summary = _dict_or_empty(snapshot), _dict_or_empty(match_summary)
    league = _first_positive_int(
        league_id,
        snapshot.get("leagueid"),
        summary.get("leagueid"),
        summary.get("league_id"),
        default=0,
    )
    rows = get_league_matches(league, refresh=True) if league and refresh else get_league_matches(league) if league else []
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    series_hint = snapshot.get("series_id") or summary.get("series_id")
    if not series_hint:
        for candidate in rows:
            if _coerce_int(candidate.get("match_id")) == match_id:
                series_hint = candidate.get("series_id")
                break
    series_hint_id = _first_positive_int(series_hint, default=0)
    if league and series_hint_id:
        rows = _supplement_series_rows(rows, league, series_hint_id)
    current = [row for row in rows if _coerce_int(row.get("match_id"), 0) == match_id]
    if len(current) > 1:
        return {}
    row = current[0] if current else {}
    sources = (snapshot, row, summary)
    ids = {_first_positive_int(m.get("series_id"), default=0) for m in sources} - {0}
    formats = {_series_type(m["series_type"]) for m in sources if m.get("series_type") is not None}
    if len(ids) > 1 or len(formats) > 1:
        return {"series_conflict": True}
    series_id = next(iter(ids), 0)
    series_type = next(iter(formats), None)
    best_of = _opendota_series_best_of(series_type)
    context = {
        "series_id": series_id, "series_type": series_type, "best_of": best_of,
        "series_label": f"BO{best_of}" if best_of else None,
        "is_grand_final": any(m.get("is_grand_final") is True for m in sources),
        "score_includes_current": include_current_match_in_score,
    }
    if not series_id or best_of not in (2, 3, 5):
        return context

    # A pair can meet again in the same tournament. Never group by team IDs.
    maps = [m for m in rows if _first_positive_int(m.get("series_id"), default=0) == series_id]
    if not current and not include_current_match_in_score and maps:
        # A live game may not yet appear in the league's finished matches.
        row = next((m for m in (snapshot, summary)
                    if _coerce_int(m.get("match_id"), 0) == match_id
                    and _first_positive_int(m.get("series_id"), default=0) == series_id
                    and _first_positive_int(m.get("start_time"), default=0) > 0
                    and all(_series_team_id(m, s) for s in SIDES)), {})
        if not row or any(_first_positive_int(m.get("start_time"), default=0)
                          >= _first_positive_int(row.get("start_time"), default=0) for m in maps):
            return context
        maps.append(row)
    if _first_positive_int(row.get("series_id"), default=0) != series_id:
        return context
    times = [_first_positive_int(m.get("start_time"), default=0) for m in maps]
    match_ids = [_first_positive_int(m.get("match_id"), default=0) for m in maps]
    if (not all(times) or len(set(times)) != len(times) or not all(match_ids)
            or len(set(match_ids)) != len(maps) or len(maps) > best_of):
        return context
    maps.sort(key=lambda m: _first_positive_int(m.get("start_time"), default=0))
    number = maps.index(row) + 1
    reference = next((m for m in sources if all(_series_team_id(m, s) for s in SIDES)), {})
    radiant, dire = (_series_team_id(reference, side) for side in SIDES)
    if not radiant or not dire or radiant == dire:
        return context
    wins = {radiant: 0, dire: 0}
    missing_winner = False
    for index, game in enumerate(maps[:number], start=1):
        r, d = (_series_team_id(game, side) for side in SIDES)
        if {r, d} != set(wins) or max(wins.values()) > best_of // 2:
            return context
        if game.get("series_type") is not None and _series_type(game["series_type"]) != series_type:
            return context
        if index == number and not include_current_match_in_score:
            break
        won = game.get("radiant_win")
        if type(won) is not bool:
            if include_current_match_in_score:
                return context
            missing_winner = True
            continue
        if index == number and type(snapshot.get("radiant_win")) is bool:
            if (r if won else d) != (radiant if snapshot["radiant_win"] else dire):
                return context
        wins[r if won else d] += 1
    context.update(game_number=number, radiant_team_id=radiant, dire_team_id=dire)
    if include_series_score and not missing_winner:
        context["series_score"] = {"radiant": wins[radiant], "dire": wins[dire]}
    return context


def _build_steam_series_context(steam_live: dict) -> dict:
    steam_live = _dict_or_empty(steam_live)
    series_type = _series_type(steam_live.get("series_type"))
    best_of = _steam_series_best_of(series_type)
    if not best_of:
        return {}
    return {
        "series_type": series_type,
        "best_of": best_of, "series_label": f"BO{best_of}",
        "radiant_team_id": _series_team_id(steam_live, "radiant"),
        "dire_team_id": _series_team_id(steam_live, "dire"),
        "series_score": {s: steam_live.get(f"{s}_series_wins") for s in SIDES},
        "score_includes_current": False,
    }


def _steam_preview_series_context(series_context: dict, steam_context: dict) -> dict:
    # The game number must be independent of Steam's (possibly stale) counters.
    if not series_context.get("game_number") or series_context.get("series_conflict"):
        return {}
    if steam_context.get("best_of") != series_context.get("best_of"):
        return {}
    pair = {_series_team_id(series_context, s) for s in SIDES}
    if 0 in pair or len(pair) != 2 or pair != {_series_team_id(steam_context, s) for s in SIDES}:
        return {}
    candidate = align_sides(steam_context, series_context)
    candidate["game_number"] = series_context["game_number"]
    return candidate if _series_context_is_reliable(candidate) else {}


def _merge_series_context(target: dict, context: dict, *, include_current_map: bool) -> dict:
    aligned = align_sides(context, target)
    if aligned.get("series_conflict"):
        target["series_conflict"] = True
        target["series_reliable"] = False
        return target
    if _series_context_is_reliable(target) and not _series_context_is_reliable(aligned):
        return target
    for key in ("series_type", "series_id", "best_of", "series_label", "is_grand_final"):
        if aligned.get(key) is not None:
            target[key] = aligned[key]
    if aligned.get("score_includes_current") is include_current_map and _series_context_is_reliable(aligned):
        for key in ("game_number", "series_score", "score_includes_current"):
            target[key] = aligned[key]
    target["series_reliable"] = _series_context_is_reliable(target)
    return target


def _merge_recorded_preview_context(details: dict, match_id: int) -> dict:
    preview = _dict_or_empty(get_match_post_record(state, match_id).get("preview"))
    if (not _series_context_is_reliable(preview) or preview.get("score_includes_current")
            or preview.get("series_reliable") is False or details.get("series_conflict")
            or type(details.get("radiant_win")) is not bool):
        return details
    for key in ("series_id", "best_of"):
        if details.get(key) and preview.get(key) and details[key] != preview[key]:
            details["series_reliable"] = False
            return details
    pair = {_series_team_id(details, s) for s in SIDES}
    if 0 in pair or len(pair) != 2 or pair != {_series_team_id(preview, s) for s in SIDES}:
        return details
    aligned = align_sides(preview, details)
    wins = dict(aligned["series_score"])
    wins["radiant" if details["radiant_win"] else "dire"] += 1
    if _series_context_is_reliable(details):
        details["series_reliable"] = details["series_score"] == wins
        return details
    context = dict(aligned, series_score=wins, score_includes_current=True)
    return _merge_series_context(details, context, include_current_map=True)


def _wait_for_series_result(match_id: int, details: dict) -> bool:
    tracked = state.get("tracked_live_matches", {})
    entry = tracked.get(str(match_id)) if isinstance(tracked, dict) else None
    best_of = details.get("best_of")
    if (not isinstance(entry, dict) or details.get("series_reliable")
            or type(best_of) is not int or best_of not in (2, 3, 5)):
        return False
    cycles = _coerce_int(entry.get("series_wait_cycles", 0), 0) or 0
    if cycles >= 2:
        return False
    entry["series_wait_cycles"] = cycles + 1
    logger.info("Waiting for series data for result %s (cycle %s/2)", match_id, cycles + 1)
    return True


def _merge_match_summary_metadata(base: dict, extra: dict | None) -> dict:
    if not isinstance(extra, dict) or not extra:
        return base
    extra = align_sides(extra, base)
    for key in (
        "league_name",
        "radiant_name",
        "dire_name",
        "radiant_team_id",
        "dire_team_id",
        "radiant_logo_id",
        "dire_logo_id",
        "team_logo_radiant",
        "team_logo_dire",
        "radiant_score",
        "dire_score",
    ):
        if extra.get(key) not in (None, "") and (key.endswith("_score") or extra[key]):
            base[key] = extra.get(key)
    return base


def _snapshot_item_entry(item_id: int | str | None, item_map: dict[int, dict]) -> dict | None:
    resolved_id = _coerce_int(item_id, 0) or 0
    item = item_map.get(resolved_id) if isinstance(item_map, dict) else None
    if not isinstance(item, dict):
        return None
    return {
        "id": _coerce_int(item.get("id"), 0) or 0,
        "short_name": str(item.get("short_name") or ""),
        "display_name": str(item.get("display_name") or ""),
    }


def _snapshot_neutral_item_entry(payload: dict, item_map: dict[int, dict]) -> dict | None:
    payload = _dict_or_empty(payload)
    if isinstance(payload.get("neutral_item"), dict):
        return dict(payload["neutral_item"])
    history = payload.get("neutral_item_history")
    if isinstance(history, list):
        for entry in reversed(history):
            if not isinstance(entry, dict):
                continue
            short_name = entry.get("item_neutral")
            if short_name:
                return {
                    "id": 0,
                    "short_name": str(short_name),
                    "display_name": str(short_name).replace("_", " ").title(),
                }

    for key in ("item_neutral", "item_neutral_id", "neutral0Id", "neutral0_id", "neutral_item", "neutralItem", "item_neutral2"):
        item = _snapshot_item_entry(payload.get(key), item_map)
        if item and str(item.get("short_name") or "").startswith("enhancement_"):
            continue
        if item:
            return item
    return None


def _snapshot_buff_items(player: dict, item_map: dict[int, dict]) -> list[dict]:
    raw_buffs = player.get("buffs")
    buffs = [dict(item) for item in raw_buffs if isinstance(item, dict)] if isinstance(raw_buffs, list) else []
    if (_coerce_int(player.get("aghanims_scepter"), 0) or 0) > 0:
        item = _snapshot_item_entry(108, item_map)
        if item:
            buffs.append(item)
    if (_coerce_int(player.get("aghanims_shard"), 0) or 0) > 0:
        item = _snapshot_item_entry(609, item_map)
        if item:
            buffs.append(item)
    if (_coerce_int(player.get("moonshard"), 0) or 0) > 0:
        item = _snapshot_item_entry(247, item_map)
        if item:
            buffs.append(item)
    return buffs


def _unit_loadout(unit: dict, item_map: dict) -> dict:
    def slots(name: str, count: int) -> list:
        raw = unit.get(name + "s")
        if raw and isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return [item for item in (
            _snapshot_item_entry(unit.get(f"{name}_{i}", unit.get(f"{name}{i}")), item_map)
            for i in range(count)
        ) if item]

    raw_backpack = unit.get("backpack")
    if raw_backpack and isinstance(raw_backpack, list):
        backpack = [item for item in raw_backpack if isinstance(item, dict)]
    else:
        backpack = slots("backpack", 3)

    return {
        "unit_name": str(unit.get("unitname") or unit.get("unit_name") or ""),
        "items": slots("item", 6),
        "backpack": backpack,
        "neutral_item": _snapshot_neutral_item_entry(unit, item_map),
        "buffs": _snapshot_buff_items(unit, item_map),
    }


def _merge_snapshot_player_loadouts(details: dict, snapshot: dict) -> dict:
    if not isinstance(details, dict) or not isinstance(snapshot, dict):
        return details
    snapshot_players = _dict_list(snapshot.get("players"))
    detail_players = _dict_list(details.get("players"))
    if not snapshot_players or not detail_players:
        return details

    item_map = get_item_map()
    snapshot_by_hero_side = {}
    for player in snapshot_players:
        hero_id = _first_positive_int(player.get("hero_id"), default=0)
        side = _summary_player_is_radiant(player)
        if hero_id and side is not None:
            snapshot_by_hero_side[(side, hero_id)] = player

    for player in detail_players:
        hero_id = _first_positive_int(player.get("hero_id"), default=0)
        side = _summary_player_is_radiant(player)
        if not hero_id or side is None:
            continue
        source = snapshot_by_hero_side.get((side, hero_id))
        if not source:
            continue

        if not player.get("neutral_item"):
            neutral = _snapshot_neutral_item_entry(source, item_map)
            if neutral:
                player["neutral_item"] = neutral

        if not player.get("items"):
            items = [_snapshot_item_entry(source.get(f"item_{slot}"), item_map) for slot in range(6)]
            player["items"] = [item for item in items if item]

        if not player.get("backpack"):
            backpack = [_snapshot_item_entry(source.get(f"backpack_{slot}"), item_map) for slot in range(3)]
            player["backpack"] = [item for item in backpack if item]

        if not player.get("buffs"):
            player["buffs"] = _snapshot_buff_items(source, item_map)

        if not player.get("additional_units"):
            player["additional_units"] = [
                _unit_loadout(unit, item_map) for unit in _dict_list(source.get("additional_units"))
            ]
        for stat in ("last_hits", "denies"):
            if player.get(stat) is None and source.get(stat) is not None:
                resolved = _coerce_int(source[stat])
                if resolved is not None:
                    player[stat] = resolved

    return details


def _summary_player_is_radiant(player: dict) -> bool | None:
    if not isinstance(player, dict):
        return None
    side = _entry_is_radiant(player)
    if side is not None:
        return side
    slot = _coerce_int(player.get("player_slot"))
    if slot is not None and 0 <= slot <= 255:
        return slot < 128
    return None


def _merge_live_neutral_items(details: dict, match_summary: dict) -> dict:
    if not isinstance(details, dict) or not isinstance(match_summary, dict):
        return details
    live_players = _dict_list(match_summary.get("players"))
    detail_players = _dict_list(details.get("players"))
    if not live_players or not detail_players:
        return details

    item_map = get_item_map()
    live_by_account = {}
    live_by_hero_side = {}
    for player in live_players:
        direct_neutral = player.get("neutral_item")
        neutral = dict(direct_neutral) if isinstance(direct_neutral, dict) and direct_neutral.get("short_name") else None
        if not neutral:
            neutral = _snapshot_neutral_item_entry(player, item_map)
        if not neutral:
            continue
        account_id = _coerce_int(player.get("account_id"), 0) or 0
        hero_id = _coerce_int(player.get("hero_id"), 0) or 0
        if not hero_id:
            hero_id = _coerce_int(player.get("heroId"), 0) or 0
        is_radiant = _summary_player_is_radiant(player)
        if account_id:
            live_by_account[account_id] = neutral
        if hero_id and is_radiant is not None:
            live_by_hero_side[(is_radiant, hero_id)] = neutral

    if not live_by_account and not live_by_hero_side:
        return details

    for player in detail_players:
        if player.get("neutral_item"):
            continue
        account_id = _coerce_int(player.get("account_id"), 0) or 0
        hero_id = _coerce_int(player.get("hero_id"), 0) or 0
        side = _summary_player_is_radiant(player)
        neutral = live_by_account.get(account_id)
        if neutral is None and hero_id and side is not None:
            neutral = live_by_hero_side.get((side, hero_id))
        if neutral:
            player["neutral_item"] = dict(neutral)
    return details


def _build_preview_details(match_summary: dict, *, cache_draft: bool = True) -> dict:
    match_summary = _dict_or_empty(match_summary)
    match_id = _require_match_id(match_summary)
    hero_map = get_hero_map()
    if not isinstance(hero_map, dict):
        hero_map = {}
    snapshot = _dict_or_empty(get_match_snapshot(match_id))
    steam_live = _dict_or_empty(get_live_league_game(match_id))
    stratz_live = None

    def hero_meta(hero_id: int) -> dict:
        hero = hero_map.get(hero_id)
        return hero if isinstance(hero, dict) else {}

    live_names = {}
    live_players = []
    for player in _dict_list(match_summary.get("players")):
        account_id = _coerce_int(player.get("account_id"), 0) or 0
        hero_id = _coerce_int(player.get("hero_id"), 0) or 0
        is_radiant = _summary_player_is_radiant(player)
        if is_radiant is None:
            continue
        hero = hero_meta(hero_id)
        name = _preferred_player_name(account_id, player.get("name") or player.get("personaname") or "Player")
        live_names[account_id] = name
        live_players.append(
            {
                "account_id": account_id,
                "team_slot": _coerce_int(player.get("team_slot"), 0) or 0,
                "isRadiant": is_radiant,
                "hero_id": hero_id,
                "hero_name": hero.get("display_name") or "",
                "hero_short_name": hero.get("short_name") or "",
                "name": name,
            }
        )

    snapshot_players = _dict_list(snapshot.get("players"))
    player_by_team_hero = {}
    for player in snapshot_players:
        hero_id = _first_positive_int(player.get("hero_id"), default=0)
        side = _summary_player_is_radiant(player)
        if hero_id and side is not None:
            player_by_team_hero[(side, hero_id)] = player
    for player in live_players:
        source = player_by_team_hero.get((player["isRadiant"], player["hero_id"])) or {}
        if source.get("personaname"):
            source_account_id = _coerce_int(source.get("account_id"), 0) or 0
            player["name"] = live_names.get(source_account_id) or _preferred_player_name(
                source_account_id, source.get("personaname") or player["name"]
            )

    if not live_players and snapshot_players:
        for player in snapshot_players:
            hero_id = _coerce_int(player.get("hero_id"), 0) or 0
            side = _summary_player_is_radiant(player)
            if side is None:
                continue
            hero = hero_meta(hero_id)
            account_id = _coerce_int(player.get("account_id"), 0) or 0
            live_players.append(
                {
                    "account_id": account_id,
                    "team_slot": _coerce_int(player.get("team_slot"), 0) or 0,
                    "isRadiant": side,
                    "hero_id": hero_id,
                    "hero_name": hero.get("display_name") or "",
                    "hero_short_name": hero.get("short_name") or "",
                    "name": _preferred_player_name(account_id, player.get("personaname") or "Player"),
                }
            )

    if not live_players or not snapshot.get("picks_bans"):
        stratz_live = _dict_or_empty(
            get_match_details(match_id, league_name_override=match_summary.get("league_name"))
        )
        if not live_players:
            for player in _dict_list(stratz_live.get("players")):
                side = _summary_player_is_radiant(player)
                if side is None:
                    continue
                account_id = _coerce_int(player.get("account_id"), 0) or 0
                live_players.append(
                    {
                        "account_id": account_id,
                        "team_slot": _first_present_int(
                            player.get("team_slot"), player.get("index"), default=0
                        ) or 0,
                        "isRadiant": side,
                        "hero_id": _coerce_int(player.get("hero_id"), 0) or 0,
                        "hero_name": str(player.get("hero_name") or ""),
                        "hero_short_name": str(player.get("hero_short_name") or ""),
                        "name": str(player.get("name") or "Player"),
                    }
                )

    live_players.sort(key=lambda item: (0 if item["isRadiant"] else 1, item["team_slot"]))

    bans = []
    bans_source = ""
    snapshot_draft = sorted(
        _dict_list(snapshot.get("picks_bans")),
        key=lambda item: _coerce_int(item.get("order"), 0) or 0,
    )
    for entry in snapshot_draft:
        if entry.get("is_pick"):
            continue
        side = _entry_is_radiant(entry)
        if side is None:
            continue
        hero_id = _coerce_int(entry.get("hero_id"), 0) or 0
        hero = hero_meta(hero_id)
        bans.append(
            {
                "order": _coerce_int(entry.get("order"), 0) or 0,
                "is_radiant": side,
                "hero_id": hero_id,
                "hero_name": hero.get("display_name") or "",
                "hero_short_name": hero.get("short_name") or "",
            }
        )
    if bans:
        bans_source = "opendota_snapshot"
    if not bans and stratz_live:
        for entry in _dict_list(stratz_live.get("bans")):
            side = _entry_is_radiant(entry)
            if side is None:
                continue
            hero_id = _coerce_int(entry.get("hero_id"), 0) or 0
            hero = hero_meta(hero_id)
            bans.append(
                {
                    "order": _coerce_int(entry.get("order"), 0) or 0,
                    "is_radiant": side,
                    "hero_id": hero_id,
                    "hero_name": hero.get("display_name") or entry.get("hero_name") or "",
                    "hero_short_name": hero.get("short_name") or entry.get("hero_short_name") or "",
                }
            )
        if bans:
            bans_source = "stratz"
    if not bans:
        steam_draft = sorted(
            _dict_list(steam_live.get("picks_bans")),
            key=lambda item: _coerce_int(item.get("order"), 0) or 0,
        )
        for entry in steam_draft:
            is_pick = bool(entry.get("is_pick") if "is_pick" in entry else entry.get("isPick"))
            if is_pick:
                continue
            hero_id = _first_positive_int(
                entry.get("hero_id"), entry.get("heroId"), entry.get("bannedHeroId"), default=0
            )
            if entry.get("team") is not None:
                team = _coerce_int(entry.get("team"))
                if team not in (0, 1):
                    continue
                side = team == 0
            else:
                side = entry.get("isRadiant") if type(entry.get("isRadiant")) is bool else None
                if side is None:
                    continue
            hero = hero_meta(hero_id)
            bans.append(
                {
                    "order": _coerce_int(entry.get("order"), 0) or 0,
                    "is_radiant": side,
                    "hero_id": hero_id,
                    "hero_name": hero.get("display_name") or "",
                    "hero_short_name": hero.get("short_name") or "",
                }
            )
        if bans:
            bans_source = "steam_picks_bans"
    if not bans:
        scoreboard = _dict_or_empty(steam_live.get("scoreboard"))
        order = 0
        for side_key, is_radiant in (("radiant", True), ("dire", False)):
            side_scoreboard = _dict_or_empty(scoreboard.get(side_key))
            for entry in _dict_list(side_scoreboard.get("bans")):
                hero_id = _first_positive_int(entry.get("hero_id"), entry.get("heroId"), default=0)
                if not hero_id:
                    continue
                hero = hero_meta(hero_id)
                bans.append(
                    {
                        "order": order,
                        "is_radiant": is_radiant,
                        "hero_id": hero_id,
                        "hero_name": hero.get("display_name") or "",
                        "hero_short_name": hero.get("short_name") or "",
                    }
                )
                order += 1
        if bans:
            bans_source = "steam_scoreboard"

    cached_draft = _dict_or_empty(get_cached_draft(state, match_id))
    cached_players = _dict_list(cached_draft.get("players"))
    cached_bans = _dict_list(cached_draft.get("bans"))
    if len(cached_players) > len(live_players):
        live_players = cached_players
    if len(cached_bans) > len(bans):
        bans = cached_bans
        bans_source = cached_draft.get("bans_source") or "draft_cache"

    if cache_draft and (len(live_players) >= 10 or bans):
        remember_draft_cache(state, match_id, live_players, bans, bans_source)
        save_state(state)

    league_name = _resolved_match_league_name(match_summary, snapshot)
    snapshot_radiant_team = _dict_or_empty(snapshot.get("radiant_team"))
    snapshot_dire_team = _dict_or_empty(snapshot.get("dire_team"))

    details = {
        "match_id": match_id,
        "league_name": league_name,
        "leagueid": _first_positive_int(
            match_summary.get("leagueid"),
            match_summary.get("league_id"),
            snapshot.get("leagueid"),
            default=0,
        ),
        "radiant_name": (
            snapshot.get("radiant_name")
            or match_summary.get("radiant_name")
            or snapshot_radiant_team.get("name")
            or "Radiant"
        ),
        "dire_name": (
            snapshot.get("dire_name")
            or match_summary.get("dire_name")
            or snapshot_dire_team.get("name")
            or "Dire"
        ),
        "radiant_score": _first_present_int(
            match_summary.get("radiant_score"), snapshot.get("radiant_score"), default=0
        ),
        "dire_score": _first_present_int(
            match_summary.get("dire_score"), snapshot.get("dire_score"), default=0
        ),
        "duration": _first_present_int(
            match_summary.get("game_time"), snapshot.get("duration"), default=0
        ),
        "game_time": _first_present_int(
            match_summary.get("game_time"), snapshot.get("duration"), default=0
        ),
        "players": live_players,
        "bans": bans,
        "bans_source": bans_source,
        "radiant_team": {
            "id": _first_positive_int(
                snapshot.get("radiant_team_id"), match_summary.get("radiant_team_id"), default=0
            ),
            "logo_url": "",
        },
        "dire_team": {
            "id": _first_positive_int(
                snapshot.get("dire_team_id"), match_summary.get("dire_team_id"), default=0
            ),
            "logo_url": "",
        },
    }
    series_context = _build_series_context(
        match_id,
        details.get("leagueid"),
        snapshot,
        match_summary,
        include_series_score=True,
        include_current_match_in_score=False,
    )
    steam_series_context = _build_steam_series_context(steam_live)
    merged_series_context = dict(series_context)
    for key in ("series_type", "best_of", "series_label", "is_grand_final"):
        value = steam_series_context.get(key)
        if value is not None and merged_series_context.get(key) is None:
            merged_series_context[key] = value
    if not merged_series_context.get("series_score"):
        merged_series_context.update(_steam_preview_series_context(series_context, steam_series_context))
    _merge_series_context(details, merged_series_context, include_current_map=False)
    return _apply_logo_fallback(details, match_summary)


def _build_result_details_from_snapshot(match_summary: dict, snapshot: dict | None = None) -> dict | None:
    match_summary = _dict_or_empty(match_summary)
    match_id = _require_match_id(match_summary)
    if snapshot is None:
        snapshot = get_match_snapshot(match_id)
    snapshot = _dict_or_empty(snapshot)
    snapshot_players = _dict_list(snapshot.get("players"))
    if not snapshot_players:
        return None

    hero_map = get_hero_map()
    if not isinstance(hero_map, dict):
        hero_map = {}
    item_map = get_item_map()
    if not isinstance(item_map, dict):
        item_map = {}

    def item_entry(item_id: int | None):
        item = _snapshot_item_entry(item_id, item_map)
        return item

    players = []
    for player in snapshot_players:
        hero_id = _coerce_int(player.get("hero_id"), 0) or 0
        hero = hero_map.get(hero_id)
        if not isinstance(hero, dict):
            hero = {}
        items = [item_entry(player.get(f"item_{slot}")) for slot in range(6)]
        backpack = [item_entry(player.get(f"backpack_{slot}")) for slot in range(3)]
        account_id = _coerce_int(player.get("account_id"), 0) or 0
        players.append(
            {
                "isRadiant": _summary_player_is_radiant(player),
                "account_id": account_id,
                "hero_id": hero_id,
                "hero_name": hero.get("display_name") or "",
                "hero_short_name": hero.get("short_name") or "",
                **{key: _coerce_int(player.get(key)) for key in (
                    "kills", "deaths", "assists", "last_hits", "denies", "gold_per_min", "xp_per_min",
                    "net_worth", "hero_damage", "hero_healing", "tower_damage",
                )},
                "name": _preferred_player_name(account_id, player.get("personaname") or "Player"),
                "items": [item for item in items if item],
                "backpack": [item for item in backpack if item],
                "neutral_item": _snapshot_neutral_item_entry(player, item_map),
                "buffs": _snapshot_buff_items(player, item_map),
                "additional_units": [
                    _unit_loadout(unit, item_map) for unit in _dict_list(player.get("additional_units"))
                ],
            }
        )

    league_id = _first_positive_int(
        match_summary.get("leagueid"),
        match_summary.get("league_id"),
        snapshot.get("leagueid"),
        default=0,
    )
    details = {
        "match_id": match_id,
        "leagueid": league_id,
        "league_name": _resolved_match_league_name(match_summary, snapshot),
        "players": players,
    }
    return _apply_official_snapshot_result(details, snapshot, match_summary)


def _build_historical_preview_details(match_summary: dict, snapshot: dict | None = None) -> dict | None:
    match_summary = _dict_or_empty(match_summary)
    match_id = _require_match_id(match_summary)
    if snapshot is None:
        snapshot = get_match_snapshot(match_id)
    snapshot = _dict_or_empty(snapshot)
    snapshot_players = _dict_list(snapshot.get("players"))
    if not snapshot_players:
        return None

    hero_map = get_hero_map()
    if not isinstance(hero_map, dict):
        hero_map = {}
    players = []
    for player in snapshot_players:
        side = _summary_player_is_radiant(player)
        if side is None:
            continue
        hero_id = _coerce_int(player.get("hero_id"), 0) or 0
        hero = hero_map.get(hero_id)
        if not isinstance(hero, dict):
            hero = {}
        account_id = _coerce_int(player.get("account_id"), 0) or 0
        players.append(
            {
                "account_id": account_id,
                "team_slot": _coerce_int(player.get("team_slot"), 0) or 0,
                "isRadiant": side,
                "hero_id": hero_id,
                "hero_name": hero.get("display_name") or "",
                "hero_short_name": hero.get("short_name") or "",
                "name": _preferred_player_name(account_id, player.get("personaname") or "Player"),
            }
        )
    players.sort(key=lambda item: (0 if item.get("isRadiant") else 1, item.get("team_slot") or 0))

    bans = []
    snapshot_draft = sorted(
        _dict_list(snapshot.get("picks_bans")),
        key=lambda item: _coerce_int(item.get("order"), 0) or 0,
    )
    for entry in snapshot_draft:
        if entry.get("is_pick"):
            continue
        side = _entry_is_radiant(entry)
        if side is None:
            continue
        hero_id = _coerce_int(entry.get("hero_id"), 0) or 0
        hero = hero_map.get(hero_id)
        if not isinstance(hero, dict):
            hero = {}
        bans.append(
            {
                "order": _coerce_int(entry.get("order"), 0) or 0,
                "is_radiant": side,
                "hero_id": hero_id,
                "hero_name": hero.get("display_name") or "",
                "hero_short_name": hero.get("short_name") or "",
            }
        )

    league_id = _first_positive_int(
        match_summary.get("leagueid"),
        match_summary.get("league_id"),
        snapshot.get("leagueid"),
        default=0,
    )
    details = {
        "match_id": match_id,
        "leagueid": league_id,
        "league_name": _resolved_match_league_name(match_summary, snapshot),
        "radiant_name": snapshot.get("radiant_name") or match_summary.get("radiant_name") or "Radiant",
        "dire_name": snapshot.get("dire_name") or match_summary.get("dire_name") or "Dire",
        "radiant_score": 0,
        "dire_score": 0,
        "duration": 0,
        "game_time": 0,
        "players": players,
        "bans": bans,
        "bans_source": "opendota_snapshot",
        "radiant_team": {
            "id": _first_positive_int(
                snapshot.get("radiant_team_id"), match_summary.get("radiant_team_id"), default=0
            ),
            "logo_url": "",
        },
        "dire_team": {
            "id": _first_positive_int(
                snapshot.get("dire_team_id"), match_summary.get("dire_team_id"), default=0
            ),
            "logo_url": "",
        },
    }
    _merge_series_context(
        details,
        _build_series_context(
            match_id,
            league_id,
            snapshot,
            match_summary,
            include_series_score=True,
            include_current_match_in_score=False,
        ),
        include_current_map=False,
    )
    return _apply_logo_fallback(details, match_summary)


def _prepare_result(match_summary: dict, snapshot: dict, *, scheduled: bool) -> dict | None:
    match_summary = _dict_or_empty(match_summary)
    snapshot = _dict_or_empty(snapshot)
    match_id = _require_match_id(match_summary)
    snapshot_match_id = snapshot.get("match_id")
    if snapshot_match_id and _coerce_int(snapshot_match_id) != match_id:
        raise ValueError("Unexpected match snapshot")
    details = None
    if snapshot_has_final_result(snapshot):
        details = _build_result_details_from_snapshot(match_summary, snapshot)
    if not details or not result_ready(details):
        # A live response in the preview cache is never proof of a final result.
        details = get_match_details(
            match_id,
            league_name_override=_resolved_match_league_name(match_summary, snapshot),
            refresh=True,
        )
        if not isinstance(details, dict) or not details:
            return None
        # An unfinished snapshot can identify the teams, but its counters are live.
        official = snapshot
        if type(snapshot.get("radiant_win")) is not bool:
            official = {k: v for k, v in snapshot.items() if k not in ("radiant_score", "dire_score", "duration")}
        _apply_official_snapshot_result(details, official, match_summary)
    if not result_ready(details):
        logger.info("Waiting for confirmed winner, scores and both rosters for %s", match_id)
        return None

    summary = align_sides(match_summary, details)
    details["match_id"] = match_id
    details["start_time"] = _first_present_int(snapshot.get("start_time"), summary.get("start_time"))
    details["league_name"] = _resolved_match_league_name(summary, snapshot)
    league_id = _first_positive_int(
        details.get("leagueid"),
        summary.get("leagueid"),
        summary.get("league_id"),
        default=0,
    ) or None
    details["leagueid"] = league_id
    tracked_map = state.get("tracked_live_matches", {})
    tracked = tracked_map.get(str(match_id), {}) if isinstance(tracked_map, dict) else {}
    if not isinstance(tracked, dict):
        tracked = {}
    refresh = not scheduled or bool(tracked.get("series_wait_cycles"))
    context = _build_series_context(match_id, league_id, {**snapshot, **details}, summary,
                                    include_series_score=True, refresh=refresh)
    _merge_series_context(details, context, include_current_map=True)
    _merge_recorded_preview_context(details, match_id)
    _merge_snapshot_player_loadouts(details, snapshot)
    _merge_live_neutral_items(details, summary)
    _apply_logo_fallback(details, summary)
    complete = log_result_asset_quality(match_id, details)
    if scheduled:
        upsert_tracked_live_match(state, match_summary)
        entry = state["tracked_live_matches"][str(match_id)]
        wait_for_series = _wait_for_series_result(match_id, details)
        if _wait_for_optional_assets(entry, complete):
            save_state(state)
            return None
        if wait_for_series:
            save_state(state)
            return None
    if not complete:
        logger.warning("Optional assets unavailable for %s after enrichment", match_id)
    return details


def _wait_for_optional_assets(entry: dict, assets_complete: bool) -> bool:
    """Wait at most two scheduled cycles for optional item icons and neutral items."""
    if assets_complete:
        entry.pop("asset_wait_cycles", None)
        return False
    cycles = _coerce_int(entry.get("asset_wait_cycles"), 0) or 0
    if cycles >= 2:
        entry.pop("asset_wait_cycles", None)
        return False
    entry["asset_wait_cycles"] = cycles + 1
    return True


async def post_match(match_summary: dict, snapshot: dict | None = None, *,
                     scheduled: bool = False, force: bool = False, recovery: bool = False) -> bool:
    match_id = _require_match_id(_dict_or_empty(match_summary))
    status = delivery_status(state, match_id, "result")
    if status != "pending" and not (force and status == "sent"):
        return False
    if snapshot is None:
        snapshot = await asyncio.to_thread(get_match_snapshot, match_id)
    snapshot_payload = _dict_or_empty(snapshot)
    details = await asyncio.to_thread(_prepare_result, match_summary, snapshot_payload, scheduled=scheduled)
    if not details:
        return False
    if recovery:
        await maybe_post_recovery_preview(match_summary, snapshot_payload)
    return await send_result_post(details, state, match_id=match_id, post_delay_seconds=POST_DELAY_SECONDS, force=force)


async def post_live_preview(match_summary: dict) -> None:
    match_summary = _dict_or_empty(match_summary)
    match_id = _require_match_id(match_summary)
    details = await asyncio.to_thread(_build_preview_details, match_summary)
    if not has_complete_draft(details):
        logger.info("Skipping live preview for %s until all 10 picked heroes are available.", match_id)
        return
    if not has_enough_bans(details):
        logger.info(
            "Skipping live preview for %s until bans are available (%s/%s, source=%s).",
            match_id,
            len(details.get("bans") or []),
            MIN_PREVIEW_BANS,
            details.get("bans_source") or "none",
        )
        return

    details["league_name"] = _resolved_match_league_name(match_summary)
    details.setdefault("leagueid", _first_positive_int(
        match_summary.get("leagueid"), match_summary.get("league_id"), default=0
    ))
    await send_live_preview_post(details, state, match_id=match_id)


async def check_live_matches(live_matches: list[dict] | None = None) -> None:
    if not LIVE_ANNOUNCE_ENABLED or live_matches is None:
        return
    announced = get_announced_live_set(state)
    sent = get_sent_set(state)

    for match in live_matches if isinstance(live_matches, list) else []:
        if not isinstance(match, dict):
            continue
        match_id = _coerce_int(match.get("match_id"))
        if match_id is None or match_id <= 0:
            continue
        upsert_tracked_live_match(state, match)
        if match_id in announced or match_id in sent:
            continue

        try:
            await post_live_preview(match)
        except Exception as exc:
            logger.error("Failed to process live match %s (%s).", match_id, type(exc).__name__)
    await asyncio.to_thread(save_state, state)


def _format_opendota_block() -> str:
    health = _dict_or_empty(get_opendota_health())
    if not health.get("blocked"):
        return "none"
    blocked_until = _coerce_int(health.get("blocked_until"), 0) or 0
    remaining = _coerce_int(health.get("blocked_remaining_seconds"), 0) or 0
    return f"{blocked_until} ({remaining}s left)"


def _log_queue_summary(live_matches: list[dict] | None, candidates: list[dict] | None = None) -> None:
    sent = get_sent_set(state)
    announced = get_announced_live_set(state)
    tracked = get_tracked_live_matches(state)
    live_ids = {
        match_id
        for match in (live_matches if isinstance(live_matches, list) else [])
        if isinstance(match, dict)
        for match_id in (_coerce_int(match.get("match_id")),)
        if match_id is not None and match_id > 0
    }
    preview_waiting = sum(
        1
        for match_id in live_ids
        if match_id not in sent and match_id not in announced
        and not bool(_dict_or_empty(tracked.get(match_id)).get("preview_posted"))
    )
    result_waiting = sum(1 for match_id in tracked if match_id not in sent and match_id not in live_ids)
    logger.info(
        "Queue: live=%s tracked=%s preview_waiting=%s result_waiting=%s candidates=%s opendota_blocked_until=%s",
        len(live_ids),
        len(tracked),
        preview_waiting,
        result_waiting,
        len(candidates if isinstance(candidates, list) else []),
        _format_opendota_block(),
    )


def _preview_status_line(match_summary: dict) -> str:
    match_id = _require_match_id(_dict_or_empty(match_summary))
    if match_id in get_announced_live_set(state) or bool(
            _dict_or_empty(get_tracked_live_matches(state).get(match_id)).get("preview_posted")):
        return "posted"
    details = _build_preview_details(match_summary, cache_draft=False)
    players = _dict_list(details.get("players"))
    bans = _dict_list(details.get("bans"))
    radiant_picks = sum(1 for player in players if player.get("isRadiant") and player.get("hero_id"))
    dire_picks = sum(1 for player in players if not player.get("isRadiant") and player.get("hero_id"))
    if has_complete_draft(details) and has_enough_bans(details):
        return (
            f"ready, players {radiant_picks + dire_picks}/10, "
            f"bans {len(bans)}/{MIN_PREVIEW_BANS}, source={details.get('bans_source') or 'none'}"
        )
    return (
        f"waiting, players {radiant_picks + dire_picks}/10, "
        f"bans {len(bans)}/{MIN_PREVIEW_BANS}, source={details.get('bans_source') or 'none'}"
    )


def _result_status_line(match_id: int) -> str:
    health = _dict_or_empty(get_opendota_health())
    if health.get("blocked"):
        return f"not ready, OpenDota cooldown {health.get('blocked_remaining_seconds')}s"
    snapshot = get_match_snapshot(match_id)
    if not snapshot or not isinstance(snapshot, dict):
        last_status = _dict_or_empty(_dict_or_empty(health.get("last_status")).get("matches"))
        status = last_status.get("status") or "empty"
        return f"not ready, OpenDota {status}"
    if not snapshot_has_final_result(snapshot):
        return "not ready, match not final"
    details = _build_result_details_from_snapshot(
        {"match_id": match_id, "leagueid": _coerce_int(snapshot.get("leagueid"), 0) or 0},
        snapshot,
    )
    if details:
        missing_neutral, missing_neutral_icon, missing_buff_icon = result_asset_gaps(details)
        if missing_neutral or missing_neutral_icon:
            return (
                "waiting assets, "
                f"neutral_missing={len(missing_neutral)} neutral_icon_missing={len(missing_neutral_icon)} "
                f"buff_icon_missing={len(missing_buff_icon)}"
            )
    return "ready"


def _find_exact_match_summary(match_id: int) -> dict:
    match_id = _coerce_int(match_id)
    if match_id is None or match_id <= 0:
        return {}
    raw_rows = get_raw_configured_live_rows() or []
    for match in filter_current_live_matches(raw_rows):
        if _coerce_int(match.get("match_id"), 0) == match_id:
            return match

    for match in _dict_list(get_recent_configured_matches()):
        if _coerce_int(match.get("match_id"), 0) == match_id:
            return match

    snapshot = _dict_or_empty(get_match_snapshot(match_id))
    if not snapshot:
        return {}

    league_id = _first_positive_int(snapshot.get("leagueid"), default=0)
    summary = {
        "match_id": match_id,
        "leagueid": league_id,
        "league_name": _resolved_match_league_name(snapshot, snapshot),
        "start_time": _coerce_int(snapshot.get("start_time"), 0) or 0,
        "radiant_name": snapshot.get("radiant_name") or "Radiant",
        "dire_name": snapshot.get("dire_name") or "Dire",
        "radiant_team_id": _first_positive_int(snapshot.get("radiant_team_id"), default=0),
        "dire_team_id": _first_positive_int(snapshot.get("dire_team_id"), default=0),
        "radiant_score": _coerce_int(snapshot.get("radiant_score"), 0) or 0,
        "dire_score": _coerce_int(snapshot.get("dire_score"), 0) or 0,
        "series_id": _first_positive_int(snapshot.get("series_id"), default=0),
        "series_type": snapshot.get("series_type"),
    }
    if league_id:
        for row in get_league_matches(league_id) or []:
            if not isinstance(row, dict):
                continue
            if _coerce_int(row.get("match_id"), 0) == match_id:
                _merge_match_summary_metadata(summary, row)
                summary["series_id"] = _first_positive_int(
                    row.get("series_id"), summary.get("series_id"), default=0
                )
                summary["series_type"] = (
                    row.get("series_type") if row.get("series_type") is not None else summary.get("series_type")
                )
                break
    return summary


async def post_exact_preview(match_id: int) -> None:
    resolved_id = _coerce_int(match_id)
    if resolved_id is None or resolved_id <= 0:
        logger.error("Could not post preview for exact match_id=%s: invalid match id.", match_id)
        return
    summary = await asyncio.to_thread(_find_exact_match_summary, resolved_id)
    if not summary:
        logger.error("Could not post preview for exact match_id=%s: match not found.", resolved_id)
        return
    details = await asyncio.to_thread(_build_preview_details, summary)
    if not isinstance(details, dict) or not has_complete_draft(details) or not has_enough_bans(details):
        players = _dict_list(details.get("players")) if isinstance(details, dict) else []
        bans = _dict_list(details.get("bans")) if isinstance(details, dict) else []
        logger.error(
            "Could not post preview for exact match_id=%s: draft incomplete players=%s bans=%s/%s source=%s.",
            resolved_id,
            len(players),
            len(bans),
            MIN_PREVIEW_BANS,
            (details.get("bans_source") if isinstance(details, dict) else "") or "none",
        )
        return
    await send_historical_preview_post(details, state, match_id=resolved_id, post_delay_seconds=POST_DELAY_SECONDS)


async def post_exact_result(match_id: int) -> None:
    resolved_id = _coerce_int(match_id)
    if resolved_id is None or resolved_id <= 0:
        logger.error("Could not post result for exact match_id=%s: invalid match id.", match_id)
        return
    summary = await asyncio.to_thread(_find_exact_match_summary, resolved_id)
    if not summary:
        logger.error("Could not post result for exact match_id=%s: match not found.", resolved_id)
        return
    await post_match(summary)


def print_queue_status() -> None:
    raw_live_rows = get_raw_configured_live_rows() if LIVE_CHECK_ENABLED else []
    live_matches = filter_current_live_matches(raw_live_rows or [])
    tracked = get_tracked_live_matches(state)
    by_id: dict[int, dict] = {}
    for match in live_matches:
        match_id = _coerce_int(match.get("match_id"))
        if match_id is None or match_id <= 0:
            continue
        by_id[match_id] = match
    for match_id, match in tracked.items():
        tracked_id = _coerce_int(match_id)
        if tracked_id is None or tracked_id <= 0 or not isinstance(match, dict):
            continue
        payload = dict(match)
        payload_id = _coerce_int(payload.get("match_id"))
        payload["match_id"] = payload_id if payload_id and payload_id > 0 else tracked_id
        by_id.setdefault(tracked_id, payload)

    _log_queue_summary(live_matches, [])
    if not by_id:
        print("Queue is empty.")
        print(f"OpenDota cooldown: {_format_opendota_block()}")
        return

    for match in sorted(by_id.values(), key=lambda item: _coerce_int(item.get("start_time"), 0) or 0):
        match_id = _coerce_int(match.get("match_id"))
        if match_id is None or match_id <= 0:
            continue
        radiant = match.get("radiant_name") or "Radiant"
        dire = match.get("dire_name") or "Dire"
        league_id = _coerce_int(match.get("leagueid"), 0) or 0
        league = match.get("league_name") or TIER1_LEAGUES.get(league_id, "")
        print(f"{match_id} {radiant} vs {dire}")
        if league:
            print(f"  league: {league}")
        print(f"  preview: {_preview_status_line(match)}")
        print(f"  result: {_result_status_line(match_id)}")
    print(f"OpenDota cooldown: {_format_opendota_block()}")


async def check_and_post() -> None:
    raw_live_rows = await asyncio.to_thread(get_raw_configured_live_rows) if LIVE_CHECK_ENABLED else None
    live_matches = filter_current_live_matches(raw_live_rows or []) if raw_live_rows is not None else None

    if LIVE_CHECK_ENABLED:
        await check_live_matches(live_matches)

    logger.info("Checking finished tracked matches...")
    sent = get_sent_set(state)
    current_live_ids = set()
    for match in live_matches or []:
        match_id = _coerce_int(match.get("match_id"))
        if match_id is not None and match_id > 0:
            current_live_ids.add(match_id)
    by_id: dict[int, dict] = {}
    for matches in (
        await asyncio.to_thread(get_finished_tracked_matches, current_live_ids),
        await asyncio.to_thread(get_recently_deactivated_matches, raw_live_rows),
        await asyncio.to_thread(get_recent_finished_safety_matches, current_live_ids),
    ):
        for match in matches if isinstance(matches, list) else []:
            if not isinstance(match, dict):
                continue
            match_id = _coerce_int(match.get("match_id"))
            if match_id is None or match_id <= 0 or match_id in sent:
                continue
            if match.get("match_id") != match_id:
                match = dict(match, match_id=match_id)
            by_id.setdefault(match_id, match)

    for match_id in _result_attempted_at.keys() - by_id.keys():
        del _result_attempted_at[match_id]
    candidates = list(by_id.values())
    await asyncio.to_thread(save_state, state)
    _log_queue_summary(live_matches, candidates)
    if not candidates:
        health = _dict_or_empty(get_opendota_health())
        if health.get("blocked"):
            logger.warning("No finished match candidates while OpenDota is unavailable.")
        else:
            logger.info("No finished tracked matches found.")
        return

    candidates.sort(key=lambda match: (
        _result_attempted_at.get(_coerce_int(match.get("match_id"), 0) or 0, float("-inf")),
        _coerce_int(match.get("start_time"), 0) or 0,
    ))
    new_matches = candidates[:MAX_MATCHES_PER_CHECK]

    if not new_matches:
        logger.info("No new matches found.")
        return

    logger.info("Found %s finished tracked matches.", len(new_matches))
    for match in new_matches:
        match_id = _coerce_int(match.get("match_id"), 0) or 0
        if match_id <= 0:
            continue
        _result_attempted_at[match_id] = monotonic()
        try:
            await post_match(match, scheduled=True, recovery=True)
        except Exception as exc:
            logger.error("Failed to process match %s (%s).", match.get("match_id"), type(exc).__name__)


async def backfill_history(count: int = 10, any_league: bool = False) -> None:
    sent_matches = get_sent_set(state)
    raw_candidates = await asyncio.to_thread(get_recent_configured_matches)
    raw_candidates = raw_candidates if isinstance(raw_candidates, list) else []
    if not raw_candidates:
        logger.info("No active configured matches found for backfill.")
        return
    candidates = []
    for match in raw_candidates:
        if not isinstance(match, dict):
            continue
        match_id = _coerce_int(match.get("match_id"))
        if match_id is None or match_id <= 0 or match_id in sent_matches:
            continue
        if not any_league and not is_allowed_tier1_league(match.get("leagueid"), match.get("league_name") or ""):
            continue
        if match.get("match_id") != match_id:
            match = dict(match, match_id=match_id)
        candidates.append(match)

    candidates.sort(key=lambda item: _coerce_int(item.get("start_time"), 0) or 0, reverse=True)
    candidates = candidates[:count]
    if not candidates:
        logger.info("No matches available for backfill.")
        return

    logger.info("Backfilling %s matches.", len(candidates))
    for match in reversed(candidates):
        await post_match(match)


async def backfill_tier1_history(count: int = 12, per_league: int = 3) -> None:
    sent_matches = get_sent_set(state)
    league_buckets: list[list[dict]] = []

    raw_matches = await asyncio.to_thread(get_recent_configured_matches)
    recent_matches = []
    for match in raw_matches if isinstance(raw_matches, list) else []:
        if not isinstance(match, dict):
            continue
        match_id = _coerce_int(match.get("match_id"))
        league_id = _coerce_int(match.get("leagueid"))
        if match_id is None or match_id <= 0 or league_id is None or league_id <= 0:
            continue
        if match_id in sent_matches:
            continue
        if match.get("match_id") != match_id or match.get("leagueid") != league_id:
            match = dict(match, match_id=match_id, leagueid=league_id)
        recent_matches.append(match)
    league_ids = list(dict.fromkeys(_coerce_int(match.get("leagueid")) for match in recent_matches))
    for league_id in league_ids:
        league_candidates = [
            match for match in recent_matches
            if _coerce_int(match.get("leagueid")) == league_id
        ]
        if league_candidates:
            league_buckets.append(league_candidates[:per_league])

    candidates: list[dict] = []
    for i in range(per_league):
        for bucket in league_buckets:
            if i < len(bucket):
                candidates.append(bucket[i])
            if len(candidates) >= count:
                break
        if len(candidates) >= count:
            break

    if not candidates:
        logger.info("No tier-1 matches available for backfill.")
        return

    logger.info("Backfilling %s tier-1 matches.", len(candidates))
    for match in reversed(candidates):
        await post_match(match)


async def backfill_current_league(league_id: int, count: int = 3) -> None:
    sent_matches = get_sent_set(state)
    requested_league = _coerce_int(league_id)
    recent_matches = await asyncio.to_thread(get_recent_configured_matches)
    candidates = []
    if requested_league is not None and requested_league > 0:
        for match in recent_matches if isinstance(recent_matches, list) else []:
            if not isinstance(match, dict):
                continue
            match_league = _coerce_int(match.get("leagueid"))
            match_id = _coerce_int(match.get("match_id"))
            if match_league != requested_league:
                continue
            if match_id is None or match_id <= 0 or match_id in sent_matches:
                continue
            if match.get("match_id") != match_id:
                match = dict(match, match_id=match_id)
            candidates.append(match)

    candidates = candidates[:count]
    if not candidates:
        logger.info("No previous matches found for league_id=%s", league_id)
        return

    logger.info("Posting %s previous matches from current league.", len(candidates))
    for match in reversed(candidates):
        await post_match(match)


async def post_historical_preview_and_result(match_summary: dict) -> None:
    match_summary = _dict_or_empty(match_summary)
    match_id = _require_match_id(match_summary)
    snapshot = await asyncio.to_thread(get_match_snapshot, match_id)
    snapshot_payload = _dict_or_empty(snapshot)
    preview_details = await asyncio.to_thread(_build_historical_preview_details, match_summary, snapshot_payload)
    if isinstance(preview_details, dict) and has_complete_draft(preview_details) and has_enough_bans(preview_details):
        try:
            await send_historical_preview_post(
                preview_details,
                state,
                match_id=match_id,
                post_delay_seconds=POST_DELAY_SECONDS,
            )
        except Exception as exc:
            logger.error("Failed to post historical preview %s: %s", match_summary.get("match_id"), exc)

    await post_match(match_summary, snapshot=snapshot_payload or None)


def _sort_backfill_story_matches(matches: list[dict]) -> list[dict]:
    groups: dict[tuple[str, int], list[dict]] = {}
    for match in matches if isinstance(matches, list) else []:
        if not isinstance(match, dict):
            continue
        series_id = _coerce_int(match.get("series_id"), 0) or 0
        match_id = _coerce_int(match.get("match_id"), 0) or 0
        if match_id <= 0:
            continue
        key = ("series", series_id) if series_id > 0 else ("single", match_id)
        groups.setdefault(key, []).append(match)

    ordered_groups = []
    for group in groups.values():
        group.sort(key=lambda item: (
            _coerce_int(item.get("start_time"), 0) or 0,
            _coerce_int(item.get("match_id"), 0) or 0,
        ))
        ordered_groups.append(group)
    ordered_groups.sort(
        key=lambda group: (
            _coerce_int(group[0].get("start_time"), 0) or 0,
            _coerce_int(group[0].get("series_id"), 0) or 0,
            _coerce_int(group[0].get("match_id"), 0) or 0,
        )
    )

    ordered: list[dict] = []
    for group in ordered_groups:
        ordered.extend(group)
    return ordered


async def maybe_post_recovery_preview(match_summary: dict, snapshot: dict | None = None) -> None:
    match_summary = _dict_or_empty(match_summary)
    match_id = _require_match_id(match_summary)
    if match_id in get_previewed_set(state):
        return
    tracked = get_tracked_live_matches(state)
    if match_id in get_announced_live_set(state) or bool(
            _dict_or_empty(tracked.get(match_id)).get("preview_posted")):
        remember_previewed_match(state, match_id)
        await asyncio.to_thread(save_state, state)
        return

    if snapshot is None:
        snapshot = await asyncio.to_thread(get_match_snapshot, match_id)
    snapshot_payload = _dict_or_empty(snapshot)
    preview_details = await asyncio.to_thread(_build_historical_preview_details, match_summary, snapshot_payload)
    if not isinstance(preview_details, dict) or not preview_details:
        logger.info("Skipping recovery preview for %s because snapshot is unavailable.", match_id)
        return
    if not has_complete_draft(preview_details) or not has_enough_bans(preview_details):
        logger.info(
            "Skipping recovery preview for %s because draft is incomplete (players=%s bans=%s/%s).",
            match_id,
            len(_dict_list(preview_details.get("players"))),
            len(_dict_list(preview_details.get("bans"))),
            MIN_PREVIEW_BANS,
        )
        return

    try:
        await send_recovery_preview_post(
            preview_details,
            state,
            match_id=match_id,
            post_delay_seconds=POST_DELAY_SECONDS,
        )
    except Exception as exc:
        logger.error("Failed to post recovery preview %s: %s", match_id, exc)


async def backfill_league_story(league_id: int, count: int = 0, force: bool = False) -> None:
    requested_league = _coerce_int(league_id)
    if requested_league is None or requested_league <= 0:
        logger.info("No historical league matches found for league_id=%s", league_id)
        return
    league_id = requested_league
    sent_matches = set() if force else get_sent_set(state)
    raw_rows = await asyncio.to_thread(get_league_matches, league_id)
    rows = _dict_list(raw_rows)
    raw_recent = await asyncio.to_thread(get_recent_configured_matches)
    recent_by_match_id = {}
    for match in _dict_list(raw_recent):
        match_id = _coerce_int(match.get("match_id"))
        if (match_id is not None and match_id > 0
                and _coerce_int(match.get("leagueid")) == league_id):
            recent_by_match_id[match_id] = match
    candidates = []
    for row in rows:
        match_id = _coerce_int(row.get("match_id"))
        if match_id is None or match_id <= 0 or match_id in sent_matches:
            continue
        if row.get("radiant_win") is None:
            continue
        summary = {
            "match_id": match_id,
            "leagueid": _first_positive_int(row.get("leagueid"), default=league_id),
            "league_name": _resolved_match_league_name(row),
            "start_time": _coerce_int(row.get("start_time"), 0) or 0,
            "radiant_name": row.get("radiant_name") or "",
            "dire_name": row.get("dire_name") or "",
            "radiant_team_id": _first_positive_int(row.get("radiant_team_id"), default=0),
            "dire_team_id": _first_positive_int(row.get("dire_team_id"), default=0),
            "radiant_score": _coerce_int(row.get("radiant_score"), 0) or 0,
            "dire_score": _coerce_int(row.get("dire_score"), 0) or 0,
            "series_id": _first_positive_int(row.get("series_id"), default=0),
            "series_type": row.get("series_type"),
        }
        _merge_match_summary_metadata(summary, recent_by_match_id.get(match_id))
        if not summary.get("radiant_name"):
            summary["radiant_name"] = "Radiant"
        if not summary.get("dire_name"):
            summary["dire_name"] = "Dire"
        candidates.append(summary)

    candidates = _sort_backfill_story_matches(candidates)
    count = _coerce_int(count, 0) or 0
    if count > 0:
        candidates = candidates[:count]
    if not candidates:
        logger.info("No historical league matches found for league_id=%s", league_id)
        return

    logger.info("Backfilling league story for %s matches (league_id=%s, force=%s).", len(candidates), league_id, force)
    for match in candidates:
        await post_historical_preview_and_result(match)


async def startup() -> None:
    config_errors = validate_runtime_config()
    if config_errors:
        raise RuntimeError("Invalid runtime config:\n- " + "\n- ".join(config_errors))

    assert bot is not None
    logger.info("Bot starting...")
    logger.info(
        "State loaded from %s: sent=%s previewed=%s announced=%s tracked=%s ledger=%s",
        STATE_FILE,
        len(state.get("sent_matches") or []),
        len(state.get("previewed_matches") or []),
        len(state.get("announced_live_matches") or []),
        len(state.get("tracked_live_matches") or {}),
        len(state.get("match_posts") or {}),
    )
    logger.info("Initialization complete.")


async def main(
    run_once: bool = False,
    backfill_count: int = 0,
    backfill_tier1_count: int = 0,
    current_league_backfill: int = 0,
    league_story_backfill: int = 0,
    league_story_count: int = 0,
    force_story_backfill: bool = False,
    any_league: bool = False,
    post_preview_match_id: int = 0,
    post_result_match_id: int = 0,
) -> None:
    await startup()

    if post_preview_match_id:
        await post_exact_preview(post_preview_match_id)
        return
    if post_result_match_id:
        await post_exact_result(post_result_match_id)
        return
    if league_story_backfill:
        await backfill_league_story(league_story_backfill, count=league_story_count, force=force_story_backfill)
        return
    if current_league_backfill:
        await backfill_current_league(current_league_backfill, count=3)
        return
    if backfill_tier1_count:
        await backfill_tier1_history(backfill_tier1_count)
        return
    if backfill_count:
        await backfill_history(backfill_count, any_league=any_league)
        return
    if run_once:
        await check_and_post()
        return

    await run_interval_scheduler(check_and_post, interval_minutes=CHECK_INTERVAL_MINUTES)


def cli_main() -> None:
    parser = argparse.ArgumentParser(description="Dota 2 Telegram match bot")
    parser.add_argument("--validate-config", action="store_true", help="validate required runtime config and exit")
    parser.add_argument("--once", action="store_true", help="run one check and exit")
    parser.add_argument("--backfill", type=int, default=0, help="post N older matches and exit")
    parser.add_argument("--backfill-tier1", type=int, default=0, help="post N tier-1 main-event matches and exit")
    parser.add_argument("--backfill-league", type=int, default=0, help="post 3 previous matches from the given league id")
    parser.add_argument("--backfill-league-story", type=int, default=0, help="post preview+result history for all completed matches in the given league id")
    parser.add_argument("--story-count", type=int, default=0, help="limit --backfill-league-story to the first N matches in chronological order")
    parser.add_argument("--force-story-backfill", action="store_true", help="ignore sent state for --backfill-league-story")
    parser.add_argument("--any-league", action="store_true", help="use latest pro matches from any league for --backfill")
    parser.add_argument("--queue-status", action="store_true", help="print live/tracked queue diagnostics and exit")
    parser.add_argument("--post-preview", type=int, default=0, metavar="MATCH_ID", help="post preview for one exact match id")
    parser.add_argument("--post-result", type=int, default=0, metavar="MATCH_ID", help="post result for one exact match id")
    args = parser.parse_args()

    if args.validate_config:
        errors = validate_runtime_config()
        if errors:
            for error in errors:
                print(error)
            raise SystemExit(1)
        print("Runtime config is valid.")
        raise SystemExit(0)

    setup_logging()
    if args.queue_status:
        current = load_state()
        state.clear()
        state.update(current)
        print_queue_status()
        raise SystemExit(0)
    if args.post_preview and args.post_result:
        print("Use only one manual post command at a time: --post-preview or --post-result.")
        raise SystemExit(1)

    with state_writer(state):
        asyncio.run(
            main(
                run_once=args.once,
                backfill_count=args.backfill,
                backfill_tier1_count=args.backfill_tier1,
                current_league_backfill=args.backfill_league,
                league_story_backfill=args.backfill_league_story,
                league_story_count=args.story_count,
                force_story_backfill=args.force_story_backfill,
                any_league=args.any_league,
                post_preview_match_id=args.post_preview,
                post_result_match_id=args.post_result,
            )
        )


if __name__ == "__main__":
    cli_main()
