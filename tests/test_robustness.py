import asyncio
import contextlib
import io
import time
import unittest
from unittest.mock import AsyncMock, patch

from src.bot import discovery, main, readiness, teams


class TeamsRobustnessTests(unittest.TestCase):
    def test_align_sides_flips_only_strict_side_values(self):
        source = {
            "radiant_team_id": 2,
            "dire_team_id": 1,
            "players": [
                {"team": 0, "player_slot": 0, "isRadiant": True},
                {"team": False, "player_slot": "bad", "isRadiant": "true"},
                "junk",
            ],
        }
        reference = {"radiant_team_id": 1, "dire_team_id": 2}
        aligned = teams.align_sides(source, reference)
        first, second = aligned["players"]
        self.assertEqual(first["team"], 1)
        self.assertEqual(first["player_slot"], 128)
        self.assertIs(first["isRadiant"], False)
        self.assertIs(second["team"], False)
        self.assertEqual(second["isRadiant"], "true")
        self.assertEqual(second["player_slot"], "bad")
        self.assertEqual(len(aligned["players"]), 2)

    def test_apply_snapshot_tolerates_malformed_values(self):
        details = {
            "radiant_team_id": 2,
            "dire_team_id": 1,
            "radiant_score": 99,
            "dire_score": 88,
            "players": [],
        }
        snapshot = {
            "radiant_team_id": 1,
            "dire_team_id": 2,
            "radiant_score": "0",
            "dire_score": "bad",
            "duration": "2400",
            "leagueid": None,
            "radiant_win": "true",
            "players": "bad",
        }
        result = teams.apply_snapshot(details, snapshot, {"radiant_team_id": 2, "dire_team_id": 1})
        self.assertEqual(result["radiant_score"], 0)
        self.assertEqual(result["duration"], 2400)
        self.assertNotIn("leagueid", result)
        self.assertIsNone(result.get("radiant_win"))

        malformed = teams.apply_snapshot(None, None, None)
        self.assertIsInstance(malformed, dict)


class ReadinessRobustnessTests(unittest.TestCase):
    def test_malformed_drafts_fail_closed(self):
        good_players = [
            {"isRadiant": index < 5, "hero_id": index + 1} for index in range(10)
        ]
        self.assertTrue(readiness.has_complete_draft({"players": good_players}))
        for details in (
            None,
            {},
            "bad",
            {"players": "bad"},
            {"players": good_players[:9]},
            {"players": good_players[:9] + [None]},
            {"players": [dict(player, isRadiant="true") for player in good_players]},
            {"players": [dict(player, hero_id={}) for player in good_players]},
        ):
            with self.subTest(details=details):
                self.assertFalse(readiness.has_complete_draft(details))

        good_bans = [
            {"is_radiant": index % 2 == 0, "hero_id": 100 + index} for index in range(14)
        ]
        details = {"players": good_players, "bans": good_bans}
        self.assertTrue(readiness.has_enough_bans(details))
        for bad_bans in (
            "bad",
            good_bans[:13],
            good_bans[:13] + [None],
            [dict(ban, is_radiant="true") for ban in good_bans],
            [dict(ban, hero_id={}) for ban in good_bans],
            [dict(good_bans[0], hero_id=1)] + good_bans[1:],
            [dict(good_bans[0], hero_id=101)] + good_bans[1:],
        ):
            with self.subTest(bad_bans=bad_bans):
                self.assertFalse(readiness.has_enough_bans({"players": good_players, "bans": bad_bans}))

    def test_malformed_snapshot_and_asset_inputs_do_not_crash(self):
        players = [{"hero_id": 1}]
        self.assertFalse(readiness.snapshot_has_final_result(
            {"radiant_win": True, "duration": "bad", "players": players}
        ))
        self.assertFalse(readiness.snapshot_has_final_result(
            {"radiant_win": True, "duration": 3000.0, "players": players}
        ))
        self.assertFalse(readiness.result_ready(None))
        self.assertEqual(readiness.result_asset_gaps(None), ([], [], []))
        with patch("src.bot.readiness._item_image", return_value=None):
            gaps = readiness.result_asset_gaps({
                "duration": 600,
                "players": [
                    None,
                    {"neutral_item": {"short_name": {}}, "buffs": "bad"},
                ],
            })
        self.assertEqual(gaps[0], [])
        self.assertEqual(len(gaps[1]), 1)
        self.assertEqual(gaps[2], [])


class DiscoveryRobustnessTests(unittest.TestCase):
    def test_malformed_league_and_match_rows_are_skipped(self):
        now = int(time.time())
        with (patch.object(discovery, "get_leagues", return_value=[
                  None,
                  "bad",
                  {"leagueid": "bad", "tier": "professional"},
                  {"leagueid": True, "tier": "professional"},
                  {"leagueid": 19422, "tier": "professional", "name": "ESL One Birmingham 2026"},
              ]),
              patch.object(discovery, "get_recent_pro_matches", return_value=[
                  None,
                  {"leagueid": "bad"},
                  {"leagueid": "18324", "league_name": "The International 2025"},
              ])):
            league_ids = discovery.get_active_tier1_league_ids()
        self.assertIn(19422, league_ids)
        self.assertIn(18324, league_ids)
        self.assertNotIn(0, league_ids)

        valid = {
            "match_id": "9",
            "leagueid": "18324",
            "league_name": "The International 2025",
            "start_time": now,
        }
        with (patch.object(discovery, "get_live_configured_matches", return_value=[{"match_id": 999}]),
              patch.object(discovery, "get_active_tier1_league_ids", return_value={18324}),
              patch.object(discovery, "get_recent_pro_matches", return_value=[
                  None,
                  "bad",
                  {"match_id": "bad", "leagueid": 18324, "start_time": now},
                  {"match_id": True, "leagueid": 18324, "start_time": now},
                  {"match_id": 8, "leagueid": 18324, "start_time": "bad"},
                  dict(valid, start_time=now - 46 * 24 * 60 * 60),
                  valid,
              ])):
            matches = discovery.get_recent_configured_matches()
        self.assertEqual(len(matches), 1)
        self.assertEqual(discovery._as_int(matches[0]["match_id"]), 9)

    def test_malformed_live_and_safety_rows_are_skipped(self):
        now = int(time.time())
        live_rows = [
            None,
            {"match_id": "bad"},
            {"match_id": True},
            {"match_id": 5, "deactivate_time": 100},
            {"match_id": 6, "last_update_time": now - 1000},
            {"match_id": 7, "last_update_time": now, "radiant_name": "A", "dire_name": "B"},
        ]
        filtered = discovery.filter_current_live_matches(live_rows)
        self.assertEqual([match["match_id"] for match in filtered], [7])

        with patch.object(discovery, "state", {}):
            recovered = discovery.get_recently_deactivated_matches([
                None,
                {"match_id": "bad"},
                {"match_id": 8, "deactivate_time": "bad"},
                {"match_id": 9, "deactivate_time": now},
            ])
        self.assertEqual([match["match_id"] for match in recovered], [9])

        recent = [
            None,
            {"match_id": "bad", "leagueid": 18324, "start_time": now},
            {
                "match_id": 10,
                "leagueid": 18324,
                "league_name": "The International 2025",
                "start_time": now,
            },
        ]
        with (patch.object(discovery, "state", {}),
              patch.object(discovery, "get_active_tier1_league_ids", return_value={18324}),
              patch.object(discovery, "get_recent_pro_matches", return_value=recent)):
            safety = discovery.get_recent_finished_safety_matches({999})
        self.assertEqual([match["match_id"] for match in safety], [10])


class MainRobustnessTests(unittest.TestCase):
    def test_print_queue_status_skips_malformed_rows(self):
        row = {
            "match_id": "9",
            "radiant_name": "A",
            "dire_name": "B",
            "leagueid": "bad",
            "start_time": "bad",
            "league_name": "League",
        }
        output = io.StringIO()
        with (patch.object(main, "LIVE_CHECK_ENABLED", True),
              patch.object(main, "get_raw_configured_live_rows", return_value=[
                  None, {"match_id": "bad"}, {"match_id": True}, row
              ]),
              patch.object(main, "get_tracked_live_matches", return_value={
                  "bad": {"match_id": "bad"},
                  "10": "bad",
              }),
              patch.object(main, "state", {}),
              patch.object(main, "_log_queue_summary"),
              patch.object(main, "_format_opendota_block", return_value="0s"),
              patch.object(main, "_preview_status_line", return_value="ready"),
              patch.object(main, "_result_status_line", return_value="ready"),
              contextlib.redirect_stdout(output)):
            main.print_queue_status()
        text = output.getvalue()
        self.assertIn("9 A vs B", text)
        self.assertIn("league: League", text)
        self.assertNotIn("10", text)

    def test_backfills_and_story_sort_skip_malformed_rows(self):
        now = int(time.time())
        first = {
            "match_id": "10",
            "leagueid": "18324",
            "league_name": "The International 2025",
            "start_time": now,
        }
        second = dict(first, match_id="11", start_time=now + 1)
        rows = [
            None,
            "bad",
            {"match_id": "bad", "leagueid": "bad", "start_time": "bad"},
            {"match_id": True, "leagueid": "18324", "start_time": now},
            first,
            second,
        ]
        sorted_rows = main._sort_backfill_story_matches(rows)
        self.assertEqual([row["match_id"] for row in sorted_rows], ["10", "11"])

        async def exercise():
            with (patch.object(main, "state", {}),
                  patch.object(main, "get_recent_configured_matches", return_value=rows),
                  patch.object(main, "post_match", new=AsyncMock()) as post):
                await main.backfill_history(count=5)
                self.assertEqual(
                    [call.args[0]["match_id"] for call in post.await_args_list], [10, 11]
                )
                post.reset_mock()
                await main.backfill_tier1_history(count=5, per_league=5)
                self.assertEqual(
                    [call.args[0]["match_id"] for call in post.await_args_list], [11, 10]
                )
                post.reset_mock()
                await main.backfill_current_league("bad")
                post.assert_not_awaited()
                post.reset_mock()
                await main.backfill_current_league("18324", count=5)
                self.assertEqual(
                    [call.args[0]["match_id"] for call in post.await_args_list], [11, 10]
                )

        asyncio.run(exercise())

    def test_league_story_backfill_skips_malformed_rows(self):
        now = int(time.time())
        rows = [
            None,
            "bad",
            {"match_id": "bad"},
            {"match_id": 20, "radiant_win": None},
            {
                "match_id": "21",
                "leagueid": "bad",
                "start_time": "bad",
                "radiant_win": True,
                "radiant_score": "0",
                "dire_score": 5,
                "radiant_team_id": "bad",
                "series_id": "bad",
            },
        ]

        async def exercise():
            with (patch.object(main, "state", {}),
                  patch.object(main, "get_league_matches", return_value=rows),
                  patch.object(main, "get_recent_configured_matches", return_value=[]),
                  patch.object(main, "post_historical_preview_and_result", new=AsyncMock()) as post):
                await main.backfill_league_story("18324")
            self.assertEqual(post.await_count, 1)
            summary = post.await_args.args[0]
            self.assertEqual(summary["match_id"], 21)
            self.assertEqual(summary["leagueid"], 18324)
            self.assertEqual(summary["radiant_score"], 0)
            self.assertEqual(summary["radiant_team_id"], 0)

        asyncio.run(exercise())
