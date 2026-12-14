"""Production 2:1 Match Result and Picks & Bans renderers."""

import io

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageOps

import image_generator as assets
from formatter import display_game_number, display_series_label
from image_generator import (
    BLACK, BLUE, GOLD, MUTED, TEXT, WHITE, _fmt_duration, _fmt_k, _font, _font_cjk,
    _item_fallback_text, _needs_cjk_font, _paste_contain, _safe_name, _team_badge_text,
)

WIDE_SIZE = (1920, 960)
BG_TOP = "#020c16"
WIN_COLOR = "#24efae"
LOSE_COLOR = "#ff4157"
PREVIEW_RADIANT = BLUE
PREVIEW_DIRE = GOLD


def _text(draw, box, value, size, fill=WHITE, *, bold=True, align="center"):
    """Fit visible glyph bounds, including ascenders, inside a half-open cell."""
    x, y, right, bottom = box
    text = " ".join(str(value if value is not None else "—").split())
    if not text:
        return
    font_for = _font_cjk if _needs_cjk_font(text) else _font
    width, height = right - x, bottom - y
    while True:
        font = font_for(size, bold)
        l, t, r, b = draw.textbbox((0, 0), text, font=font)
        w, h = max(1, r - l), max(1, b - t)
        if w <= width and h <= height:
            break
        if size <= 12:
            # Narrow cells and exceptionally long handles still have to fit.
            ink = Image.new("L", (w, h))
            ImageDraw.Draw(ink).text((-l, -t), text, fill=255, font=font)
            h = min(h, height)
            draw.bitmap((x, y + (height - h) // 2), ink.resize((width, h), Image.Resampling.LANCZOS), fill)
            return
        size = max(12, min(size - 1, int(size * min(width / w, height / h))))
    if align == "center":
        x += (width - w) // 2
    elif align == "right":
        x += width - w
    draw.text((x - l, y + (height - h) // 2 - t), text, font=font, fill=fill)


def _canvas(match, header_h, *, preview=False):
    width, height = WIDE_SIZE
    shade = Image.radial_gradient("L").resize((width, height))
    image = ImageOps.colorize(shade, "#112937", "#010911")
    draw = ImageDraw.Draw(image)
    title = "MATCH PREVIEW" if preview else "DOTA 2"
    cut = 465 if preview else 335
    for x in (36, 50, 1854, 1868):
        draw.polygon([(x, header_h-9), (x+9, 10), (x+17, 10), (x+8, header_h-9)], fill=LOSE_COLOR)
    _text(draw, (83, 4, cut, header_h - 4), title, 42, align="left")
    _text(draw, (cut + 16, 4, width - cut - 16, header_h - 4),
          match.get("league_name") or "Tournament", 46, GOLD)
    _text(draw, (width - cut, 4, 1835, header_h - 4), "@dotawatch", 37, TEXT, align="right")
    return image


def _png(image):
    output = io.BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    return output


def _logo(image, logo, box, name):
    if logo and logo.getbbox():
        _paste_contain(image, logo.crop(logo.getbbox()), box)
    else:
        _text(ImageDraw.Draw(image), box, _team_badge_text(name), box[3] - box[1], TEXT)


def _team(match, side):
    info = match.get(f"{side}_team") or {}
    name = match.get(f"{side}_name") or info.get("name") or side.title()
    return name, assets._team_logo(info.get("logo_url"))


def _accent_panel(image, box, accent, *, slanted=False, mirror=False):
    """Dark body, angled inner reflection and a bright rim with a localized halo."""
    x, y, right, bottom = box
    w, h = right - x, bottom - y
    inset = 12
    mask = Image.new("L", (w, h))
    pen = ImageDraw.Draw(mask)
    pen.rounded_rectangle((0, 0, w - 1, h - 1), radius=min(15, h // 3), fill=255)
    if slanted:
        pen.polygon([(w, 0), (w - 36, h), (w, h)], fill=0)
    inner = ImageOps.expand(mask, 2).filter(ImageFilter.MinFilter(5))
    edge = ImageChops.subtract(mask, inner.crop((2, 2, w + 2, h + 2)))
    glow = ImageOps.expand(edge, inset).filter(ImageFilter.GaussianBlur(5))
    glow = glow.point(lambda a: min(140, a * 3))
    tint = ImageColor.getrgb(accent) if isinstance(accent, str) else accent
    panel = ImageOps.colorize(Image.linear_gradient("L").resize((w, h)), "#101d29", "#030b13")
    layer = Image.new("L", (w, h), 18)
    brush = ImageDraw.Draw(layer)
    brush.polygon([(0, 0), (68, 0), (30, h), (0, h)], fill=75)
    brush.polygon([(int(w * .62), 0), (w, 0), (w, h), (int(w * .68), h)], fill=42)
    panel.paste(tint, mask=layer)
    panel.paste(tint, mask=edge.point(lambda a: a * .74))
    ImageDraw.Draw(panel).polygon([(0, 0), (24, 0), (9, h), (0, h)], fill=tint)
    if mirror:
        mask, panel, glow = map(ImageOps.mirror, (mask, panel, glow))
    image.paste(panel, (x, y), mask)
    image.paste(tint, (x - inset, y - inset, right + inset, bottom + inset), glow)


def _team_panel(image, y, height, left, logo, name, kills, won):
    accent = WIN_COLOR if won else LOSE_COLOR
    x = 32 if left else 1068
    _accent_panel(image, (x, y, x + 820, y + height), accent, slanted=True, mirror=not left)
    draw = ImageDraw.Draw(image)

    def bounds(start, end, top=0, bottom=height):
        if not left:
            start, end = 820 - end, 820 - start
        return x + start, y + top, x + end, y + bottom

    _logo(image, logo, bounds(34, 197, 4, height - 4), name)
    compact = height < 60
    label = "WIN" if won else "LOSE"
    if compact:
        _text(draw, bounds(203, 490), name, 30)
        badge = bounds(498, 586, 6, height - 6)
        _text(draw, bounds(595, 773), f"{kills} KILLS", 28, accent if won else TEXT)
    else:
        _text(draw, bounds(205, 581, 4, height // 2 + 4), name, 43)
        badge = bounds(326, 460, height // 2 + 9, height - 6)
        _text(draw, bounds(586, 773, 4, height * 2 // 3), kills, 74, accent if won else TEXT)
        _text(draw, bounds(586, 773, height * 2 // 3 + 2, height - 6), "KILLS", 25, accent if won else TEXT)
    draw.rounded_rectangle(badge, radius=8, fill=accent)
    _text(draw, badge, label, 22 if compact else 27, BLACK)


def _series_labels(match):
    number = display_game_number(match)
    return [display_series_label(match), f"GAME {number}" if number else ""]


def _match_meta(image, match, y, height):
    draw = ImageDraw.Draw(image)
    labels = [*_series_labels(match), _fmt_duration(match.get("duration"))]
    labels = [s for s in labels if s]
    if height < 60:
        _text(draw, (858, y, 1062, y + height), " | ".join(labels), 22)
        return
    for i, label in enumerate(labels):
        top, bottom = y + height * i // len(labels), y + height * (i + 1) // len(labels)
        if label.startswith("BO"):
            draw.rounded_rectangle((904, top + 1, 1016, bottom - 1), 7, fill="#193644", outline="#6f9fad")
        _text(draw, (864, top + 2, 1056, bottom - 2), label, 30, TEXT if label.startswith("BO") else WHITE)


# Half-open horizontal coordinates, shared by headings, data and equipment.
_COLUMNS = {
    "HERO": (48, 124), "PLAYER": (132, 397), "K/D/A": (405, 535), "NET": (543, 653),
    "ITEMS": (661, 941), "BACKPACK": (949, 1089), "NEUT": (1097, 1161), "BUFFS": (1169, 1263),
    "LH/DN": (1271, 1365), "GPM": (1373, 1447), "XPM": (1455, 1528),
    "DMG": (1536, 1646), "HEAL": (1654, 1754), "TOWER": (1762, 1872),
}


def _equipment(image, draw, column, values, count, center, height):
    left, right = _COLUMNS[column]
    count = max(count, len(values))
    slot_w = (right - left - 4 * (count - 1)) // count
    slot_h = min(height - 6, slot_w * 3 // 4, 44)
    top = center - slot_h // 2
    for i in range(count):
        x = left + i * (slot_w + 4)
        box = x, top, x + slot_w, top + slot_h
        draw.rounded_rectangle(box, radius=4, fill=BLACK, outline="#41606e")
        if i < len(values) and values[i]:
            item = values[i]
            if not _paste_contain(image, assets._item_icon(item), box, padding=1):
                _text(draw, box, _item_fallback_text(item), 13, MUTED)


def _wide_rows(players):
    rows = []
    for player in players:
        rows.append(player)
        for unit in player.get("additional_units") or []:
            name = unit.get("unit_name") or unit.get("unitname") or ""
            bear = "bear" in name.lower() or player.get("hero_short_name") == "lone_druid"
            if bear or any(unit.get(key) for key in ("items", "backpack", "neutral_item", "buffs")):
                rows.append({**unit, "is_unit": True, "is_bear_unit": bear,
                             "name": "Spirit Bear" if bear else name or "Unit"})
    return rows


def _draw_result_row(image, draw, player, y, height):
    center = y + height // 2
    unit = player.get("is_unit")
    portrait = assets._spirit_bear_image() if player.get("is_bear_unit") else assets._hero_image(player.get("hero_short_name"))
    size = min(60, height - 6)
    top = center - size // 2
    if portrait:
        _paste_contain(image, portrait, (86 - size // 2, top, 86 + size // 2, top + size))
    elif not unit:
        _text(draw, (48, top, 124, top + size), player.get("hero_id"), 18, MUTED)
    if unit:
        _text(draw, (132, y, 397, y + height), player["name"], 20, GOLD, align="left")
    else:
        _text(draw, (132, y + 4, 397, center), _safe_name(player.get("name")), 24, align="left")
        _text(draw, (132, center + 1, 397, y + height - 4), player.get("hero_name"), 20,
              TEXT, bold=False, align="left")

    def pair(*keys):
        return "/".join(str(player[k]) if player.get(k) is not None else "—" for k in keys)

    stats = (
        ("K/D/A", pair("kills", "deaths", "assists"), WHITE),
        ("NET", _fmt_k(player.get("net_worth")), GOLD),
        ("LH/DN", pair("last_hits", "denies"), TEXT),
        ("GPM", player.get("gold_per_min"), TEXT),
        ("XPM", player.get("xp_per_min"), TEXT),
        ("DMG", _fmt_k(player.get("hero_damage")), LOSE_COLOR),
        ("HEAL", _fmt_k(player.get("hero_healing")), WIN_COLOR),
        ("TOWER", _fmt_k(player.get("tower_damage")), BLUE),
    )
    for column, value, color in stats:
        x1, x2 = _COLUMNS[column]
        if unit and value in (None, "—", "—/—", "—/—/—"):
            continue
        _text(draw, (x1, y + 2, x2, y + height - 2), value, 24, color)

    _equipment(image, draw, "ITEMS", player.get("items") or [], 6, center, height)
    _equipment(image, draw, "BACKPACK", player.get("backpack") or [], 3, center, height)
    _equipment(image, draw, "NEUT", [player.get("neutral_item")], 1, center, height)
    _equipment(image, draw, "BUFFS", player.get("buffs") or [], 3, center, height)


def _draw_wide_team(image, y, rows, name, logo, accent, player_height):
    draw = ImageDraw.Draw(image)
    _accent_panel(image, (32, y, 1888, y + 27), accent)
    _logo(image, logo, (59, y + 2, 142, y + 25), name)
    _text(draw, (152, y + 1, 1848, y + 25), name, 25, align="left")
    for label, (x1, x2) in _COLUMNS.items():
        _text(draw, (x1, y + 28, x2, y + 48), label, 18, TEXT, align="left" if label == "PLAYER" else "center")
    row_y = y + 52
    for i, player in enumerate(rows):
        height = 44 if player.get("is_unit") else player_height
        draw.rectangle((34, row_y, 1885, row_y + height - 1), fill="#07131d" if i % 2 else "#0b1d29")
        draw.line((43, row_y, 1877, row_y), fill="#243e4d")
        _draw_result_row(image, draw, player, row_y, height)
        row_y += height
    draw.rounded_rectangle((32, y, 1887, row_y + 3), radius=13, outline="#6894a6")
    return row_y + 4


def render_result(match: dict) -> io.BytesIO:
    if type(match.get("radiant_win")) is not bool:
        raise ValueError("Result requires a confirmed winner")
    if any(type(match.get(key)) is not int or match[key] < 0 for key in ("radiant_score", "dire_score")):
        raise ValueError("Result requires both kill totals")
    players = match.get("players") or []
    teams = []
    for side in ("radiant", "dire"):
        score = match.get(f"{side}_score")
        roster = [p for p in players if p.get("isRadiant") is (side == "radiant")]
        if len(roster) > 5:
            raise ValueError("Too many players on one side")
        teams.append((*_team(match, side), score, _wide_rows(roster)))

    extras = sum(bool(row.get("is_unit")) for *_, rows in teams for row in rows)
    # Fixed 66 px players and 44 px units for all four Spirit Bear configurations.
    header, gap, center, top, between = (
        (52, 8, 92, 166, 8) if not extras else
        (44, 4, 76, 128, 4) if extras == 1 else
        (44, 2, 40, 88, 2)
    )
    player_height = min(66, (950 - top - between - 2 * 56 - extras * 44) // 10)
    if player_height < 36:
        raise ValueError("Additional units exceed the space on one result card")
    image = _canvas(match, header)
    _match_meta(image, match, header + gap, center)
    for index, (name, logo, kills, rows) in enumerate(teams):
        won = match["radiant_win"] == (index == 0)
        _team_panel(image, header + gap, center, index == 0, logo, name, kills, won)
        top = _draw_wide_team(image, top, rows, name, logo, WIN_COLOR if won else LOSE_COLOR, player_height) + between
    return _png(image)


def _draw_pick(image, player, x, width, accent):
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((x, 310, x + width - 1, 650), radius=10, fill="#102735", outline="#426776")
    portrait = assets._hero_image(player.get("hero_short_name") or "")
    # Steam usually serves landscape portraits. Fit the whole source and keep
    # a soft continuation of its colors behind it instead of clipping faces.
    if portrait:
        backdrop = portrait.resize((1, 12)).resize((width - 4, 220)).convert("RGB")
        backdrop = Image.blend(Image.new("RGB", backdrop.size, BG_TOP), backdrop, .46)
        image.paste(backdrop, (x + 2, 316))
        _paste_contain(image, portrait, (x + 2, 316, x + width - 2, 536))
    else:
        _text(draw, (x + 4, 316, x + width - 4, 536), player.get("hero_id"), 32, MUTED)
    draw.line((x + 1, 537, x + width - 2, 537), fill=accent, width=3)
    _text(draw, (x + 4, 547, x + width - 4, 591), _safe_name(player.get("name")), 29)
    _text(draw, (x + 4, 598, x + width - 4, 635), player.get("hero_name"), 23, TEXT, bold=False)


def _draw_bans(image, bans, x, width):
    draw = ImageDraw.Draw(image)
    count = max(7, len(bans))
    gap = 8
    slot = (width + gap) // count - gap
    for i in range(count):
        left = x + i * (slot + gap)
        right = left + slot
        draw.rounded_rectangle((left, 734, right - 1, 842), radius=8, fill="#152633", outline="#41606e")
        if i >= len(bans):
            continue
        hero = bans[i]
        portrait = assets._hero_image(hero.get("hero_short_name") or "")
        if portrait:
            gray = ImageOps.colorize(ImageOps.grayscale(portrait), "#0b1923", "#c0ced9")
            _paste_contain(image, gray, (left + 2, 736, right - 2, 840))
        else:
            label = hero.get("hero_name") or hero.get("hero_id") or "—"
            _text(draw, (left + 2, 766, right - 2, 830), label, 17, TEXT)
        draw.line((right - 23, 741, right - 9, 755), fill="#ff868b", width=4)
        draw.line((right - 23, 755, right - 9, 741), fill="#ff868b", width=4)


def render_preview(match: dict) -> io.BytesIO:
    image = _canvas(match, 98, preview=True)
    draw = ImageDraw.Draw(image)
    draw.line((44, 99, 1876, 99), fill="#41606e", width=2)
    draw.line((44, 99, 254, 99), fill=GOLD, width=3)
    for i, side in enumerate(("radiant", "dire")):
        left = 44 + 932 * i
        right = left + 900
        accent = PREVIEW_RADIANT if side == "radiant" else PREVIEW_DIRE
        name, logo = _team(match, side)
        draw.rounded_rectangle((left, 137, right - 1, 877), radius=17, fill="#0b1b26", outline="#436372", width=2)
        _accent_panel(image, (left, 137, right, 240), accent)
        _logo(image, logo, (left + 26, 150, left + 172, 226), name)
        _text(draw, (left + 192, 146, right - 190, 231), name, 56, align="left")
        _text(draw, (right - 180, 146, right - 25, 231), side.upper(), 28, accent, align="right")
        draw.line((left + 20, 239, right - 20, 239), fill=accent, width=3)
        _text(draw, (left + 20, 250, right - 20, 299), "PICKS", 32, TEXT, align="left")
        _text(draw, (left + 20, 672, right - 20, 721), "BANS", 32, TEXT, align="left")
        radiant = side == "radiant"
        picks = [p for p in match.get("players") or [] if p.get("isRadiant") is radiant]
        bans = [b for b in match.get("bans") or [] if b.get("is_radiant") is radiant]
        if len(picks) > 5:
            raise ValueError("Too many picks on one side")
        for idx, player in enumerate(picks):
            _draw_pick(image, player, left + 20 + idx * 174, 164, accent)
        _draw_bans(image, bans, left + 20, 860)
    metadata = _series_labels(match)
    _text(draw, (44, 888, 1876, 948), "  /  ".join(filter(None, metadata)), 36, GOLD)
    return _png(image)
