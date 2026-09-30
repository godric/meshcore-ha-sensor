#!/usr/bin/env python3
"""Prove our CayenneLPP encoder is byte-identical to the openhop_core library's
encoder (openhop_core/protocol/cayenne_lpp.py).

Requires the unpacked reference at .research/ohc113 (run scripts/fetch-research.sh).
Exits non-zero on any mismatch so it can gate CI.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from meshcore_ha_sensor import cayenne_lpp as mine

CORE_PATH = (
    Path(__file__).resolve().parents[1] / ".research/ohc113/openhop_core/protocol/cayenne_lpp.py"
)


def _load_core():
    if not CORE_PATH.is_file():
        print(f"reference not found: {CORE_PATH}\nrun scripts/fetch-research.sh", file=sys.stderr)
        raise SystemExit(2)
    spec = importlib.util.spec_from_file_location("core_lpp", CORE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    core = _load_core()
    # (our type name, core encoder, value sweep)
    cases = [
        ("temperature", core.encode_temperature, [round(-40 + i * 0.13, 2) for i in range(900)]),
        ("relative_humidity", core.encode_relative_humidity, [i * 0.5 for i in range(200)]),
        ("barometric_pressure", core.encode_barometric_pressure, [850 + i * 0.1 for i in range(3000)]),
        ("voltage", core.encode_voltage, [i * 0.01 for i in range(6000)]),
        ("current", core.encode_current, [round(-30 + i * 0.001, 3) for i in range(60000)]),
        ("power", core.encode_power, list(range(65535))),
    ]
    mismatches = 0
    total = 0
    for name, cfn, values in cases:
        for v in values:
            total += 1
            if cfn(1, v) != mine.encode_item(1, name, v):
                mismatches += 1
                print(f"MISMATCH {name} {v}: core={cfn(1, v).hex()} mine={mine.encode_item(1, name, v).hex()}")
    print(f"checked {total} values across {len(cases)} types: {mismatches} mismatch(es)")
    return 1 if mismatches else 0


if __name__ == "__main__":
    raise SystemExit(main())
