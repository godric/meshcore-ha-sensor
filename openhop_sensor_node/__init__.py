"""openHop Virtual Sensor Node.

A standalone app that puts a dedicated MeshCore sensor node on the mesh, serving
CayenneLPP telemetry from configurable items (random ranges or Home Assistant
entities). ``transport.mode=companion_raw`` runs it as a distinct SENSOR node
through a MeshCore companion's TCP interface; ``transport.mode=none`` is a local
demo that samples and logs telemetry.
"""

__version__ = "0.5.0"
