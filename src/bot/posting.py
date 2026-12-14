from __future__ import annotations

import asyncio
import logging
import time

from telegram.error import BadRequest, Forbidden, InvalidToken, RetryAfter

from formatter import build_preview_caption, build_result_caption
from src.bot.runtime_state import send_photo_with_retry, state as runtime_state
from src.services.image_service import ImageService
from storage import (
    delivery_status,
    forget_live_announcement,
    mark_tracked_live_preview_posted,
    remember_match_post,
    remember_live_announcement,
    remember_previewed_match,
    remember_sent_match,
    remove_tracked_live_match,
    save_state,
    set_delivery_status,
)

logger = logging.getLogger(__name__)
images = ImageService()
_delivery_lock = asyncio.Lock()


async def _persist(state: dict) -> None:
    # A cancelled to_thread() would otherwise continue writing after we release the lock.
    write = asyncio.create_task(asyncio.to_thread(save_state, state))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        await write
        raise


def _record_sent(state: dict, match_id: int, kind: str, live: bool) -> None:
    if kind == "result":
        remember_sent_match(state, match_id)
        remove_tracked_live_match(state, match_id)
        forget_live_announcement(state, match_id)
    else:
        remember_previewed_match(state, match_id)
        if live:
            remember_live_announcement(state, match_id)
            mark_tracked_live_preview_posted(state, match_id)


async def _deliver(details: dict, state: dict, match_id: int, kind: str, *,
                   live: bool = False, force: bool = False) -> bool:
    async with _delivery_lock:
        status = delivery_status(state, match_id, kind)
        if status in ("sending", "unknown"):
            logger.warning("Skipping %s %s: delivery requires review", kind, match_id)
            return False
        if status == "sent" and not force:
            _record_sent(state, match_id, kind, live)
            await _persist(state)
            return False
        previous = state.get("deliveries", {}).get(str(match_id), {}).get(kind, {})
        if previous.get("retry_at", 0) > time.time():
            return False

        if kind == "result":
            if type(details.get("radiant_win")) is not bool:
                logger.warning("Skipping result %s: winner unconfirmed", match_id)
                return False
            caption = build_result_caption(details)
            image = await images.generate_result_image(details)
        else:
            caption = build_preview_caption(details)
            image = await images.generate_preview_image(details)

        with image:
            # No network request can begin until the durable claim succeeds.
            set_delivery_status(state, match_id, kind, "sending")
            try:
                await _persist(state)
            except (Exception, asyncio.CancelledError):
                # We never called Telegram, so an in-process retry is safe.
                set_delivery_status(state, match_id, kind, status)
                raise
            try:
                async with asyncio.timeout(120):
                    message = await send_photo_with_retry(image, caption)
            except (RetryAfter, BadRequest, Forbidden, InvalidToken) as exc:
                # Telegram explicitly rejected this attempt. Preserve a prior successful replay.
                set_delivery_status(state, match_id, kind, status)
                if isinstance(exc, RetryAfter):
                    wait = exc.retry_after
                    seconds = wait.total_seconds() if hasattr(wait, "total_seconds") else wait
                    state["deliveries"][str(match_id)][kind]["retry_at"] = time.time() + seconds + 1
                await _persist(state)
                raise
            except (Exception, asyncio.CancelledError):
                set_delivery_status(state, match_id, kind, "unknown")
                await _persist(state)
                logger.warning("Ambiguous delivery of %s %s; automatic retries suspended", kind, match_id)
                raise

        remember_match_post(state, match_id, kind, details, message_id=message.message_id)
        _record_sent(state, match_id, kind, live)
        set_delivery_status(state, match_id, kind, "sent")
        await _persist(state)
        logger.info("Posted %s %s", kind, match_id)
        return True


async def send_result_post(details: dict, state: dict, *, match_id: int,
                           post_delay_seconds: int, force: bool = False) -> bool:
    sent = await _deliver(details, state, match_id, "result", force=force)
    if sent and post_delay_seconds:
        await asyncio.sleep(post_delay_seconds)
    return sent


async def send_live_preview_post(details: dict, state: dict, *, match_id: int) -> bool:
    return await _deliver(details, state, match_id, "preview", live=True)


async def send_historical_preview_post(details: dict, state: dict | None = None, *, match_id: int,
                                       post_delay_seconds: int, force: bool = False) -> bool:
    sent = await _deliver(details, runtime_state if state is None else state, match_id, "preview", force=force)
    if sent and post_delay_seconds:
        await asyncio.sleep(post_delay_seconds)
    return sent


async def send_recovery_preview_post(details: dict, state: dict, *, match_id: int, post_delay_seconds: int) -> bool:
    return await send_historical_preview_post(details, state, match_id=match_id, post_delay_seconds=post_delay_seconds)
