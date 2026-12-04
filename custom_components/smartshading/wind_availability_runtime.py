"""Repairs issues for a zone whose awning wind protection lacks wind data.

Visibility only: nothing here takes part in a shading decision, a safety hold or
a dispatch.  At most one of these describes a zone at a time:

* no wind source configured at all -- raised at once, there is nothing to wait for;
* every configured source without a usable value -- raised once the loss has
  lasted ``WIND_LOSS_ISSUE_DELAY_S`` (so a restarting or briefly absent entity
  stays quiet).

Each is removed as soon as its reason is gone or the zone no longer relies on a
wind measurement.

The issues are not persistent.  After a Home Assistant restart the registry holds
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
ISSUE_PREFIX_WIND_SOURCE_MISSING = "wind_source_missing_"
KEY_WIND_SOURCE_MISSING = "wind_source_missing"
_ALL_PREFIXES = (ISSUE_PREFIX_WIND_UNAVAILABLE, ISSUE_PREFIX_WIND_SOURCE_MISSING)
WIND_LOSS_ISSUE_DELAY_S = 600.0


def wind_issue_id(entry_id: str) -> str:
    return ISSUE_PREFIX_WIND_UNAVAILABLE + entry_id


def async_sync_wind_source_missing_issue(
    hass: "HomeAssistant", entry_id: str, *, zone_name: str, missing: bool,
) -> None:
    """The zone relies on wind protection but has no source configured.

    A configuration fault, so there is no delay; a restored stub becomes active
    again with its dismissal.  Errors propagate (see below)."""
    from homeassistant.helpers import issue_registry as ir

    issue_id = ISSUE_PREFIX_WIND_SOURCE_MISSING + entry_id
    if missing:
        ir.async_create_issue(
            hass, DOMAIN, issue_id,
            is_fixable=False, is_persistent=False, severity=ir.IssueSeverity.WARNING,
            translation_key=KEY_WIND_SOURCE_MISSING,
            translation_placeholders={"zone": zone_name},
        )
    elif ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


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
    """The zone entry is removed or disabled: its wind issues go with it."""
    for prefix in _ALL_PREFIXES:
        try:
            from homeassistant.helpers import issue_registry as ir

            ir.async_delete_issue(hass, DOMAIN, prefix + entry_id)
        except Exception:
            _LOGGER.warning("SmartShading: could not remove a wind repair", exc_info=True)
