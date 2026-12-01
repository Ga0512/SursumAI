"""Limits shared by the web proxy and the central.

One number, read in one place. The web proxy had a body ceiling and the
central had none, so the same oversized request was refused on port 3000 and
read straight into memory on port 8001 -- and since SURSUMAI_BIND exposes
both, the ceiling only protected the door nobody had to use.
"""

from __future__ import annotations

import os

# 32 MB is the same per-request ceiling Anthropic uses on its standard
# endpoints. OpenAI allows far more, on infrastructure built for it; this runs
# on the machine that also holds the model.
MAX_BODY = max(int(os.environ.get("SURSUMAI_MAX_BODY_MB", "32")), 1) * 1024 * 1024
