import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import RetryAfter, TimedOut
from PIL import Image

import image_generator
import storage
from src.bot import main, posting
from src.bot.telegram_sender import TelegramSender


class TemporaryState(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.json"
        self.enterContext(patch.object(storage, "STATE_FILE", str(self.path)))
        self.state = {}


class StorageTests(TemporaryState):
    def test_cli_restores_history_and_holds_lock_during_run(self):
        storage.save_state({"sent_matches": [42]})
        with (patch.object(main, "state", {}), patch.object(main, "setup_logging"),
              patch.object(main, "validate_runtime_config", return_value=[]),
              patch.object(main, "bot", object()), patch("sys.argv", ["bot.py", "--once"])):
            async def cycle():
                self.assertEqual(storage.delivery_status(main.state, 42, "result"), "sent")
                with self.assertRaises(RuntimeError), storage.state_writer({}):
                    self.fail("Second writer acquired the lock")

            with patch.object(main, "check_and_post", side_effect=cycle) as run:
                main.cli_main()
                run.assert_awaited_once()

    def test_first_start_and_exclusive_writer(self):
        self.assertEqual(storage.load_state(), storage.DEFAULT_STATE)
        self.assertFalse(self.path.exists())
        with storage.state_writer(self.state):
            with self.assertRaises(RuntimeError), storage.state_writer({}):
                self.fail("Concurrent state owner")
        with storage.state_writer({}):
            pass

    def test_corrupt_state_fails_closed(self):
        for invalid in ("{", "[]", "{}", '{"sent_matches":[null]}',
                        '{"match_posts":{"1":{"preview":false}}}',
                        '{"deliveries":{"2":{"result":{"status":"typo"}}}}'):
            with self.subTest(invalid=invalid):
                self.path.write_text(invalid)
                with self.assertRaises(ValueError):
                    storage.load_state()
                with self.assertRaises(ValueError):
                    storage.save_state(storage.DEFAULT_STATE.copy())
                self.assertEqual(self.path.read_text(), invalid)

    def test_backup_keeps_previous_valid_history(self):
        self.path.write_text('{"sent_matches":["11"],"custom":true}')
        with storage.state_writer(self.state):
            self.assertEqual(storage.delivery_status(self.state, 11, "result"), "sent")
            storage.remember_sent_match(self.state, 12)
            storage.save_state(self.state)
        self.assertEqual(json.loads(self.path.with_suffix(".json.bak").read_text())["sent_matches"], ["11"])
        self.assertEqual(storage.load_state()["sent_matches"], [11, 12])
        self.assertTrue(storage.load_state()["custom"])
        self.path.unlink()
        with self.assertRaises(ValueError):
            storage.load_state()

    def test_restart_never_retries_an_inflight_send(self):
        with storage.state_writer(self.state):
            storage.set_delivery_status(self.state, 3, "preview", "sending")
            storage.save_state(self.state)
        with storage.state_writer(self.state):
            self.assertEqual(storage.delivery_status(storage.load_state(), 3, "preview"), "unknown")


class DeliveryTests(TemporaryState, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(storage.state_writer(self.state))
        self.details = dict(match_id=42, radiant_win=False, radiant_score=20, dire_score=33,
                            series_score={"radiant": 1, "dire": 0}, game_number=2,
                            score_includes_current=False, radiant_team={"id": 12}, dire_team={"id": 19})
        self.send = self.enterContext(patch.object(posting, "send_photo_with_retry", new_callable=AsyncMock))
        self.send.return_value = SimpleNamespace(message_id=84)
        for kind in ("result", "preview"):
            self.enterContext(patch.object(posting.images, f"generate_{kind}_image", side_effect=lambda _: io.BytesIO()))
            self.enterContext(patch.object(posting, f"build_{kind}_caption", return_value="caption"))

    async def result(self, **kwargs):
        return await posting.send_result_post(self.details, self.state, match_id=42, post_delay_seconds=0, **kwargs)

    async def test_durable_claim_then_sent_and_concurrent_duplicate(self):
        async def receive(*args):
            self.assertEqual(storage.delivery_status(storage.load_state(), 42, "result"), "sending")
            return SimpleNamespace(message_id=84)

        self.send.side_effect = receive
        self.assertEqual(await asyncio.gather(self.result(), self.result()), [True, False])
        self.send.assert_awaited_once()
        state = storage.load_state()
        self.assertEqual(storage.delivery_status(state, 42, "result"), "sent")
        self.assertEqual(storage.get_match_post_record(state, 42)["result"]["message_id"], 84)

    async def test_timeout_and_cancellation_never_retry_even_when_forced(self):
        for kind, error in (("result", TimedOut()), ("preview", asyncio.CancelledError())):
            self.send.side_effect = error
            send = posting.send_result_post if kind == "result" else posting.send_historical_preview_post
            with self.assertRaises(type(error)):
                await send(self.details, self.state, match_id=42, post_delay_seconds=0)
            self.assertEqual(storage.delivery_status(storage.load_state(), 42, kind), "unknown")
            self.assertFalse(await send(self.details, self.state, match_id=42, post_delay_seconds=0, force=True))
        self.assertEqual(self.send.await_count, 2)

    async def test_manual_recovery_and_live_share_one_preview_record(self):
        self.assertTrue(await posting.send_historical_preview_post(self.details, self.state, match_id=42, post_delay_seconds=0))
        self.assertFalse(await posting.send_recovery_preview_post(self.details, self.state, match_id=42, post_delay_seconds=0))
        self.assertFalse(await posting.send_live_preview_post(self.details, self.state, match_id=42))
        self.send.assert_awaited_once()
        record = storage.get_match_post_record(storage.load_state(), 42)["preview"]
        self.assertEqual(record["series_score"], self.details["series_score"])
        self.assertEqual((record["radiant_team_id"], record["dire_team_id"]), (12, 19))
        self.assertEqual(record["message_id"], 84)

    async def test_storage_failure_prevents_send(self):
        with patch.object(posting, "save_state", side_effect=OSError("disk full")), self.assertRaises(OSError):
            await self.result()
        self.send.assert_not_awaited()
        self.assertEqual(storage.delivery_status(self.state, 42, "result"), "pending")

    async def test_disk_failure_after_success_does_not_resend(self):
        def fail_completion(state):
            if storage.delivery_status(state, 42, "result") == "sent":
                raise OSError("disk full")
            storage.save_state(state)

        with patch.object(posting, "save_state", side_effect=fail_completion), self.assertRaises(OSError):
            await self.result()
        self.assertEqual(storage.delivery_status(storage.load_state(), 42, "result"), "sending")
        self.assertFalse(await self.result())
        self.send.assert_awaited_once()

    async def test_flood_control_can_defer_without_an_ambiguous_retry(self):
        self.send.side_effect = RetryAfter(300)
        with self.assertRaises(RetryAfter):
            await self.result()
        self.assertEqual(storage.delivery_status(storage.load_state(), 42, "result"), "pending")
        self.assertFalse(await self.result())
        self.send.assert_awaited_once()

    async def test_explicit_replay_keeps_message_history(self):
        self.assertTrue(await self.result())
        self.send.return_value = SimpleNamespace(message_id=100)
        self.assertTrue(await self.result(force=True))
        record = storage.get_match_post_record(storage.load_state(), 42)["result"]
        self.assertEqual(record["message_id"], 100)
        self.assertEqual(record["history"][0]["message_id"], 84)
        self.assertEqual(storage.load_state()["sent_matches"], [42])

    async def test_unknown_winner_prevents_send(self):
        self.details["radiant_win"] = None
        self.assertFalse(await self.result())
        self.send.assert_not_awaited()

    async def test_sender_only_retries_explicit_refusal(self):
        with patch("src.bot.telegram_sender.Bot"), patch("src.bot.telegram_sender.asyncio.sleep", new_callable=AsyncMock):
            sender = TelegramSender(token="offline", channel_id="offline")
            sender.bot.send_photo = AsyncMock(side_effect=[RetryAfter(1), TimedOut()])
            with self.assertRaises(TimedOut):
                await sender.send_photo(io.BytesIO(), "caption")
            self.assertEqual(sender.bot.send_photo.await_count, 2)


class ProductionCardDeliveryTests(TemporaryState, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(storage.state_writer(self.state))
        self.details = {
            "match_id": 73, "league_name": "Offline Cup", "radiant_name": "Radiant",
            "dire_name": "Dire", "radiant_team": {"logo_url": ""},
            "dire_team": {"logo_url": ""}, "radiant_score": 20, "dire_score": 33,
            "radiant_win": False, "duration": 2338, "best_of": 3,
            "series_label": "BO3", "game_number": 2,
            "players": [
                {"name": f"Player {index}", "hero_id": index + 1,
                 "hero_short_name": "axe", "hero_name": "Axe",
                 "isRadiant": index < 5, "kills": index, "deaths": 1,
                 "assists": 2, "items": [], "backpack": [],
                 "neutral_item": None, "buffs": []}
                for index in range(10)
            ],
            "bans": [
                {"hero_id": index + 20, "hero_short_name": "axe", "hero_name": "Axe",
                 "is_radiant": index < 7, "order": index}
                for index in range(14)
            ],
        }
        self.sent_sizes = []
        self.send = self.enterContext(patch.object(posting, "send_photo_with_retry", new_callable=AsyncMock))

        async def inspect_image(image, _caption):
            with Image.open(image) as card:
                self.assertEqual(card.format, "PNG")
                self.sent_sizes.append(card.size)
            return SimpleNamespace(message_id=84)

        self.send.side_effect = inspect_image
        self.enterContext(patch.object(posting, "build_result_caption", return_value="result"))
        self.enterContext(patch.object(posting, "build_preview_caption", return_value="preview"))
        # Test the actual production renderer and delivery path without contacting CDNs.
        for name in ("_hero_image", "_spirit_bear_image", "_item_icon", "_team_logo"):
            self.enterContext(patch.object(image_generator, name, return_value=None))

    async def test_result_and_preview_delivery_use_1920x960_renderers(self):
        self.assertTrue(await posting.send_result_post(
            self.details, self.state, match_id=73, post_delay_seconds=0,
        ))
        preview_details = dict(self.details, match_id=74, radiant_win=None)
        self.assertTrue(await posting.send_historical_preview_post(
            preview_details, self.state, match_id=74, post_delay_seconds=0,
        ))
        self.assertEqual(self.sent_sizes, [(1920, 960), (1920, 960)])
        self.assertEqual(self.send.await_count, 2)

    async def test_preview_entry_points_record_the_series_after_delivery(self):
        self.enterContext(patch.object(main, "state", self.state))
        self.enterContext(patch.object(main, "POST_DELAY_SECONDS", 0))
        self.enterContext(patch.object(main, "get_match_snapshot", return_value={}))
        self.enterContext(patch.object(main, "post_match"))
        for mid, entry in enumerate(("exact", "history", "recovery"), 81):
            details = dict(self.details, match_id=mid, best_of=2, series_label="BO2",
                           game_number=1, series_score={"radiant": 0, "dire": 0},
                           score_includes_current=False)
            with (self.subTest(entry=entry),
                  patch.object(main, "_find_exact_match_summary", return_value=details),
                  patch.object(main, "_build_preview_details", return_value=details),
                  patch.object(main, "_build_historical_preview_details", return_value=details)):
                if entry == "exact":
                    await main.post_exact_preview(mid)
                elif entry == "history":
                    await main.post_historical_preview_and_result(details)
                else:
                    await main.maybe_post_recovery_preview(details)
                record = storage.get_match_post_record(self.state, mid)["preview"]
                self.assertEqual((record["best_of"], record["game_number"]), (2, 1))
        self.assertEqual(self.send.await_count, 3)
