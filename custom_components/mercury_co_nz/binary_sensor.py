"""Free-power status for Mercury electricity meters."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CONF_EMAIL, DOMAIN
from .coordinator import MercuryDataUpdateCoordinator
from .rewards import MercuryRewardsEntity


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    if not coordinator._discovered:
        raise ConfigEntryNotReady("Mercury electricity services not yet discovered")
    async_add_entities(
        MercuryFreePowerToday(
            coordinator, config_entry.data[CONF_EMAIL], service.service_id
        )
        for service in coordinator._discovered_electricity_services
    )


class MercuryFreePowerToday(MercuryRewardsEntity, BinarySensorEntity):
    """Whether today is included in a free-power offer for this meter."""

    def __init__(
        self, coordinator: MercuryDataUpdateCoordinator, email: str, service_id: str
    ) -> None:
        super().__init__(
            coordinator, email, service_id, "Free power today", "free_power_today"
        )

    @property
    def is_on(self) -> bool:
        return self.next_free_power_day == dt_util.now().date()
