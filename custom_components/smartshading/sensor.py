"""Platform entry point required by Home Assistant's loader. Implementation
lives in entities/sensor.py.
"""
from __future__ import annotations

from .entities.sensor import async_setup_entry  # noqa: F401
