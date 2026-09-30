"""Sensor item model and value providers.

Each item has a ``source``: ``random`` (phase 1; uniform in ``[min, max]``) or
``home_assistant`` (phase 2; the cached state of ``entity_id``, see
``home_assistant.py``). A provider returns ``None`` when it has no servable
value; that item is then omitted from the telemetry response.

MeshCore telemetry convention: channel 1 (``TELEM_CHANNEL_SELF``) is the node's
own entry (here its GPS location); sensor items go on channels 2..255 (item key ``channel``,
default 2). Like firmware, one channel bundles several readings (a BME280 puts
temperature, humidity, pressure and altitude on one channel,
EnvironmentSensorManager.cpp:283-288). Unlike firmware, readings of the same
type may share a channel; LPP carries no labels, so receivers see them only by
position within the channel.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .cayenne_lpp import (
    LPP_TYPES,
    MAX_ENTRY_SIZE,
    MAX_TELEMETRY_LPP_BYTES,
    CayenneLPPError,
    encode_item,
    entry_size,
)

if TYPE_CHECKING:
    from .home_assistant import HomeAssistantSource

SOURCE_RANDOM = "random"
SOURCE_HOME_ASSISTANT = "home_assistant"
SOURCES = (SOURCE_RANDOM, SOURCE_HOME_ASSISTANT)

# Channel range for configured items (channel 1 is reserved for the node's own
# self-telemetry, its GPS location; the LPP channel field is one byte).
FIRST_ITEM_CHANNEL = 2
MAX_ITEM_CHANNEL = 0xFF
DEFAULT_ITEM_CHANNEL = FIRST_ITEM_CHANNEL


@dataclass
class SensorItem:
    """A single telemetry item exposed by the sensor node.

    ``lpp_type`` is None for a Home Assistant item whose type is inferred from
    the entity's ``device_class``; its provider reports the resolved type.
    """

    name: str
    lpp_type: str | None
    channel: int
    provider: Callable[[], tuple[str, float] | None]

    def read(self) -> tuple[str, float] | None:
        return self.provider()


def item_name(cfg: dict) -> str | None:
    return cfg.get("name") or cfg.get("entity_id") or cfg.get("lpp_type")


def item_channel(cfg: dict) -> int:
    """The item's LPP channel (``channel`` key, default 2); ``ValueError`` if invalid."""
    channel = cfg.get("channel", DEFAULT_ITEM_CHANNEL)
    if (
        isinstance(channel, bool)
        or not isinstance(channel, int)
        or not FIRST_ITEM_CHANNEL <= channel <= MAX_ITEM_CHANNEL
    ):
        raise ValueError(
            f"item {item_name(cfg)!r}: channel must be an integer "
            f"{FIRST_ITEM_CHANNEL}..{MAX_ITEM_CHANNEL}, got {channel!r}"
        )
    return channel


def _random_provider(lpp_type: str, low: float, high: float) -> Callable[[], tuple[str, float]]:
    if high < low:
        low, high = high, low
    return lambda: (lpp_type, random.uniform(low, high))


def build_items(
    item_configs: list[dict],
    ha: HomeAssistantSource | None = None,
    reserved_bytes: int = 0,
) -> list[SensorItem]:
    """Build ``SensorItem``s from config dicts.

    Each config dict: ``{"name", "lpp_type", "source", "channel"}`` plus
    ``"min"``/``"max"`` (random) or ``"entity_id"`` and optional
    ``"attribute"``/``"unit"`` (home_assistant, bound to ``ha``; ``lpp_type``
    may be omitted to infer it from ``device_class``). ``reserved_bytes`` is the
    node's own channel-1 entry (GPS), counted against the payload budget. Raises
    ``ValueError`` (``CayenneLPPError`` for LPP type/range problems) so
    misconfiguration fails loudly at startup rather than silently dropping an
    item at query time.
    """
    items: list[SensorItem] = []
    for cfg in item_configs:
        name = item_name(cfg)
        channel = item_channel(cfg)
        lpp_type = cfg.get("lpp_type") or None
        source = cfg.get("source", SOURCE_RANDOM)
        if lpp_type is None and source != SOURCE_HOME_ASSISTANT:
            raise CayenneLPPError(f"item {name!r}: lpp_type is required for source {source!r}")
        if lpp_type is not None and lpp_type not in LPP_TYPES:
            raise CayenneLPPError(
                f"item {name!r}: unknown lpp_type {lpp_type!r}; "
                f"valid types: {sorted(LPP_TYPES)}"
            )
        if source == SOURCE_HOME_ASSISTANT:
            if ha is None:
                raise ValueError(f"item {name!r}: source home_assistant needs an HA source")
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
            provider = _random_provider(lpp_type, low, high)
        else:
            raise ValueError(f"item {name!r}: unknown source {source!r}; valid: {SOURCES}")
        items.append(SensorItem(name=name, lpp_type=lpp_type, channel=channel, provider=provider))

    # A telemetry response is the node's own entry (reserved_bytes) plus one
    # entry per item; it must fit MeshCore's per-packet payload budget. Items
    # with an inferred type count at the largest entry size.
    total = reserved_bytes + sum(
        entry_size(i.lpp_type) if i.lpp_type else MAX_ENTRY_SIZE for i in items
    )
    if total > MAX_TELEMETRY_LPP_BYTES:
        raise CayenneLPPError(
            f"configured items encode to up to {total} LPP bytes, exceeding the "
            f"{MAX_TELEMETRY_LPP_BYTES}-byte telemetry budget; reduce items"
        )
    return items


def read_all(items: list[SensorItem]) -> list[tuple[int, str, float]]:
    """Sample every item; return (channel, lpp_type, value) triples for encoding.

    Readings are grouped by channel (firmware order), items keeping their
    configured order within a channel. Items without a servable value are
    skipped.
    """
    readings = []
    for item in sorted(items, key=lambda i: i.channel):
        reading = item.read()
        if reading is not None:
            lpp_type, value = reading
            readings.append((item.channel, lpp_type, value))
    return readings
