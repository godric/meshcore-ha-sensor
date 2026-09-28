"""SensorNode: ties config + sensor items + telemetry codec to a transport.

Transport-neutral: the node answers decrypted telemetry requests and samples its
items. How requests arrive and responses leave the process is the transport's
job (see AGENT.md §4).
"""

from __future__ import annotations

import logging

from . import sensors, telemetry
from .config import Settings
from .sensors import SensorItem
from .transport import MeshTransport

logger = logging.getLogger(__name__)


class SensorNode:
    def __init__(self, settings: Settings, transport: MeshTransport) -> None:
        self.settings = settings
        self.transport = transport
        self.items: list[SensorItem] = sensors.build_items(settings.items)

    def sample(self) -> list[tuple[int, str, float]]:
        """Sample every configured item now."""
        return sensors.read_all(self.items)

    def telemetry_lpp(self, perm_mask: int) -> bytes:
        """CayenneLPP telemetry body for a requester's permission mask.

        Intersects the requester mask with this node's configured ceiling. Used
        by the raw mesh transport (openhop_core prepends the reflected tag).
        """
        allowed = perm_mask & self.settings.telemetry_permissions
        body = telemetry.build_telemetry_lpp(self.settings.battery_voltage, self.sample(), allowed)
        logger.info(
            "GET_TELEMETRY_DATA perm=0x%02X -> %d LPP bytes (%d items)",
            allowed,
            len(body),
            len(self.items) if allowed & telemetry.TELEM_PERM_ENVIRONMENT else 0,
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
            battery_voltage=self.settings.battery_voltage,
            item_readings=readings,
            perm_mask=perm_mask,
        )
        logger.info(
            "GET_TELEMETRY_DATA tag=0x%08X perm=0x%02X -> %d LPP bytes (%d items)",
            req.tag,
            perm_mask,
            len(response) - 4,
            len(readings) if perm_mask & telemetry.TELEM_PERM_ENVIRONMENT else 0,
        )
        return response

    async def start(self) -> None:
        await self.transport.start(self)

    async def stop(self) -> None:
        await self.transport.stop()
