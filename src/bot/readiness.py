from __future__ import annotations

import logging

from config import MIN_PREVIEW_BANS
from image_generator import _item_image

logger = logging.getLogger(__name__)


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dict_list(value) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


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


def has_complete_draft(details: dict) -> bool:
    details = _dict_or_empty(details)
    raw_players = details.get("players")
    if not isinstance(raw_players, list) or len(raw_players) != 10:
        return False
    if any(not isinstance(p, dict) or type(p.get("isRadiant")) is not bool for p in raw_players):
        return False
    ids = {_coerce_int(p.get("hero_id")) for p in raw_players}
    return len(ids) == 10 and min(ids) > 0 and sum(p["isRadiant"] for p in raw_players) == 5


def has_enough_bans(details: dict) -> bool:
    details = _dict_or_empty(details)
    raw_bans = details.get("bans")
    if not isinstance(raw_bans, list) or len(raw_bans) < MIN_PREVIEW_BANS:
        return False
    if any(not isinstance(b, dict) or type(b.get("is_radiant")) is not bool for b in raw_bans):
        return False
    picks = {_coerce_int(p.get("hero_id")) for p in _dict_list(details.get("players"))}
    ids = {_coerce_int(b.get("hero_id")) for b in raw_bans}
    if len(ids) != len(raw_bans) or picks & ids or any(hero <= 0 for hero in ids):
        return False
    return True


def snapshot_has_final_result(snapshot: dict) -> bool:
    snapshot = _dict_or_empty(snapshot)
    if type(snapshot.get("radiant_win")) is not bool:
        return False
    return _coerce_int(snapshot.get("duration")) > 0 and bool(_dict_list(snapshot.get("players")))


def result_ready(details: dict) -> bool:
    details = _dict_or_empty(details)
    return (snapshot_has_final_result(details) and has_complete_draft(details)
            and all(type(details.get(key)) is int and details[key] >= 0
                    for key in ("radiant_score", "dire_score")))


def result_asset_gaps(details: dict) -> tuple[list[str], list[str], list[str]]:
    details = _dict_or_empty(details)
    players = _dict_list(details.get("players"))
    require_neutral_items = _coerce_int(details.get("duration")) >= 7 * 60
    missing_neutral = []
    missing_neutral_icon = []
    missing_buff_icon = []
    for player in players:
        player_name = player.get("name") or player.get("hero_name") or "Player"
        hero_name = player.get("hero_name") or ""
        neutral = player.get("neutral_item")
        if isinstance(neutral, dict) and neutral:
            if not _item_image(neutral.get("short_name") or ""):
                missing_neutral_icon.append(f"{player_name}/{hero_name}:{neutral.get('short_name') or neutral.get('id')}")
        elif require_neutral_items:
            missing_neutral.append(f"{player_name}/{hero_name}")
        for buff in _dict_list(player.get("buffs")):
            if not _item_image(buff.get("short_name") or ""):
                missing_buff_icon.append(f"{player_name}/{hero_name}:{buff.get('short_name') or buff.get('id')}")
    return missing_neutral, missing_neutral_icon, missing_buff_icon


def log_result_asset_quality(match_id: int, details: dict) -> bool:
    players = _dict_list(_dict_or_empty(details).get("players"))
    missing_neutral, missing_neutral_icon, missing_buff_icon = result_asset_gaps(details)
    logger.info(
        "Result assets match %s: players=%s neutral_missing=%s neutral_icon_missing=%s buff_icon_missing=%s",
        match_id,
        len(players),
        len(missing_neutral),
        len(missing_neutral_icon),
        len(missing_buff_icon),
    )
    if missing_neutral or missing_neutral_icon or missing_buff_icon:
        logger.warning(
            "Result asset gaps match %s: neutral_missing=%s neutral_icon_missing=%s buff_icon_missing=%s",
            match_id,
            missing_neutral[:10],
            missing_neutral_icon[:10],
            missing_buff_icon[:10],
        )
    return not (missing_neutral or missing_neutral_icon or missing_buff_icon)
