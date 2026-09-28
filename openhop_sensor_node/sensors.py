"""Sensor item model and value providers.

Phase 1 uses random values within a configured range. The value-provider
abstraction lets phase 2 swap in real sources (e.g. Home Assistant entities)
without touching the telemetry/mesh layers.

MeshCore telemetry convention: channel 1 (``TELEM_CHANNEL_SELF``) is the node's
own battery voltage; sensor items occupy channels 2.. in declared order
(EnvironmentSensorManager.cpp:246-670).
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from .cayenne_lpp import (
    LPP_TYPES,
    MAX_TELEMETRY_LPP_BYTES,
    CayenneLPPError,
    encode_item,
    entry_size,
)

# First channel available to configured items (channel 1 is reserved for the
# node's own battery voltage / self-telemetry).
FIRST_ITEM_CHANNEL = 2


@dataclass
class SensorItem:
    """A single telemetry item exposed by the sensor node."""

    name: str
    lpp_type: str
    channel: int
    provider: Callable[[], float]

    def read(self) -> float:
        return self.provider()


def _random_provider(low: float, high: float) -> Callable[[], float]:
    if high < low:
        low, high = high, low
    return lambda: random.uniform(low, high)


def build_items(item_configs: list[dict]) -> list[SensorItem]:
    """Build ``SensorItem``s from config dicts, assigning channels 2.. in order.

    Each config dict: ``{"name", "lpp_type", "min", "max"}``. Raises
    ``CayenneLPPError`` for an unknown ``lpp_type`` so misconfiguration fails
    loudly at startup rather than silently dropping an item at query time.
    """
    items: list[SensorItem] = []
    channel = FIRST_ITEM_CHANNEL
    for cfg in item_configs:
        lpp_type = cfg["lpp_type"]
        if lpp_type not in LPP_TYPES:
            raise CayenneLPPError(
                f"item {cfg.get('name')!r}: unknown lpp_type {lpp_type!r}; "
                f"valid types: {sorted(LPP_TYPES)}"
            )
        low, high = float(cfg.get("min", 0.0)), float(cfg.get("max", 1.0))
        # Fail fast if the configured range can't be encoded for this type
        # (encode_item rejects out-of-range values).
        encode_item(channel, lpp_type, low)
        encode_item(channel, lpp_type, high)
        items.append(
            SensorItem(
                name=cfg.get("name", lpp_type),
                lpp_type=lpp_type,
                channel=channel,
                provider=_random_provider(low, high),
            )
        )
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
    """Sample every item; return (channel, lpp_type, value) triples for encoding."""
    return [(item.channel, item.lpp_type, item.read()) for item in items]
