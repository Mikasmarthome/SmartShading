"""Repairs issue for a zone whose awning wind protection has no wind measurement.

Visibility only: nothing here takes part in a shading decision, a safety hold or
a dispatch.  One issue per zone entry, raised once the loss has lasted
``WIND_LOSS_ISSUE_DELAY_S`` (so a restarting or briefly absent entity stays
quiet) and removed as soon as a usable measurement returns or the zone no longer
relies on one.

The issue is not persistent.  After a Home Assistant restart the registry holds
an INACTIVE stub of it (only identity, creation time and the user's dismissal);
that stub is not an open issue.  It is left alone while the loss is pending and
becomes active again only once the loss has lasted the full delay again.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from .const import DOMAIN

if TYPE_CHECKING:  # the Home Assistant helpers are imported lazily where needed
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

ISSUE_PREFIX_WIND_UNAVAILABLE = "wind_measurement_unavailable_"
KEY_WIND_UNAVAILABLE = "wind_measurement_unavailable"
WIND_LOSS_ISSUE_DELAY_S = 600.0


def wind_issue_id(entry_id: str) -> str:
    return ISSUE_PREFIX_WIND_UNAVAILABLE + entry_id


def async_sync_wind_availability_issue(
    hass: "HomeAssistant",
    entry_id: str,
    *,
    zone_name: str,
    entities: list[str],
    lost_since: datetime | None,
    now: datetime,
) -> None:
    """Bring the zone's issue in line with the present situation.

    ``lost_since`` is the moment the current complete loss began, None when there
    is no loss (or the zone does not rely on a measurement).  An ACTIVE issue of
    this Home Assistant run (an entry reload) is kept without a new delay; a
    restored inactive stub is not.  Errors propagate: the caller isolates the
    whole visibility step from the evaluation."""
    from homeassistant.helpers import issue_registry as ir

    issue_id = wind_issue_id(entry_id)
    existing = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if lost_since is None:
        if existing is not None:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    still_open = existing is not None and existing.active
    if still_open or (now - lost_since).total_seconds() >= WIND_LOSS_ISSUE_DELAY_S:
        ir.async_create_issue(
            hass, DOMAIN, issue_id,
            is_fixable=False, is_persistent=False, severity=ir.IssueSeverity.WARNING,
            translation_key=KEY_WIND_UNAVAILABLE,
            translation_placeholders={"zone": zone_name, "entities": ", ".join(entities)},
        )


def async_remove_wind_availability_issue(hass: "HomeAssistant", entry_id: str) -> None:
    """The zone entry is removed or disabled: its issue goes with it."""
    try:
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(hass, DOMAIN, wind_issue_id(entry_id))
    except Exception:
        _LOGGER.warning("SmartShading: could not remove the wind measurement repair", exc_info=True)
