"""SensorNode: ties config + sensor items + telemetry codec to a transport.

Transport-neutral: the node answers decrypted telemetry requests and samples its
items. How requests arrive and responses leave the process is the transport's
job (see AGENT.md §4). When any item is sourced from Home Assistant, the node
also runs the background :class:`HomeAssistantPoller` that feeds those items.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from . import cayenne_lpp, sensors, telemetry
from .config import Settings
from .home_assistant import HomeAssistantPoller
from .sensors import SensorItem
from .transport import MeshTransport

logger = logging.getLogger(__name__)


class SensorNode:
    def __init__(
        self,
        settings: Settings,
        transport: MeshTransport,
        ha_poller: HomeAssistantPoller | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport
        uses_ha = any(
            item.get("source") == sensors.SOURCE_HOME_ASSISTANT for item in settings.items
        )
        if uses_ha and ha_poller is None:
            ha_poller = HomeAssistantPoller(settings.home_assistant)
        self.ha_poller = ha_poller if uses_ha else None
        self_bytes = cayenne_lpp.GPS_ENTRY_SIZE if settings.location else 0
        self.items: list[SensorItem] = sensors.build_items(
            settings.items, self.ha_poller, reserved_bytes=self_bytes
        )
        self._ha_stop = asyncio.Event()
        self._ha_task: asyncio.Task[None] | None = None

    def sample(self) -> list[tuple[int, str, float]]:
        """Sample every configured item now."""
        return sensors.read_all(self.items)

    def telemetry_lpp(self, perm_mask: int) -> bytes:
        """CayenneLPP telemetry body for a requester's permission mask.

        Intersects the requester mask with this node's configured ceiling. Used
        by the raw mesh transport (openhop_core prepends the reflected tag).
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

    async def handle_request(self, plaintext: bytes) -> bytes | None:
        """Answer one decrypted REQ plaintext; return decrypted RESPONSE or None."""
        try:
            req = telemetry.parse_request(plaintext)
        except telemetry.TelemetryError as exc:
            logger.warning("dropping malformed request: %s", exc)
            return None

        if req.req_type != telemetry.REQ_TYPE_GET_TELEMETRY_DATA:
            logger.debug("ignoring unsupported req_type 0x%02X", req.req_type)
            return None

        # Intersect the requester's mask with what this node is willing to expose.
        perm_mask = req.perm_mask & self.settings.telemetry_permissions
        readings = self.sample()
        response = telemetry.build_telemetry_response(
            tag=req.tag,
            location=self.settings.location,
            item_readings=readings,
            perm_mask=perm_mask,
        )
        logger.info(
            "GET_TELEMETRY_DATA tag=0x%08X perm=0x%02X -> %d LPP bytes (%d/%d items)",
            req.tag,
            perm_mask,
            len(response) - 4,
            len(readings) if perm_mask & telemetry.TELEM_PERM_ENVIRONMENT else 0,
            len(self.items),
        )
        return response

    async def start(self) -> None:
        if self.ha_poller is not None:
            logger.info(
                "polling Home Assistant %s every %.0fs for %s",
                self.settings.home_assistant.url,
                self.settings.home_assistant.poll_interval_seconds,
                ", ".join(self.ha_poller.entity_ids),
            )
            self._ha_stop.clear()
            self._ha_task = asyncio.create_task(self.ha_poller.run(self._ha_stop))
        await self.transport.start(self)

    async def stop(self) -> None:
        try:
            await self.transport.stop()
        finally:
            if self._ha_task is not None:
                self._ha_stop.set()
                self._ha_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._ha_task
                self._ha_task = None
