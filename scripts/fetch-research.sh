#!/usr/bin/env bash
# (Re)clone protocol ground-truth repos into .research/ (git-ignored).
# These are the authoritative references while building the plugin; see AGENT.md.
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p .research

clone() { # url dir
  if [ -d ".research/$2/.git" ]; then
    echo "== updating .research/$2"; git -C ".research/$2" pull --ff-only || true
  else
    echo "== cloning $1"; git clone --depth 1 "$1" ".research/$2"
  fi
}

clone https://github.com/meshcore-dev/MeshCore.git MeshCore
clone https://github.com/openhop-dev/openhop_repeater.git openhop_repeater
clone https://github.com/openhop-dev/openhop-nomad-plugin.git openhop-nomad-plugin

# openhop_core is a pip library (not a repo). Unpack the Repeater's pinned
# version for reference so AGENT.md citations resolve.
OHC_VER="${OHC_VER:-1.1.3}"
if command -v pip3 >/dev/null 2>&1; then
  tmp="$(mktemp -d)"
  if pip3 download "openhop-core==${OHC_VER}" --no-deps -d "$tmp" >/dev/null 2>&1; then
    whl="$(ls "$tmp"/*.whl 2>/dev/null | head -1)"
    if [ -n "$whl" ]; then
      rm -rf ".research/ohc${OHC_VER%%.*}${OHC_VER#*.}" .research/ohc113
      unzip -o -q "$whl" -d .research/ohc113
      echo "== unpacked openhop_core ${OHC_VER} into .research/ohc113"
    fi
  fi
  rm -rf "$tmp"
else
  echo "pip3 not found; skip openhop_core unpack (needed for openhop_core citations)"
fi
