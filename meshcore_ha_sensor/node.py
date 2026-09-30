"""SensorNode: ties config + sensor items + telemetry codec together.

The node samples its items and builds the telemetry body for a requester; the
mesh transport (``mesh_transport.py``) receives requests and sends the replies.
When any item is sourced from Home Assistant, the node also runs the background
:class:`HomeAssistantSource` that feeds those items.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from . import cayenne_lpp, sensors, telemetry
from .config import Settings
from .home_assistant import HomeAssistantSource
from .sensors import SensorItem

logger = logging.getLogger(__name__)


class SensorNode:
    def __init__(self, settings: Settings, ha_source: HomeAssistantSource | None = None) -> None:
        self.settings = settings
        uses_ha = any(
            item.get("source") == sensors.SOURCE_HOME_ASSISTANT for item in settings.items
        )
        if uses_ha and ha_source is None:
            ha_source = HomeAssistantSource(settings.home_assistant)
        self.ha_source = ha_source if uses_ha else None
        self_bytes = cayenne_lpp.GPS_ENTRY_SIZE if settings.location else 0
        self.items: list[SensorItem] = sensors.build_items(
            settings.items, self.ha_source, reserved_bytes=self_bytes
        )
        self._ha_stop = asyncio.Event()
        self._ha_task: asyncio.Task[None] | None = None

    def sample(self) -> list[tuple[int, str, float]]:
        """Sample every configured item now."""
        return sensors.read_all(self.items)

    def telemetry_lpp(self, perm_mask: int) -> bytes:
        """CayenneLPP telemetry body for a requester's permission mask.

        Intersects the requester mask with this node's configured ceiling. The
        mesh transport's request handler prepends the reflected tag.
        """
        allowed = perm_mask & self.settings.telemetry_permissions
        readings = self.sample()
        body = telemetry.build_telemetry_lpp(self.settings.location, readings, allowed)
        logger.info(
            "GET_TELEMETRY_DATA perm=0x%02X -> %d LPP bytes (%d/%d items)",
            allowed,
            len(body),
            len(readings) if allowed & telemetry.TELEM_PERM_ENVIRONMENT else 0,
            len(self.items),
        )
        return body

    async def start(self) -> None:
        """Start following Home Assistant, if any item uses it."""
        if self.ha_source is not None:
            logger.info(
                "following Home Assistant %s for %s",
                self.settings.home_assistant.url,
                ", ".join(self.ha_source.entity_ids),
            )
            self._ha_stop.clear()
            self._ha_task = asyncio.create_task(self.ha_source.run(self._ha_stop))
            self._ha_task.add_done_callback(self._on_ha_done)

    def _on_ha_done(self, task: asyncio.Task[None]) -> None:
        """``run`` retries every failure itself; ending on its own is a bug to surface."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Home Assistant feed crashed, its items will drop out: %r", exc)
        elif not self._ha_stop.is_set():
            logger.error("Home Assistant feed stopped unexpectedly, its items will drop out")

    async def stop(self) -> None:
        if self._ha_task is not None:
            self._ha_stop.set()
            self._ha_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._ha_task  # a crash was already logged by _on_ha_done
            self._ha_task = None
