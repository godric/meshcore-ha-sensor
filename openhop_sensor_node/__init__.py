"""openHop Virtual Sensor Node plugin.

A dedicated MeshCore sensor node that serves CayenneLPP telemetry with
configurable (random, in phase 1) values. ``transport.mode=companion_raw`` runs
it as a distinct SENSOR node over the Repeater's Companion bridge (locally
verified; on-air test pending, see AGENT.md §7); ``transport.mode=none`` is a
local demo that samples and logs telemetry.
"""

__version__ = "0.1.1"
