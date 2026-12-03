"""Reusable evaluation measurement core.

Production ``agent`` / ``retrieve`` / ``ingest`` must not import this package; it must not
import ``scripts.*`` or do I/O at import time (product APIs are imported lazily, live runs only).
"""

from __future__ import annotations
