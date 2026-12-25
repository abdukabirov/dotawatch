from html import escape

from config import DEFAULT_STREAM_URL, LEAGUE_NAMES, resolve_tier1_league_name


def _clip(value: str, limit: int = 36) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(limit - 3, 0)].rstrip() + "..."


def _b(value: str, limit: int = 36) -> str:
    return f"<b>{escape(_clip(value, limit))}</b>"


def _e(value: str, limit: int = 36) -> str:
    return escape(_clip(value, limit))


def _plain(value: str, limit: int = 36) -> str:
    return escape(_clip(value, limit))


def _fit_team_names(radiant_name: str, dire_name: str, budget: int = 46) -> tuple[str, str]:
    radiant = " ".join(str(radiant_name or "Radiant").split())
    dire = " ".join(str(dire_name or "Dire").split())
    if len(radiant) + len(dire) <= budget:
        return escape(radiant), escape(dire)

    if len(radiant) <= 22:
        radiant_limit = len(radiant)
    elif len(dire) <= 22:
        radiant_limit = budget - len(dire)
    else:
        radiant_limit = budget // 2
    dire_limit = budget - radiant_limit
    return _plain(radiant, radiant_limit), _plain(dire, dire_limit)


def _winner_side(match: dict) -> bool:
    winner = match.get("radiant_win")
    if type(winner) is not bool:
        raise ValueError("Unconfirmed match winner")
    return winner


def display_series_label(match: dict) -> str:
    best_of = match.get("best_of")
    if type(best_of) is int and best_of in (1, 2, 3, 5):
        return f"BO{best_of}"
    label = str(match.get("series_label") or "").upper()
    return label if label in ("BO1", "BO2", "BO3", "BO5") else ""


def series_context_is_reliable(match: dict) -> bool:
    best_of = match.get("best_of")
    number = match.get("game_number")
    wins = match.get("series_score")
    if type(best_of) is not int or best_of not in (2, 3, 5):
        return False
    if type(number) is not int or not 1 <= number <= best_of:
        return False
    if not isinstance(wins, dict):
        return False
    r, d = wins.get("radiant"), wins.get("dire")
    if any(type(value) is not int or value < 0 for value in (r, d)):
        return False
    after = match.get("score_includes_current", False)
    if type(after) is not bool or r + d != number - 1 + int(after):
        return False
    # No team can have clinched the series before this map.
    limit = best_of // 2
    if not after:
        return max(r, d) <= limit
    winner = match.get("radiant_win")
    if type(winner) is bool:
        return 0 <= r - int(winner) <= limit and 0 <= d - int(not winner) <= limit
    return max(r, d) <= limit + 1


def display_game_number(match: dict) -> int | None:
    if match.get("series_reliable") is False or not series_context_is_reliable(match):
        return None
    return match["game_number"]


def _series_meta_line(match: dict) -> str:
    parts = []
    if match.get("is_grand_final"):
        parts.append("Grand Final")
    label = display_series_label(match)
    if label:
        parts.append(label)

    game_line = _game_line(match)
    if game_line:
        parts.append(game_line)

    return " | ".join(parts)


def _preview_matchup_line(radiant_name: str, dire_name: str, match: dict) -> str:
    radiant, dire = _fit_team_names(radiant_name, dire_name)
    series_score = _display_series_score(match)
    if series_score is not None:
        radiant_series = int(series_score.get("radiant", 0))
        dire_series = int(series_score.get("dire", 0))
        return f"{radiant} [{radiant_series}:{dire_series}] {dire}"
    return f"{radiant} vs {dire}"


def _display_series_score(match: dict) -> dict | None:
    return match["series_score"] if display_game_number(match) is not None else None


def _series_tag(match: dict) -> str:
    label = display_series_label(match)
    return f"[{label.lower()}]" if label else ""


def _game_line(match: dict) -> str:
    number = display_game_number(match)
    return f"Game {number}" if number is not None else ""


def build_result_caption(match: dict) -> str:
    league_id = match.get("leagueid") or match.get("league_id", 0)
    league_name = resolve_tier1_league_name(league_id, match.get("league_name") or LEAGUE_NAMES.get(league_id, ""))
    radiant_name = match.get("radiant_name") or "Radiant"
    dire_name = match.get("dire_name") or "Dire"
    radiant_score, dire_score = match.get("radiant_score"), match.get("dire_score")
    if any(type(score) is not int or score < 0 for score in (radiant_score, dire_score)):
        raise ValueError("Unconfirmed kills score")
    radiant_win = _winner_side(match)

    winner = radiant_name if radiant_win else dire_name

    duration_sec = int(match.get("duration") or 0)
    minutes, seconds = divmod(duration_sec, 60)
    duration = f"{minutes}:{seconds:02d}"
    series_score = _display_series_score(match)
    series_meta = _series_meta_line(match)
    game_line = _game_line(match)
    lines = [_b(league_name, 52), ""]
    radiant_display, dire_display = _fit_team_names(radiant_name, dire_name)
    if series_score is not None:
        radiant_series = int(series_score.get("radiant", 0))
        dire_series = int(series_score.get("dire", 0))
        matchup = f"{radiant_display} [{radiant_series}:{dire_series}] {dire_display}"
    else:
        matchup = f"{radiant_display} vs {dire_display}"
    lines.append(matchup)
    if series_meta:
        lines.append(_e(series_meta, 42))
    elif game_line:
        lines.append(_e(game_line, 24))
    lines.append("")
    lines.append(f"<b>Winner:</b> {_b(winner, 30)}")
    lines.append(f"<b>Score:</b> {radiant_score} - {dire_score}")
    lines.append(f"<b>Time:</b> {duration}")
    return "\n".join(lines)


def build_preview_caption(match: dict) -> str:
    league_id = match.get("leagueid") or match.get("league_id", 0)
    league_name = resolve_tier1_league_name(league_id, match.get("league_name") or LEAGUE_NAMES.get(league_id, ""))
    radiant_name = match.get("radiant_name") or "Radiant"
    dire_name = match.get("dire_name") or "Dire"
    game_line = _game_line(match)
    series_tag = _series_tag(match)
    matchup = _preview_matchup_line(radiant_name, dire_name, match)
    if series_tag:
        matchup = f"{matchup} {series_tag}"
    lines = [_b(league_name, 52), "", matchup, ""]
    if game_line:
        lines.append(game_line)
    stream_url = str(match.get("stream_url") or DEFAULT_STREAM_URL or "").strip()
    if stream_url:
        lines.append(stream_url)
    return "\n".join(lines)
