import asyncio
import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import opendota_discovery as od
import steam_fetcher as steam
import stratz_fetcher as stratz
from src.core.api_client import APIClient


def response(status, data=None, headers=None):
    result = Mock(status_code=status, headers=headers or {})
    result.json.return_value = data
    return result


class OpenDotaTests(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("_opendota_blocked_until", 0),
            ("_endpoint_cooldowns", {}),
            ("_opendota_last_status", {}),
            ("_persistent_lookup_cache_loaded", True),
            ("_persistent_lookup_cache", {}),
            ("_match_retry_after", {}),
            ("OPENDOTA_API_KEY", ""),
        ):
            self.enterContext(patch.object(od, name, value))
        self.enterContext(patch.object(od, "_save_persistent_lookup_cache"))
        self.http = self.enterContext(patch.object(od.shared_http, "get"))
        self.clock = self.enterContext(patch.object(od.time, "time", return_value=1000))

    def test_live_empty_invalid_or_available(self):
        row = {"match_id": 9, "league_id": 1, "radiant_score": 0}
        self.http.side_effect = [response(200, data) for data in ([], {}, [None], [row])]
        self.assertEqual(od.get_live_league_matches({1}), [])
        self.assertIsNone(od.get_live_league_matches({1}))
        self.assertIsNone(od.get_live_league_matches({1}))
        match, = od.get_live_league_matches({1})
        self.assertEqual(match["radiant_score"], 0)
        self.assertIsNone(match["dire_score"])

    def test_522_and_timeout_only_block_live(self):
        self.http.side_effect = [response(522), response(200, {"match_id": 9}), None]
        self.assertIsNone(od.get_live_league_matches({1}))
        self.assertIsNone(od.get_live_league_matches({1}))
        self.assertEqual(od.get_match_snapshot(9), {"match_id": 9})
        self.clock.return_value += 121
        self.assertIsNone(od.get_live_league_matches({1}))
        self.assertEqual(self.http.call_count, 3)
        self.assertIn("live", od.get_opendota_health()["endpoint_cooldowns"])

    def test_429_respects_global_retry_after(self):
        self.http.side_effect = [response(429, headers={"Retry-After": "960"}), response(200, [])]
        self.assertIsNone(od.get_live_league_matches({1}))
        self.clock.return_value += 959
        self.assertEqual(od.get_match_snapshot(1), {})
        self.http.assert_called_once()
        self.clock.return_value += 1
        self.assertEqual(od.get_live_league_matches({1}), [])

    def test_503_respects_endpoint_retry_after(self):
        self.http.side_effect = [response(503, headers={"Retry-After": "300"}), response(200, [])]
        self.assertIsNone(od.get_live_league_matches({1}))
        self.clock.return_value += 299
        self.assertIsNone(od.get_live_league_matches({1}))
        self.assertEqual(od.get_league_matches(1), [])
        self.assertEqual(self.http.call_count, 2)

    def test_league_refresh_bypasses_cache(self):
        self.http.side_effect = [response(200, [{"match_id": i}]) for i in (1, 2)]
        self.assertEqual(od.get_league_matches(1), [{"match_id": 1}])
        self.assertEqual(od.get_league_matches(1), [{"match_id": 1}])
        self.assertEqual(od.get_league_matches(1, refresh=True), [{"match_id": 2}])

    def test_pro_matches_preserve_series_ids_and_zero_score(self):
        row = {
            "match_id": 9, "leagueid": 1, "series_type": 0, "series_id": 7,
            "radiant_team_id": 30, "dire_team_id": 40,
            "radiant_score": 0, "dire_score": 5, "radiant_win": False,
        }
        self.http.return_value = response(200, [row])
        result, = od.get_recent_pro_matches({1})
        for key, value in row.items():
            self.assertEqual(result[key], value)

    def test_bad_row_does_not_hide_other_finished_matches(self):
        self.http.return_value = response(200, [{"leagueid": "invalid"}, {"match_id": 9, "leagueid": 1}])
        result, = od.get_recent_pro_matches({1})
        self.assertEqual(result["match_id"], 9)

    def test_lookup_ttl_survives_transient_failure(self):
        self.http.side_effect = [
            response(200, {"name": "old"}), response(200, {"profile": {"name": "old"}}),
            response(404), response(404),
            response(200, {"name": "new"}), response(200, {"profile": {"name": "new"}}),
        ]
        for expected in ("old", "old", "new"):
            self.assertEqual(od.get_team_info(123)["name"], expected)
            self.assertEqual(od.get_player_info(123)["name"], expected)
            self.clock.return_value += max(od.OPENDOTA_PLAYER_TTL_SECONDS, od.OPENDOTA_TEAM_TTL_SECONDS) + 1

    def test_health_and_cache_payloads_are_isolated_copies(self):
        od._opendota_last_status["live"] = {"status": 200}
        od._endpoint_cooldowns["live"] = 1120
        health = od.get_opendota_health()
        health["last_status"]["live"]["status"] = "mutated"
        health["endpoint_cooldowns"]["live"] = 1
        fresh = od.get_opendota_health()
        self.assertEqual(fresh["last_status"]["live"]["status"], 200)
        self.assertEqual(fresh["endpoint_cooldowns"]["live"], 1120)

        od._persistent_lookup_cache["teams"] = {
            "123": {"updated_at": 1000, "data": {"name": "cached"}}
        }
        cached = od._cached_payload("teams", 123, 100)
        cached["name"] = "changed"
        self.assertEqual(od._cached_payload("teams", 123, 100)["name"], "cached")

    def test_safe_ids_and_malformed_provider_rows(self):
        self.assertEqual(od.get_team_info(True), {})
        self.assertEqual(od.get_match_snapshot("bad"), {})
        self.assertEqual(od.get_league_matches(False), [])
        self.http.side_effect = [
            response(200, [
                {"match_id": 9, "leagueid": 1, "start_time": "bad"},
                {"match_id": 10, "leagueid": 1},
            ]),
            response(200, [
                {"match_id": "11", "league_id": "1", "radiant_score": "0", "game_time": 0}
            ]),
            response(200, [
                {"match_id": 12, "league_id": 1, "radiant_score": "bad"}
            ]),
        ]
        result, = od.get_recent_pro_matches({1})
        self.assertEqual(result["match_id"], 10)
        live, = od.get_live_league_matches({1})
        self.assertEqual(live["match_id"], 11)
        self.assertEqual(live["radiant_score"], 0)
        self.assertEqual(live["game_time"], 0)
        self.assertIsNone(od.get_live_league_matches({1}))


class OpenDotaCacheFileTests(unittest.TestCase):
    def test_persistent_cache_writes_are_serialized_and_leave_no_temp_files(self):
        with TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "data" / "state.json"
            cache_path = state_path.parent / "opendota_lookup_cache.json"
            with (patch.object(od, "STATE_FILE", str(state_path)),
                  patch.object(od, "_persistent_lookup_cache_loaded", False),
                  patch.object(od, "_persistent_lookup_cache", {"teams": {}}),
                  patch.object(od.time, "time", return_value=1000)):
                errors = []
                barrier = threading.Barrier(6)

                def worker(index):
                    barrier.wait()
                    try:
                        od._remember_payload("teams", index, {"name": f"team{index}"}, max_items=100)
                    except Exception as exc:  # pragma: no cover - asserted below
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

                self.assertEqual(errors, [])
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(set(data["teams"]), {str(index) for index in range(6)})
                self.assertEqual(list(cache_path.parent.glob("opendota_lookup_cache.json.*")), [])

    def test_persistent_cache_failure_cleans_up_temp_file(self):
        with TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "data" / "state.json"
            cache_path = state_path.parent / "opendota_lookup_cache.json"
            with (patch.object(od, "STATE_FILE", str(state_path)),
                  patch.object(od, "_persistent_lookup_cache", {"teams": {}}),
                  patch.object(od.json, "dump", side_effect=OSError("disk full"))):
                od._save_persistent_lookup_cache()
            self.assertFalse(cache_path.exists())
            self.assertEqual(list(cache_path.parent.glob("opendota_lookup_cache.json.*")), [])


class StratzTests(unittest.TestCase):
    def setUp(self):
        self.graphql = self.enterContext(patch.object(stratz, "stratz_graphql"))
        self.enterContext(patch.object(stratz, "get_item_map", return_value={}))
        self.enterContext(patch.object(stratz, "get_hero_map", return_value={}))
        self.enterContext(patch.object(stratz, "_match_cache", {}))
        self.players = [{"isRadiant": i < 5, "kills": 0} for i in range(10)]
        self.match = {"id": 123, "players": self.players}

    def test_winner_is_independent_from_kills(self):
        for raw, expected in ((None, None), (False, False), (True, True), ("false", None)):
            result = stratz.normalize_match(dict(self.match, didRadiantWin=raw))
            self.assertIs(result["radiant_win"], expected)
            self.assertEqual(result["radiant_score"], 0)

    def test_missing_or_invalid_scores_not_guessed(self):
        self.players[0]["kills"] = None
        result = stratz.normalize_match(self.match)
        self.assertIsNone(result["radiant_score"])
        self.assertIsNone(result["players"][0]["kills"])
        self.players[0].pop("isRadiant")
        result = stratz.normalize_match(self.match)
        self.assertIsNone(result["players"][0]["isRadiant"])
        self.assertIsNone(result["dire_score"])

    def test_draft_honours_index_zero_and_preserves_order(self):
        self.players[0]["steamAccount"] = {"name": "first"}
        self.match["pickBans"] = [
            {"isPick": True, "isRadiant": True, "playerIndex": 1, "order": 3, "heroId": 2},
            {"isPick": True, "isRadiant": True, "playerIndex": 0, "order": 0, "heroId": 1},
        ]
        picks = stratz.normalize_match(self.match)["picks"]
        self.assertEqual([pick["hero_id"] for pick in picks], [1, 2])
        self.assertEqual(picks[0]["player_name"], "first")

    @patch.object(stratz.time, "monotonic", return_value=1)
    def test_cache_refresh_expiry_and_mutation(self, clock):
        final = dict(self.match, didRadiantWin=False)
        self.graphql.side_effect = [None, {"match": self.match}, {"match": final}, None, {"match": final}]
        self.assertIsNone(stratz.get_match_details(123))
        result = stratz.get_match_details(123)
        result["players"][0]["name"] = "changed"
        self.assertNotEqual(stratz.get_match_details(123)["players"][0]["name"], "changed")
        self.assertIs(stratz.get_match_details(123, refresh=True)["radiant_win"], False)
        clock.return_value += 3600
        self.assertIsNone(stratz.get_match_details(123))
        self.assertIs(stratz.get_match_details(123)["radiant_win"], False)
        self.assertEqual(self.graphql.call_count, 5)

    def test_refresh_failure_discards_live_snapshot(self):
        self.graphql.side_effect = [{"match": self.match}, None, {"match": dict(self.match, didRadiantWin=True)}]
        self.assertIsNone(stratz.get_match_details(123)["radiant_win"])
        self.assertIsNone(stratz.get_match_details(123, refresh=True))
        self.assertIs(stratz.get_match_details(123)["radiant_win"], True)

    def test_live_matches_distinguish_error_empty_and_preserve_zero_time(self):
        for payload in (None, {}, {"live": None}, {"live": {"matches": None}}, []):
            with self.subTest(payload=payload):
                self.graphql.return_value = payload
                self.assertIsNone(stratz.get_live_matches())
        self.graphql.return_value = {"live": {"matches": []}}
        self.assertEqual(stratz.get_live_matches(), [])
        self.graphql.return_value = {"live": {"matches": [
            None,
            {"matchId": "bad", "league": {"id": 18324, "displayName": "The International 2025"}},
            {"matchId": 55, "league": {"id": 18324, "displayName": "The International 2025"},
             "gameTime": 0, "gameMinute": 7, "radiantScore": 0, "radiantTeam": {"id": 1},
             "direTeam": "bad"},
        ]}}
        result, = stratz.get_live_matches()
        self.assertEqual(result["match_id"], 55)
        self.assertEqual(result["game_time"], 0)
        self.assertEqual(result["radiant_score"], 0)

    def test_malformed_match_payloads_are_ignored_safely(self):
        self.assertIsNone(stratz.get_match_details("bad"))
        self.assertIsNone(stratz.get_match_details(True))
        self.graphql.return_value = {"match": "bad"}
        self.assertIsNone(stratz.get_match_details(123))

        details = stratz.normalize_match({
            "id": "123",
            "players": "bad",
            "pickBans": "bad",
            "radiantTeam": "bad",
            "direTeam": None,
            "league": "bad",
            "didRadiantWin": "true",
            "durationSeconds": "bad",
        })
        self.assertEqual(details["match_id"], 123)
        self.assertEqual(details["players"], [])
        self.assertEqual(details["picks"], [])
        self.assertEqual(details["bans"], [])
        self.assertIsNone(details["radiant_win"])
        self.assertIsNone(details["duration"])

        self.graphql.return_value = {"leagues": [
            None,
            {"id": "bad"},
            {"id": 18324, "displayName": "The International 2025",
             "lastMatchDate": "bad", "hasLiveMatches": "true"},
        ]}
        result, = stratz.get_recent_tier1_leagues()
        self.assertEqual(result["leagueid"], 18324)
        self.assertEqual(result["last_match_date"], 0)
        self.assertIs(result["has_live_matches"], False)

        self.graphql.return_value = {"leagues": [None, {"matches": [None, {"id": "bad"}]}]}
        self.assertEqual(stratz.get_league_recent_matches(18324), [])
        self.assertEqual(stratz.get_league_recent_matches("bad"), [])


class SteamTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(steam, "STEAM_API_KEY", "dummy"))
        self.enterContext(patch.object(steam, "_live_cache", {"expires_at": 0.0, "games": []}))
        self.enterContext(patch.object(steam, "_steam_blocked_until", 0.0))
        self.enterContext(patch.object(steam, "_steam_last_status", {}))
        self.http = self.enterContext(patch.object(steam.shared_http, "get"))

    def test_transport_and_http_errors_enter_cooldown_without_raising(self):
        self.http.side_effect = [None, response(500)]
        self.assertEqual(steam.get_live_league_games(), [])
        self.assertTrue(steam.get_steam_health()["blocked"])
        steam._steam_blocked_until = 0.0
        self.assertEqual(steam.get_live_league_games(), [])
        self.assertTrue(steam.get_steam_health()["blocked"])

    def test_malformed_json_and_payloads_are_reported(self):
        for payload, expected in (
            (ValueError("bad json"), "invalid_json"),
            ([], "invalid_payload"),
            ({"result": []}, "invalid_payload"),
            ({"result": {"games": "bad"}}, "invalid_payload"),
            ({"result": None}, "invalid_payload"),
        ):
            with self.subTest(payload=payload):
                steam._steam_blocked_until = 0.0
                steam._live_cache = {"expires_at": 0.0, "games": []}
                http_response = Mock(status_code=200, headers={})
                if isinstance(payload, Exception):
                    http_response.json.side_effect = payload
                else:
                    http_response.json.return_value = payload
                self.http.return_value = http_response
                self.assertEqual(steam.get_live_league_games(), [])
                self.assertEqual(
                    steam.get_steam_health()["last_status"]["live"]["status"], expected
                )

    def test_valid_empty_response_is_cached_and_malformed_rows_are_skipped(self):
        self.http.return_value = response(200, {"result": {"games": []}})
        self.assertEqual(steam.get_live_league_games(), [])
        self.assertEqual(steam.get_live_league_games(), [])
        self.http.assert_called_once()

        steam._live_cache = {"expires_at": 0.0, "games": []}
        self.http.side_effect = [response(200, {"result": {"games": [
            None,
            {"match_id": "123"},
            {"match_id": True},
        ]}})]
        games = steam.get_live_league_games()
        self.assertEqual(len(games), 2)
        self.assertEqual(steam.get_live_league_game("123"), {"match_id": "123"})
        self.assertEqual(steam.get_live_league_game(True), {})
        self.assertEqual(steam.get_live_league_game("bad"), {})

    def test_retry_after_parsing_and_malformed_retry_after(self):
        self.http.side_effect = [
            response(429, headers={"Retry-After": "not-a-number"}),
            response(429, headers={"Retry-After": "120"}),
        ]
        self.assertEqual(steam.get_live_league_games(), [])
        self.assertTrue(steam.get_steam_health()["blocked"])
        self.assertEqual(steam.get_steam_health()["last_status"]["live"]["status"], 429)
        steam._steam_blocked_until = 0.0
        self.assertEqual(steam.get_live_league_games(), [])
        self.assertGreaterEqual(steam.get_steam_health()["blocked_remaining_seconds"], 100)


class TransportTests(unittest.TestCase):
    @patch.object(stratz, "_constants_cache", {})
    @patch.object(stratz, "_load_hero_map", side_effect=[{}, {1: {"id": 1}}])
    def test_empty_constants_are_not_cached(self, load):
        self.assertEqual(stratz.get_hero_map(), {})
        self.assertIn(1, stratz.get_hero_map())
        self.assertIn(1, stratz.get_hero_map())
        self.assertEqual(load.call_count, 2)

    def test_http_client_does_not_retry_cooldown_providers_or_create_directory(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "unused"
            client = APIClient(cache_dir=path)
            self.addCleanup(client.close)
            for host in ("api.steampowered.com", "api.opendota.com", "api.stratz.com"):
                adapter = client._ensure_session().get_adapter(f"https://{host}/")
                self.assertEqual(adapter.max_retries.total, 0)
            self.assertFalse(path.exists())

    def test_api_cache_disk_io_does_not_block_event_loop(self):
        with TemporaryDirectory() as tmp:
            client = APIClient(cache_dir=tmp)
            self.addCleanup(client.close)
            def slow_get(_key):
                time.sleep(0.04)
                return None
            def slow_set(_key, _data):
                time.sleep(0.04)
            client.cache.get = slow_get
            client.cache.set = slow_set
            client._request_json_sync = lambda *_args, **_kwargs: {"ok": True}

            async def exercise():
                done = False
                ticks = 0
                async def heartbeat():
                    nonlocal ticks
                    while not done:
                        ticks += 1
                        await asyncio.sleep(0.001)
                pulse = asyncio.create_task(heartbeat())
                self.assertEqual(await client.get("https://example.invalid/data"), {"ok": True})
                done = True
                await pulse
                # Windows' asyncio clock can coalesce millisecond sleeps to
                # ~15 ms; several heartbeats still prove the loop stayed live.
                self.assertGreaterEqual(ticks, 3)

            asyncio.run(exercise())

    def test_api_logs_omit_response_and_url(self):
        with TemporaryDirectory() as tmp:
            client = APIClient(cache_dir=tmp)
        result = response(400)
        result.raise_for_status.side_effect = ValueError("private-query")
        with patch.object(client, "request_sync", return_value=result), self.assertLogs("src.core.api_client") as logs:
            self.assertIsNone(client._request_json_sync("GET", "https://example.invalid/?key=private-query"))
        self.assertNotIn("private-query", str(logs.output))

    @patch.object(stratz, "STRATZ_TOKEN", "dummy")
    @patch.object(stratz, "_wait_for_stratz_slot", return_value=True)
    @patch.object(stratz.shared_http, "post_json", return_value=response(200, {"errors": ["private-query"]}))
    def test_graphql_errors_are_not_logged_verbatim(self, post, wait):
        with self.assertLogs("stratz_fetcher") as logs:
            self.assertIsNone(stratz.stratz_graphql("query"))
        self.assertNotIn("private-query", str(logs.output))
