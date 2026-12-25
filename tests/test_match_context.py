import unittest
from unittest.mock import patch

from formatter import build_result_caption, display_game_number
from src.bot import main
from src.bot.readiness import result_asset_gaps


class MatchContextTests(unittest.TestCase):
    @patch.object(main, "state", {})
    @patch("opendota_discovery._cached_payload")
    @patch.object(main, "get_league_matches")
    def test_incomplete_league_history_uses_same_series_only(self, league, cache):
        from storage import remember_match_post

        games = [
            dict(match_id=mid, leagueid=20635, series_id=1178771, series_type=1,
                 start_time=start, radiant_team_id=r, dire_team_id=d, radiant_win=True)
            for mid, start, r, d in [
                (9140260774, 1797159300, 10182357, 2163),
                (9140471389, 1797164341, 2163, 10182357),
                (9140745348, 1797170222, 2163, 10182357),
            ]
        ]

        def context(game, after):
            return main._build_series_context(game["match_id"], 20635, game,
                                              include_series_score=True,
                                              include_current_match_in_score=after)

        cache.return_value = games[::-1] + [dict(games[0], series_id=99, match_id=1)]
        for n, before, after in [(1, (0, 0), (1, 0)), (2, (0, 1), (1, 1)), (3, (1, 1), (2, 1))]:
            game = games[n - 1]
            league.return_value = [game]
            for finished, expected in [(False, before), (True, after)]:
                ctx = context(game, finished)
                self.assertEqual(display_game_number(ctx), n)
                self.assertEqual(ctx["series_score"], dict(zip(("radiant", "dire"), expected)))

        cache.return_value = None
        for game in games[:2]:
            remember_match_post(main.state, game["match_id"], "result", game)
        league.return_value = [games[2]]
        self.assertEqual(display_game_number(context(games[2], True)), 3)
        league.return_value = []
        self.assertEqual(display_game_number(context(games[2], False)), 3)
        self.assertIsNone(display_game_number(context(dict(games[2], series_id=55), False)))

    def test_series_metadata_in_both_wide_cards(self):
        from formatter import display_series_label
        from src.services import wide_cards

        row = dict(match_id=9, series_id=7, start_time=123, radiant_team_id=1,
                   dire_team_id=2, radiant_win=True)
        for code, label in [(0, "BO1"), (3, "BO2"), (1, "BO3"), (2, "BO5"),
                            (99, ""), ("unknown", ""), (True, ""), (None, "")]:
            with self.subTest(code=code), patch.object(main, "get_league_matches", return_value=[]):
                ctx = main._build_series_context(9, 8, dict(row, series_type=code))
                self.assertEqual(display_series_label(ctx), label)
                self.assertIsNone(display_game_number(ctx))
        self.assertFalse(main._build_steam_series_context({"series_type": 3}))
        for code, label in [(3, "BO2"), (1, "BO3"), (2, "BO5")]:
            game = dict(row, series_type=code)
            for after in (False, True):
                with (self.subTest(code=code, result=after),
                      patch.object(main, "get_league_matches", return_value=[game]),
                      patch.object(wide_cards, "_text", wraps=wide_cards._text) as draw):
                    ctx = main._build_series_context(9, 8, game, include_series_score=True,
                                                     include_current_match_in_score=after)
                    details = dict(game, duration=3026, radiant_score=33, dire_score=27)
                    main._merge_series_context(details, ctx, include_current_map=after)
                    render = wide_cards.render_result if after else wide_cards.render_preview
                    with render(details):
                        labels = [c.args[2] for c in draw.call_args_list]
                    self.assertIn(label, " ".join(map(str, labels)))
                    self.assertIn("GAME 1", " ".join(map(str, labels)))

    def test_scheduled_bo2_wait_and_recovery(self):
        import asyncio
        match = {"match_id": 9}
        runtime = {"tracked_live_matches": {"9": dict(match)}}
        with (patch.object(main, "state", runtime), patch.object(main, "LIVE_CHECK_ENABLED", False),
              patch.object(main, "_result_attempted_at", {}),
              patch.object(main, "get_finished_tracked_matches", return_value=[match]),
              patch.object(main, "get_recently_deactivated_matches", return_value=[]),
              patch.object(main, "get_recent_finished_safety_matches", return_value=[]),
              patch.object(main, "get_match_snapshot", return_value=match) as fetch,
              patch.object(main, "_build_historical_preview_details", return_value=None),
              patch.object(main, "_prepare_result", return_value=match) as prepare,
              patch.object(main, "save_state"), patch.object(main, "send_result_post") as send):
            self.assertEqual([main._wait_for_series_result(9, {"best_of": 2}) for _ in range(3)],
                             [True, True, False])
            asyncio.run(main.check_and_post())
            prepare.assert_called_once_with(match, match, scheduled=True)
            send.assert_awaited_once()
            fetch.assert_called_once_with(9)

    def test_result_diagnostic_with_missing_assets(self):
        snapshot = dict(duration=3000, radiant_win=False, players=[{}])
        with (patch.object(main, "get_opendota_health", return_value={}),
              patch.object(main, "get_match_snapshot", return_value=snapshot),
              patch.object(main, "_build_result_details_from_snapshot", return_value=snapshot)):
            self.assertIn("neutral_missing=1", main._result_status_line(9))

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

    def test_live_preview_uses_series_history_and_rejects_stale_steam(self):
        first = dict(match_id=1, start_time=100, series_id=4, series_type=1,
                     radiant_team_id=11, dire_team_id=22, radiant_win=True)
        live = dict(match_id=2, start_time=300, leagueid=8, series_id=4, series_type=1,
                    radiant_team_id=22, dire_team_id=11)
        steam = dict(series_type=1, radiant_series_wins=0, dire_series_wins=0,
                     radiant_team={"team_id": 22}, dire_team={"team_id": 11})
        with (patch.object(main, "get_match_snapshot", return_value={"picks_bans": []}),
              patch.object(main, "get_match_details", return_value={}),
              patch.object(main, "get_hero_map", return_value={}),
              patch.object(main, "_apply_logo_fallback", side_effect=lambda d, _: d),
              patch.object(main, "get_live_league_game", return_value=steam),
              patch.object(main, "get_league_matches", return_value=[first]) as history):
            def preview():
                return main._build_preview_details(live, cache_draft=False)

            self.assertEqual(display_game_number(preview()), 2)
            self.assertEqual(preview()["series_score"], {"radiant": 0, "dire": 1})
            history.return_value = []
            self.assertIsNone(display_game_number(preview()))
            history.return_value = [dict(first, radiant_win=None), live]
            self.assertIsNone(display_game_number(preview()))
            steam["dire_series_wins"] = 1
            self.assertEqual(display_game_number(preview()), 2)
            steam.update(radiant_team={"team_id": 11}, dire_team={"team_id": 22},
                         radiant_series_wins=1, dire_series_wins=0)
            self.assertEqual(preview()["series_score"], {"radiant": 0, "dire": 1})
            steam["dire_team"] = {"team_id": 33}
            self.assertIsNone(display_game_number(preview()))
            history.return_value = [dict(first, start_time=400)]
            self.assertIsNone(display_game_number(preview()))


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
            # Windows' asyncio clock can coalesce millisecond sleeps to ~15 ms;
            # several heartbeats still prove discovery did not block the loop.
            self.assertGreaterEqual(ticks, 3)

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

    def test_float_best_of_is_not_reliable(self):
        from formatter import series_context_is_reliable

        context = {
            "best_of": 3.0,
            "game_number": 2,
            "series_score": {"radiant": 1, "dire": 0},
            "score_includes_current": True,
        }
        self.assertFalse(series_context_is_reliable(context))
        self.assertIsNone(display_game_number(context))

    def test_preview_preserves_explicit_zero_values_over_snapshot(self):
        live = {
            "match_id": 2,
            "leagueid": 8,
            "radiant_name": "Radiant",
            "dire_name": "Dire",
            "radiant_score": 0,
            "dire_score": 0,
            "game_time": 0,
            "players": [
                {"account_id": 1, "hero_id": 1, "team_slot": 0, "isRadiant": True, "name": "A"},
                {"account_id": 2, "hero_id": 2, "team_slot": 0, "isRadiant": False, "name": "B"},
                {"account_id": 3, "hero_id": 3, "team_slot": 0, "team": "Dire", "name": "Bad side"},
            ],
        }
        snapshot = {"radiant_score": 45, "dire_score": 12, "duration": 2400, "players": []}
        with (patch.object(main, "get_hero_map", return_value={}),
              patch.object(main, "get_player_info", return_value={}),
              patch.object(main, "get_match_snapshot", return_value=snapshot),
              patch.object(main, "get_live_league_game", return_value={}),
              patch.object(main, "get_match_details", return_value={}),
              patch.object(main, "_build_series_context", return_value={}),
              patch.object(main, "_apply_logo_fallback", side_effect=lambda details, _: details)):
            details = main._build_preview_details(live, cache_draft=False)

        self.assertEqual(details["radiant_score"], 0)
        self.assertEqual(details["dire_score"], 0)
        self.assertEqual(details["duration"], 0)
        self.assertEqual(details["game_time"], 0)
        self.assertEqual(len(details["players"]), 2)
        self.assertTrue(all(type(player["isRadiant"]) is bool for player in details["players"]))

    def test_malformed_player_sides_do_not_cross_merge_loadouts(self):
        self.assertIsNone(main._summary_player_is_radiant(
            {"isRadiant": "true", "team": False, "player_slot": "bad"}
        ))
        self.assertIsNone(main._summary_player_is_radiant({"player_slot": 300}))
        item_map = {123: {"id": 123, "short_name": "blink", "display_name": "Blink"}}

        details = {"players": [{"hero_id": 1, "isRadiant": "true", "name": "Player"}]}
        snapshot = {"players": [{"hero_id": 1, "isRadiant": True, "item_0": 123}]}
        with patch.object(main, "get_item_map", return_value=item_map):
            main._merge_snapshot_player_loadouts(details, snapshot)
        self.assertFalse(details["players"][0].get("items"))

        live = {"players": [{"hero_id": 1, "isRadiant": "true",
                             "neutral_item": {"short_name": "orbs"}}]}
        details = {"players": [{"hero_id": 1, "account_id": 7, "isRadiant": True}]}
        with patch.object(main, "get_item_map", return_value=item_map):
            main._merge_live_neutral_items(details, live)
        self.assertNotIn("neutral_item", details["players"][0])

        snapshot = {"players": [
            {"hero_id": 1, "isRadiant": "true"},
            {"hero_id": 2, "isRadiant": True},
            {"hero_id": 3, "is_radiant": False},
        ]}
        with (patch.object(main, "get_hero_map", return_value={}),
              patch.object(main, "get_player_info", return_value={}),
              patch.object(main, "_build_series_context", return_value={}),
              patch.object(main, "_apply_logo_fallback", side_effect=lambda value, _: value)):
            historical = main._build_historical_preview_details({"match_id": 9}, snapshot)
        self.assertEqual([player["isRadiant"] for player in historical["players"]], [True, False])
