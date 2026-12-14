"""Keep a provider's side-dependent fields together when aligning a match."""

SIDES = ("radiant", "dire")


def team_id(match: dict, side: str) -> int:
    team = match.get(f"{side}_team") or {}
    values = [team.get("id"), team.get("team_id"), match.get(f"{side}_team_id"),
              match.get(f"{side}_id"), match.get(f"team_id_{side}")]
    ids = {int(value) for value in values if value and int(value) > 0}
    if len(ids) > 1:
        raise ValueError("Inconsistent team identifiers")
    return next(iter(ids), 0)


def team_name(match: dict, side: str) -> str:
    team = match.get(f"{side}_team") or {}
    return team.get("name") or team.get("team_name") or match.get(f"{side}_name") or ""


def align_sides(source: dict, reference: dict) -> dict:
    """Return a copy in reference order. Refuse contradictory team or match IDs."""
    if source.get("match_id") and reference.get("match_id"):
        if int(source["match_id"]) != int(reference["match_id"]):
            raise ValueError("Different match identifiers")
    a, b = (team_id(source, side) for side in SIDES)
    x, y = (team_id(reference, side) for side in SIDES)
    if (a and a == b) or (x and x == y):
        raise ValueError("Duplicate team identifier")
    same = (not a or not x or a == x) and (not b or not y or b == y)
    if same:
        return dict(source)
    if (a and y and a != y) or (b and x and b != x) or not ({a, b} & {x, y} - {0}):
        raise ValueError("Different teams in provider data")

    result = dict(source)
    for pattern in ("{}_team", "{}_team_id", "{}_id", "team_id_{}", "{}_name", "{}_score",
                    "{}_logo_id", "team_logo_{}", "{}_series_wins"):
        left, right = (pattern.format(s) for s in SIDES)
        if left in source or right in source:
            result[left], result[right] = source.get(right), source.get(left)
    if type(source.get("radiant_win")) is bool:
        result["radiant_win"] = not source["radiant_win"]
    for field in ("series_score", "scoreboard"):
        if isinstance(source.get(field), dict):
            block = source[field]
            result[field] = dict(block, radiant=block.get("dire"), dire=block.get("radiant"))
    for field in ("players", "picks", "bans", "picks_bans"):
        if field not in source:
            continue
        entries = []
        for entry in source[field] or []:
            copy = dict(entry)
            for key in ("isRadiant", "is_radiant"):
                if type(copy.get(key)) is bool:
                    copy[key] = not copy[key]
            if copy.get("team") in (0, 1):
                copy["team"] = 1 - copy["team"]
            if copy.get("player_slot") is not None:
                copy["player_slot"] = int(copy["player_slot"]) ^ 128
            entries.append(copy)
        result[field] = entries
    return result


def apply_snapshot(details: dict, snapshot: dict, match_summary: dict | None = None) -> dict:
    """OpenDota determines orientation. Live summary scores are never final."""
    summary = match_summary or {}
    reference = snapshot if any(team_id(snapshot, s) for s in SIDES) else details
    if not any(team_id(reference, s) for s in SIDES):
        reference = summary
    merged = align_sides(details, reference)
    summary = align_sides(summary, reference)
    for side in SIDES:
        team = dict(merged.get(f"{side}_team") or {})
        official = snapshot.get(f"{side}_team") or {}
        ids = {team_id(m, side) for m in (snapshot, merged, summary)} - {0}
        if len(ids) > 1:
            raise ValueError("Conflicting team identities")
        team["id"] = next(iter(ids), 0)
        team["logo_url"] = official.get("logo_url") or team.get("logo_url") or ""
        merged[f"{side}_team"] = team
        merged[f"{side}_team_id"] = team["id"]
        name = team_name(snapshot, side) or team_name(merged, side)
        if not name or name in ("Radiant", "Dire"):
            name = team_name(summary, side) or side.title()
        merged[f"{side}_name"] = name
        key = f"{side}_score"
        if snapshot.get(key) is not None:
            merged[key] = int(snapshot[key])
    if type(snapshot.get("radiant_win")) is bool:
        merged["radiant_win"] = snapshot["radiant_win"]
    for key in ("duration", "leagueid"):
        if snapshot.get(key) is not None:
            merged[key] = int(snapshot[key])
    details.update(merged)
    return details
