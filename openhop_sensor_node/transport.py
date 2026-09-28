"""Mesh transport abstraction.

A transport is responsible for everything below the telemetry application layer:
joining the mesh, emitting SENSOR self-adverts, receiving telemetry requests for
this node, and getting responses back on air.

Two transports ship:
- ``LoopbackTransport`` — in-process, no crypto/RF; feeds a decrypted request
  plaintext straight to ``node.handle_request`` (tests + demo mode).
- ``CompanionRawTransport`` (``mesh_transport.py``) — a real MeshCore SENSOR node
  riding the Repeater's raw Companion bridge (AGENT.md §4, "B-raw").
"""

from __future__ import annotations

import abc
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .node import SensorNode


class MeshTransport(abc.ABC):
    """Interface a concrete RF/loopback transport must implement."""

    @abc.abstractmethod
    async def start(self, node: SensorNode) -> None:
        """Begin serving telemetry for ``node`` (adverts + request handling)."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Stop serving and release resources."""


class LoopbackTransport(MeshTransport):
    """In-process transport for tests and demo mode.

    No mesh, no crypto: ``inject()`` feeds a decrypted request plaintext to the
    node and returns the decrypted response, exercising parse -> sample -> encode.
    """

    def __init__(self) -> None:
        self._node: SensorNode | None = None
        self.advert_count = 0

    async def start(self, node: SensorNode) -> None:
        self._node = node

    async def stop(self) -> None:
        self._node = None

    async def inject(self, request_plaintext: bytes) -> bytes | None:
        if self._node is None:
            raise RuntimeError("transport not started")
        return await self._node.handle_request(request_plaintext)
