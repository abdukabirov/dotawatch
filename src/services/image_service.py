from __future__ import annotations

import asyncio
import io
from collections.abc import Callable
from threading import Lock

# A cancelled coroutine does not stop Pillow in its worker thread.
_render_lock = Lock()
Renderer = Callable[[dict], io.BytesIO]


def _render(renderer: Renderer, match: dict) -> io.BytesIO:
    with _render_lock:
        return renderer(match)


class ImageService:
    def __init__(self, preview_renderer: Renderer | None = None,
                 result_renderer: Renderer | None = None) -> None:
        self._preview_renderer = preview_renderer
        self._result_renderer = result_renderer

    async def generate_preview_image(self, match: dict) -> io.BytesIO:
        renderer = self._preview_renderer
        if renderer is None:
            from src.services.wide_cards import render_preview

            renderer = render_preview

        return await asyncio.to_thread(_render, renderer, match)

    async def generate_result_image(self, match: dict) -> io.BytesIO:
        renderer = self._result_renderer
        if renderer is None:
            from src.services.wide_cards import render_result

            renderer = render_result

        return await asyncio.to_thread(_render, renderer, match)
