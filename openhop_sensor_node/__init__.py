"""openHop Virtual Sensor Node plugin.

A dedicated MeshCore sensor node that serves CayenneLPP telemetry from
configurable items (random ranges or Home Assistant entities).
``transport.mode=companion_raw`` runs it as a distinct SENSOR node over the
Repeater's Companion bridge (verified on-air, see AGENT.md §7);
``transport.mode=none`` is a local demo that samples and logs telemetry.
"""

__version__ = "0.4.0"
