"""Platform entry point required by Home Assistant's loader. Implementation
lives in entities/binary_sensor.py.
"""
from __future__ import annotations

from .entities.binary_sensor import async_setup_entry  # noqa: F401
