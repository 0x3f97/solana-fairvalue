"""Snapshot file helpers shared by the writer and the server.

COPIED LOGIC (pre-hackathon `btc_edge` writer/reader, see README): atomic_write, file_age and the stale rule are carried
over; the env-var path rule, payment handling and Polymarket size tiers were removed. Everything else is new.
"""
from __future__ import annotations

import json
import os
import time

STALE_AFTER_S = 1200  # a snapshot (or a source inside it) older than 20 minutes is stale


def atomic_write(path: str, payload: dict) -> None:
    """Temp file in the same directory, fsync, rename: readers see the old file or the new one, never half of one."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        json.dump(payload, f, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def load(path: str) -> dict | None:
    try:
        with open(path) as f:
            d = json.load(f)
        float(d["generated_at"]); d["rows"]  # noqa: B018  shape check
        return d
    except (OSError, ValueError, KeyError, TypeError):
        return None


def file_age(path: str, now: float | None = None) -> float | None:
    d = load(path)
    return None if d is None else (now or time.time()) - float(d["generated_at"])
