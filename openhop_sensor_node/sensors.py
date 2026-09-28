"""Sensor item model and value providers.

Each item has a ``source``: ``random`` (phase 1; uniform in ``[min, max]``) or
``home_assistant`` (phase 2; the cached state of ``entity_id``, see
``home_assistant.py``). A provider returns ``None`` when it has no servable
value; that item is then omitted from the telemetry response.

MeshCore telemetry convention: channel 1 (``TELEM_CHANNEL_SELF``) is the node's
own battery voltage; sensor items occupy channels 2.. in declared order
(EnvironmentSensorManager.cpp:246-670).
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .cayenne_lpp import (
    LPP_TYPES,
    MAX_TELEMETRY_LPP_BYTES,
    CayenneLPPError,
    encode_item,
    entry_size,
)

if TYPE_CHECKING:
    from .home_assistant import HomeAssistantPoller

SOURCE_RANDOM = "random"
SOURCE_HOME_ASSISTANT = "home_assistant"
SOURCES = (SOURCE_RANDOM, SOURCE_HOME_ASSISTANT)

# First channel available to configured items (channel 1 is reserved for the
# node's own battery voltage / self-telemetry).
FIRST_ITEM_CHANNEL = 2


@dataclass
class SensorItem:
    """A single telemetry item exposed by the sensor node."""

    name: str
    lpp_type: str
    channel: int
    provider: Callable[[], float | None]

    def read(self) -> float | None:
        return self.provider()


def _random_provider(low: float, high: float) -> Callable[[], float]:
    if high < low:
        low, high = high, low
    return lambda: random.uniform(low, high)


def build_items(
    item_configs: list[dict], ha: HomeAssistantPoller | None = None
) -> list[SensorItem]:
    """Build ``SensorItem``s from config dicts, assigning channels 2.. in order.

    Each config dict: ``{"name", "lpp_type", "source"}`` plus ``"min"``/``"max"``
    (random) or ``"entity_id"`` and optional ``"attribute"``/``"unit"``
    (home_assistant, bound to ``ha``). Raises ``CayenneLPPError`` for an unknown
    ``lpp_type`` so misconfiguration fails loudly at startup rather than
    silently dropping an item at query time.
    """
    items: list[SensorItem] = []
    channel = FIRST_ITEM_CHANNEL
    for cfg in item_configs:
        name = cfg.get("name", cfg.get("lpp_type"))
        lpp_type = cfg["lpp_type"]
        if lpp_type not in LPP_TYPES:
            raise CayenneLPPError(
                f"item {name!r}: unknown lpp_type {lpp_type!r}; "
                f"valid types: {sorted(LPP_TYPES)}"
            )
        source = cfg.get("source", SOURCE_RANDOM)
        if source == SOURCE_HOME_ASSISTANT:
            if ha is None:
                raise ValueError(f"item {name!r}: source home_assistant needs a poller")
            provider = ha.bind(
                name=name,
                lpp_type=lpp_type,
                channel=channel,
                entity_id=cfg["entity_id"],
                attribute=cfg.get("attribute") or None,
                unit=cfg.get("unit") or None,
            )
        elif source == SOURCE_RANDOM:
            low, high = float(cfg.get("min", 0.0)), float(cfg.get("max", 1.0))
            # Fail fast if the configured range can't be encoded for this type
            # (encode_item rejects out-of-range values).
            encode_item(channel, lpp_type, low)
            encode_item(channel, lpp_type, high)
            provider = _random_provider(low, high)
        else:
            raise ValueError(f"item {name!r}: unknown source {source!r}; valid: {SOURCES}")
        items.append(SensorItem(name=name, lpp_type=lpp_type, channel=channel, provider=provider))
        channel += 1

    # A telemetry response is the self battery-voltage entry (4 bytes) plus one
    # entry per item; it must fit MeshCore's per-packet payload budget.
    total = entry_size("voltage") + sum(entry_size(i.lpp_type) for i in items)
    if total > MAX_TELEMETRY_LPP_BYTES:
        raise CayenneLPPError(
            f"configured items encode to {total} LPP bytes, exceeding the "
            f"{MAX_TELEMETRY_LPP_BYTES}-byte telemetry budget; reduce items"
        )
    return items


def read_all(items: list[SensorItem]) -> list[tuple[int, str, float]]:
    """Sample every item; return (channel, lpp_type, value) triples for encoding.

    Items without a servable value are skipped; the rest keep their channels.
    """
    readings = []
    for item in items:
        value = item.read()
        if value is not None:
            readings.append((item.channel, item.lpp_type, value))
    return readings
