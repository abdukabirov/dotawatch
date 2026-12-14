import unittest
from unittest.mock import patch

from formatter import build_result_caption, display_game_number
from src.bot import main
from src.bot.readiness import result_asset_gaps


class MatchContextTests(unittest.TestCase):
    def test_missing_winner_never_falls_back_to_kills(self):
        for value in (None, "false", 0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                build_result_caption(dict(radiant_win=value, radiant_score=14, dire_score=0))

    def test_opposite_team_ids_reorient_all_fields(self):
        details = dict(radiant_team={"id": 2, "logo_url": "b"}, dire_team={"id": 1, "logo_url": "a"},
                       radiant_name="B", dire_name="A", radiant_win=True, radiant_score=33, dire_score=20,
                       players=[{"isRadiant": True}], series_score={"radiant": 2, "dire": 0})
        snapshot = dict(radiant_team_id=1, dire_team_id=2, radiant_team={"name": "Alpha"})
        main._apply_official_snapshot_result(details, snapshot, {"radiant_team_id": 2, "dire_team_id": 1,
                                                                  "radiant_name": "B", "dire_name": "A"})
        self.assertEqual(details["radiant_name"], "Alpha")
        self.assertEqual(details["radiant_team"]["logo_url"], "a")
        self.assertIs(details["players"][0]["isRadiant"], False)
        self.assertIs(details["radiant_win"], False)
        self.assertEqual(details["series_score"], {"radiant": 0, "dire": 2})
        self.assertIn("20 - 33", build_result_caption(details))
        main._apply_official_snapshot_result(details, dict(snapshot, radiant_score=0, dire_score=12, radiant_win=True))
        self.assertIn("0 - 12", build_result_caption(details))
        self.assertIs(details["radiant_win"], True)

    def test_conflicting_pair_rejected(self):
        with self.assertRaises(ValueError):
            main._apply_official_snapshot_result({"radiant_team_id": 4, "dire_team_id": 5},
                                                 {"radiant_team_id": 1, "dire_team_id": 2})

    def test_bo1_and_invalid_scores_hidden(self):
        for fmt, game, wins in [(1, 1, (1, 0)), (3, 3, (3, 0)), (5, 6, (3, 3)), (3, 2, (1, None))]:
            data = dict(best_of=fmt, game_number=game, series_label=f"BO{fmt}",
                        series_score=dict(zip(("radiant", "dire"), wins)), score_includes_current=True)
            self.assertIsNone(display_game_number(data))

    @patch.object(main, "get_league_matches")
    def test_same_teams_separate_series_and_swapped_sides(self, get_rows):
        def row(mid, sid, r, d, win):
            return dict(match_id=mid, start_time=mid*100, series_id=sid, series_type=1,
                        radiant_team_id=r, dire_team_id=d, radiant_win=win)
        rows = [row(1, 33, 1, 2, True), row(2, 33, 1, 2, True),
                row(3, 44, 2, 1, False), row(4, 44, 1, 2, False)]
        get_rows.return_value = rows[::-1]
        snapshot = dict(radiant_team_id=1, dire_team_id=2)
        for current, expected in [(True, 1), (False, 0)]:
            ctx = main._build_series_context(4, 8, snapshot, include_series_score=True,
                                              include_current_match_in_score=current)
            self.assertEqual(ctx["series_id"], 44)
            self.assertEqual(ctx["series_score"], {"radiant": 1, "dire": expected})
            self.assertEqual(display_game_number(ctx), 2)
        rows[2]["dire_team_id"] = None
        self.assertIsNone(display_game_number(main._build_series_context(4, 8, snapshot, include_series_score=True)))

    def test_steam_cannot_confirm_itself(self):
        steam = main._build_steam_series_context(dict(series_type=1, radiant_series_wins=0, dire_series_wins=0))
        self.assertFalse(main._steam_preview_series_context({}, steam))
        self.assertFalse(main._steam_preview_series_context({"game_number": 2}, steam))

    @patch.object(main, "get_league_matches", return_value=[])
    def test_unknown_format_and_bo5_stage_not_guessed(self, _rows):
        for fmt, expected in [(2, 5), (None, None)]:
            ctx = main._build_series_context(1, 2, {"series_id": 3, "series_type": fmt})
            self.assertEqual(ctx.get("best_of"), expected)
            self.assertFalse(ctx.get("is_grand_final"))

    def test_optional_neutral_items_wait_two_cycles_then_allow_result(self):
        # A confirmed match with complete player data remains publishable even
        # when the optional Neutral Item feed stays absent.
        details = {"radiant_win": False, "duration": 2400,
                   "radiant_score": 0, "dire_score": 0,
                   "players": [{"isRadiant": i < 5, "hero_id": i + 1}
                               for i in range(10)]}
        self.assertTrue(main.result_ready(details))
        missing_neutral, missing_neutral_icons, missing_buff_icons = result_asset_gaps(details)
        self.assertEqual(len(missing_neutral), 10)
        self.assertEqual(missing_neutral_icons, [])
        self.assertEqual(missing_buff_icons, [])
        entry = {}
        self.assertTrue(main._wait_for_optional_assets(entry, False))
        self.assertEqual(entry["asset_wait_cycles"], 1)
        self.assertTrue(main._wait_for_optional_assets(entry, False))
        self.assertEqual(entry["asset_wait_cycles"], 2)
        self.assertFalse(main._wait_for_optional_assets(entry, False))
        self.assertNotIn("asset_wait_cycles", entry)
        self.assertTrue(main.result_ready(details))

    @patch("src.bot.readiness._item_image", return_value=None)
    def test_missing_neutral_icon_waits_two_cycles_without_blocking_result(self, _item_image):
        details = {"radiant_win": True, "duration": 2400, "radiant_score": 0, "dire_score": 0,
                   "players": [{"isRadiant": i < 5, "hero_id": i + 1,
                                "neutral_item": {"short_name": "missing_icon"}}
                               for i in range(10)]}
        self.assertTrue(main.result_ready(details))
        self.assertEqual(result_asset_gaps(details)[1], [f"Player/:{'missing_icon'}"] * 10)
        entry = {}
        self.assertTrue(main._wait_for_optional_assets(entry, False))
        self.assertTrue(main._wait_for_optional_assets(entry, False))
        self.assertFalse(main._wait_for_optional_assets(entry, False))
        self.assertTrue(main.result_ready(details))

    def test_prepare_result_releases_optional_asset_wait_after_two_cycles(self):
        details = {"match_id": 42, "radiant_win": False, "duration": 2400,
                   "radiant_score": 0, "dire_score": 0,
                   "players": [{"isRadiant": i < 5, "hero_id": i + 1,
                                "neutral_item": None}
                               for i in range(10)]}
        snapshot = {"match_id": 42, "radiant_win": False, "duration": 2400,
                    "radiant_score": 0, "dire_score": 0,
                    "players": details["players"]}
        summary = {"match_id": 42, "radiant_name": "Radiant", "dire_name": "Dire"}
        runtime_state = {"tracked_live_matches": {}}

        def track_match(state, match):
            state["tracked_live_matches"].setdefault(str(match["match_id"]), {}).update(match)

        with (patch.object(main, "state", runtime_state),
              patch.object(main, "_build_result_details_from_snapshot", return_value=details),
              patch.object(main, "_resolved_match_league_name", return_value="League"),
              patch.object(main, "_build_series_context", return_value={}),
              patch.object(main, "_merge_recorded_preview_context"),
              patch.object(main, "_merge_snapshot_player_loadouts"),
              patch.object(main, "_merge_live_neutral_items"),
              patch.object(main, "_apply_logo_fallback"),
              patch.object(main, "log_result_asset_quality", return_value=False),
              patch.object(main, "_wait_for_series_result", return_value=False),
              patch.object(main, "upsert_tracked_live_match", side_effect=track_match),
              patch.object(main, "save_state")):
            self.assertTrue(main.result_ready(details))
            self.assertIsNone(main._prepare_result(summary, snapshot, scheduled=True))
            self.assertEqual(runtime_state["tracked_live_matches"]["42"]["asset_wait_cycles"], 1)
            self.assertIsNone(main._prepare_result(summary, snapshot, scheduled=True))
            self.assertEqual(runtime_state["tracked_live_matches"]["42"]["asset_wait_cycles"], 2)
            published = main._prepare_result(summary, snapshot, scheduled=True)
            self.assertIs(published, details)
            self.assertNotIn("asset_wait_cycles", runtime_state["tracked_live_matches"]["42"])
            self.assertTrue(main.result_ready(published))

    def test_check_cycle_runs_discovery_io_off_event_loop_and_propagates_failures(self):
        import asyncio
        import time

        def slow_empty(*_args):
            time.sleep(0.035)
            return []

        async def exercise_cycle():
            done = False
            ticks = 0

            async def heartbeat():
                nonlocal ticks
                while not done:
                    ticks += 1
                    await asyncio.sleep(0.001)

            with (patch.object(main, "LIVE_CHECK_ENABLED", True),
                  patch.object(main, "get_raw_configured_live_rows", side_effect=slow_empty),
                  patch.object(main, "get_finished_tracked_matches", side_effect=slow_empty),
                  patch.object(main, "get_recently_deactivated_matches", side_effect=slow_empty),
                  patch.object(main, "get_recent_finished_safety_matches", side_effect=slow_empty),
                  patch.object(main, "save_state", side_effect=slow_empty),
                  patch.object(main, "get_opendota_health", return_value={"blocked": False}),
                  patch.object(main, "_log_queue_summary")):
                pulse = asyncio.create_task(heartbeat())
                await main.check_and_post()
                done = True
                await pulse
            self.assertGreaterEqual(ticks, 20)

        asyncio.run(exercise_cycle())

        async def failure():
            with (patch.object(main, "LIVE_CHECK_ENABLED", True),
                  patch.object(main, "get_raw_configured_live_rows", side_effect=ValueError("fixture failure"))):
                with self.assertRaisesRegex(ValueError, "fixture failure"):
                    await main.check_and_post()

        asyncio.run(failure())

    def test_cancelled_discovery_does_not_block_event_loop(self):
        import asyncio
        import time

        async def exercise_cancel():
            with (patch.object(main, "LIVE_CHECK_ENABLED", True),
                  patch.object(main, "get_raw_configured_live_rows", side_effect=lambda: time.sleep(0.12))):
                task = asyncio.create_task(main.check_and_post())
                await asyncio.sleep(0.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                started = asyncio.get_running_loop().time()
                await asyncio.sleep(0.01)
                self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.009)

        asyncio.run(exercise_cancel())

    def test_optional_icon_arrival_clears_wait_counter(self):
        entry = {"asset_wait_cycles": 1}
        self.assertFalse(main._wait_for_optional_assets(entry, True))
        self.assertNotIn("asset_wait_cycles", entry)
