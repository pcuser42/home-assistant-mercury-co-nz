"""Free-power offer validation and shared entity behavior."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import MercuryDataUpdateCoordinator


@dataclass(frozen=True)
class FreePowerOffer:
    """Only retain the fields needed for scheduling, not customer addresses."""

    service_id: str
    valid_from: date
    valid_to: date


def parse_free_power_offers(payload: object) -> list[FreePowerOffer]:
    """Validate the complete response so malformed data is not treated as no offers."""
    if not isinstance(payload, dict) or not isinstance(payload.get("offers"), list):
        raise ValueError("Invalid free-power offers response")
    offers = []
    for item in payload["offers"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid free-power offer")
        service_id = item.get("serviceId")
        start, end = item.get("validFrom"), item.get("validTo")
        if not isinstance(service_id, str) or not service_id:
            raise ValueError("Invalid free-power service ID")
        if not isinstance(start, str) or not isinstance(end, str):
            raise ValueError("Missing free-power offer dates")
        valid_from, valid_to = date.fromisoformat(start), date.fromisoformat(end)
        if (
            valid_from.isoformat() != start
            or valid_to.isoformat() != end
            or valid_to < valid_from
        ):
            raise ValueError("Invalid free-power offer date range")
        offers.append(FreePowerOffer(service_id, valid_from, valid_to))
    return offers


class MercuryRewardsEntity(CoordinatorEntity["MercuryDataUpdateCoordinator"]):
    """Reward data scoped to one electricity service."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-lightning"

    def __init__(
        self,
        coordinator: MercuryDataUpdateCoordinator,
        email: str,
        service_id: str,
        name: str,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._service_id = service_id
        self._attr_name = name
        email_hash = hashlib.md5(email.encode()).hexdigest()[:8]
        self._attr_unique_id = f"{email_hash}_{service_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{email}_{service_id}")},
        )

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.data is not None
            and self.coordinator.data.get("free_power_offers") is not None
        )

    @property
    def next_free_power_day(self) -> date | None:
        """Include today when it falls within an inclusive free-power range."""
        today = dt_util.now().date()
        offers = (self.coordinator.data or {}).get("free_power_offers") or []
        return min(
            (
                max(today, offer.valid_from)
                for offer in offers
                if offer.service_id == self._service_id and offer.valid_to >= today
            ),
            default=None,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_change(
                self.hass, self._midnight_update, hour=0, minute=0, second=0
            )
        )

    @callback
    def _midnight_update(self, now: datetime) -> None:
        """Roll dates over locally, without waiting for the next API poll."""
        self.async_write_ha_state()
