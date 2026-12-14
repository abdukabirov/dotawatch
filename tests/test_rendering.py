import asyncio
import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import image_generator as cards
from src.bot.readiness import has_enough_bans
from src.services import wide_cards
from src.services.image_service import ImageService


def _match():
    return {
        "radiant_name": "DO KONCA", "dire_name": "1win",
        "radiant_score": 20, "dire_score": 33, "radiant_win": False,
        "best_of": 3, "series_label": "BO3", "game_number": 2,
        "series_score": {"radiant": 0, "dire": 2},
        "score_includes_current": True, "series_reliable": True,
        "duration": 2338, "league_name": "DreamLeague Season 30",
        "players": [
            {"name": f"Player {i}", "hero_short_name": f"pick{i}", "isRadiant": i % 2 == 0}
            for i in range(10)
        ],
        "bans": [
            {"hero_short_name": f"ban{i}", "is_radiant": i % 2 == 0} for i in range(14)
        ],
    }


@patch.object(cards, "_download_image", side_effect=AssertionError("unexpected network"))
class CardTests(unittest.TestCase):
    def assert_png(self, stream):
        with Image.open(stream) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1920, 960))
            image.verify()

    def test_all_bear_layouts(self, _network):
        for bear_sides in ((), (0,), (1,), (0, 1)):
            with self.subTest(bears=bear_sides):
                match = _match()
                for idx in bear_sides:
                    match["players"][idx].update(hero_short_name="lone_druid", additional_units=[{
                        "unit_name": "npc_dota_lone_druid_bear4",
                        "items": [{"short_name": "boots"}], "backpack": [{"short_name": "blink"}],
                        "neutral_item": {"short_name": "orb"}, "buffs": [{"short_name": "shard"}],
                    }])
                with patch.object(cards, "_hero_image", return_value=None) as portrait, \
                     patch.object(cards, "_spirit_bear_image", return_value=None) as bear, \
                     patch.object(cards, "_item_icon", return_value=None) as icon, \
                     patch.object(wide_cards, "_draw_result_row", wraps=wide_cards._draw_result_row) as rows:
                    self.assert_png(wide_cards.render_result(match))
                self.assertEqual(portrait.call_count, 10)
                self.assertEqual(bear.call_count, len(bear_sides))
                self.assertEqual([c.args[0]["short_name"] for c in icon.call_args_list],
                                 ["boots", "blink", "orb", "shard"] * len(bear_sides))
                bounds = [call.args[-2:] for call in rows.call_args_list]
                self.assertEqual(sum(h == 66 for y, h in bounds), 10)
                self.assertEqual(sum(h == 44 for y, h in bounds), len(bear_sides))
                self.assertTrue(all(y + h <= next_y for (y, h), (next_y, _) in zip(bounds, bounds[1:])))
                self.assertLessEqual(sum(bounds[-1]), 950)

    def test_result_uses_teams_and_explicit_winner(self, _network):
        self.assertEqual(tuple(wide_cards._COLUMNS), (
            "HERO", "PLAYER", "K/D/A", "NET", "ITEMS", "BACKPACK", "NEUT",
            "BUFFS", "LH/DN", "GPM", "XPM", "DMG", "HEAL", "TOWER",
        ))
        for winner in (False, True):
            match = {**_match(), "radiant_win": winner}
            with patch.object(cards, "_hero_image", return_value=None), \
                 patch.object(wide_cards, "_team_panel", wraps=wide_cards._team_panel) as panel:
                self.assert_png(wide_cards.render_result(match))
            self.assertEqual([c.args[-3:] for c in panel.call_args_list],
                             [("DO KONCA", 20, winner), ("1win", 33, not winner)])
        with self.assertRaises(ValueError):
            cards.generate_match_result_image({**_match(), "radiant_win": None})
        with self.assertRaises(ValueError):
            wide_cards.render_result({**_match(), "radiant_win": None})

    def test_production_image_service_uses_approved_renderers(self, _network):
        match = _match()
        result = io.BytesIO(b"result-png")
        preview = io.BytesIO(b"preview-png")
        service = ImageService()
        with patch.object(wide_cards, "render_result", return_value=result) as result_renderer, \
             patch.object(wide_cards, "render_preview", return_value=preview) as preview_renderer:
            self.assertIs(asyncio.run(service.generate_result_image(match)), result)
            self.assertIs(asyncio.run(service.generate_preview_image(match)), preview)
        result_renderer.assert_called_once_with(match)
        preview_renderer.assert_called_once_with(match)

    def test_wide_renderers_use_existing_team_hero_and_item_asset_loaders(self, _network):
        match = _match()
        radiant_logo = "https://steamcdn-a.akamaihd.net/apps/dota2/images/team_logos/12.png"
        dire_logo = "https://steamcdn-a.akamaihd.net/apps/dota2/images/team_logos/19.png"
        match["radiant_team"] = {"logo_url": radiant_logo}
        match["dire_team"] = {"logo_url": dire_logo}
        match["players"][0]["items"] = [{"short_name": "boots"}]
        asset = Image.new("RGBA", (64, 36), "#31a9c4")
        with patch.object(cards, "_team_logo", return_value=asset) as logos, \
             patch.object(cards, "_hero_image", return_value=asset) as heroes, \
             patch.object(cards, "_item_icon", return_value=asset) as items:
            wide_cards.render_result(match)
            wide_cards.render_preview(match)
        self.assertEqual([call.args[0] for call in logos.call_args_list],
                         [radiant_logo, dire_logo, radiant_logo, dire_logo])
        self.assertEqual(heroes.call_count, 10 + 10 + 14)
        items.assert_called_once_with({"short_name": "boots"})

    def test_image_service_rendering_is_off_loop_and_propagates_errors(self, _network):
        def slow_renderer(_match):
            time.sleep(0.04)
            return io.BytesIO(b"png")

        async def exercise():
            done = False
            ticks = 0

            async def heartbeat():
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.001)

            pulse = asyncio.create_task(heartbeat())
            output = await ImageService(preview_renderer=slow_renderer).generate_preview_image({})
            done = True
            await pulse
            self.assertEqual(output.getvalue(), b"png")
            self.assertGreaterEqual(ticks, 3)

        asyncio.run(exercise())

        def failing_renderer(_match):
            raise ValueError("offline renderer failure")

        with self.assertRaisesRegex(ValueError, "offline renderer failure"):
            asyncio.run(ImageService(result_renderer=failing_renderer).generate_result_image({}))

    def test_cancelled_image_render_leaves_event_loop_responsive(self, _network):
        started = threading.Event()
        release = threading.Event()

        def blocked_renderer(_match):
            started.set()
            release.wait(timeout=2)
            return io.BytesIO(b"png")

        async def exercise():
            done = False
            ticks = 0

            async def heartbeat():
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.001)

            pulse = asyncio.create_task(heartbeat())
            render = asyncio.create_task(
                ImageService(result_renderer=blocked_renderer).generate_result_image({})
            )
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            render.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await render
            await asyncio.sleep(0.02)
            self.assertGreaterEqual(ticks, 2)
            done = True
            await pulse

        try:
            asyncio.run(exercise())
        finally:
            release.set()

    def test_preview_preserves_draft_order_and_all_bans(self, _network):
        match = _match()
        match["bans"].append({"hero_short_name": "ban14", "is_radiant": True})
        with patch.object(cards, "_hero_image", return_value=None) as portrait:
            self.assert_png(wide_cards.render_preview(match))
        expected = []
        for side in (True, False):
            expected.extend(p["hero_short_name"] for p in match["players"] if p["isRadiant"] == side)
            expected.extend(b["hero_short_name"] for b in match["bans"] if b["is_radiant"] == side)
        self.assertEqual([call.args[0] for call in portrait.call_args_list], expected)

    def test_readiness_accepts_more_than_seven_bans_on_one_side(self, _network):
        match = _match()
        for index, ban in enumerate(match["bans"]):
            ban["hero_id"] = 20 + index
            ban["is_radiant"] = index < 8
        match["bans"].append({"hero_id": 40, "is_radiant": False})
        self.assertTrue(has_enough_bans(match))  # 8 radiant / 7 dire

        match["bans"].pop()
        match["bans"][-1]["is_radiant"] = False
        self.assertTrue(has_enough_bans(match))  # 8 radiant / 6 dire, 14 total

    def test_preview_matches_approved_title_and_team_accents(self, _network):
        match = _match()
        with patch.object(cards, "_team_logo", return_value=None), \
             patch.object(cards, "_hero_image", return_value=None), \
             patch.object(wide_cards, "_text", wraps=wide_cards._text) as draw_text, \
             patch.object(wide_cards, "_accent_panel", wraps=wide_cards._accent_panel) as panels:
            self.assert_png(wide_cards.render_preview(match))
        self.assertIn("MATCH PREVIEW", [call.args[2] for call in draw_text.call_args_list])
        accents = [call.args[2] for call in panels.call_args_list]
        self.assertEqual(accents, [wide_cards.PREVIEW_RADIANT, wide_cards.PREVIEW_DIRE])

    def test_no_cropping(self, _network):
        portrait = Image.new("RGBA", (160, 90), "white")
        canvas = Image.new("RGB", (60, 60))
        cards._paste_contain(canvas, portrait, (0, 0, 60, 60))
        self.assertEqual(canvas.getbbox(), (0, 13, 60, 47))

    def test_current_preview_preserves_all_bans(self, _network):
        match = _match()
        match["bans"].append({"hero_short_name": "extra", "is_radiant": True})
        with patch.object(cards, "_hero_image", return_value=None) as portraits:
            cards.generate_match_preview_image(match)
        self.assertIn("extra", [call.args[0] for call in portraits.call_args_list])

    def test_result_keeps_unit_loadouts_and_absent_stats(self, _network):
        match = _match()
        player = match["players"][0]
        player.update(hero_short_name="lone_druid", kills=None, deaths=0, last_hits=None, denies=0)
        player["additional_units"] = [{"unit_name": "spirit_bear", "buffs": [{"short_name": "orb"}]}]
        with patch.object(cards, "_hero_image", return_value=None), \
             patch.object(cards, "_spirit_bear_image", return_value=None), \
             patch.object(cards, "_item_icon", return_value=None) as icon, \
             patch.object(cards, "_draw_result_cell_text", wraps=cards._draw_result_cell_text) as cells:
            cards.generate_match_result_image(match)
        icon.assert_called_once_with({"short_name": "orb"})
        stats = {c.args[3]: c.args[5] for c in cells.call_args_list[:10]}
        self.assertEqual(stats["k"], "—")
        self.assertEqual(stats["d"], "0")
        self.assertEqual(stats["lh_dn"], "—/0")

    def test_series_label_and_number(self, _network):
        match = _match()
        self.assertEqual(cards._map_label(match), "Map 2")
        self.assertEqual(cards._map_label({**match, "best_of": 1}), "")
        self.assertEqual(cards._map_label({**match, "series_reliable": False}), "")
        self.assertEqual(cards._map_label({**match, "game_number": 3}), "")


class AssetTests(unittest.TestCase):
    def test_pixel_limit_checked_before_decode(self):
        with patch.object(cards.Image, "open") as opened:
            opened.return_value.__enter__.return_value.size = (4000, 4000)
            self.assertIsNone(cards._decode_image(io.BytesIO()))
            opened.return_value.__enter__.return_value.convert.assert_not_called()
            opened.return_value.__enter__.return_value.thumbnail.assert_not_called()

    def test_asset_cache_and_invalid_image(self):
        url = "https://cdn.cloudflare.steamstatic.com/example.png"
        buf = io.BytesIO()
        Image.new("RGBA", (1920, 1080)).save(buf, "PNG")
        with tempfile.TemporaryDirectory() as path, \
             patch.object(cards, "_download_image", return_value=buf.getvalue()) as download:
            folder = Path(path) / "icons"
            first = cards._fetch_png(url, folder)
            second = cards._fetch_png(url, folder)
            self.assertEqual(first.size, second.size)
            self.assertLessEqual(first.width, 512)
            self.assertEqual(first.width * 9, first.height * 16)
            self.assertEqual(download.call_count, 1)
            for error in (Image.DecompressionBombError, Image.DecompressionBombWarning, OSError):
                with self.subTest(error=error), patch.object(cards.Image, "open", side_effect=error):
                    self.assertIsNone(cards._fetch_png(url, folder))
