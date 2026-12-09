"""Tests for authenticated free-power rewards and meter-scoped entities."""

import logging
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.mercury_co_nz.binary_sensor import MercuryFreePowerToday
from custom_components.mercury_co_nz.binary_sensor import (
    async_setup_entry as setup_binary,
)
from custom_components.mercury_co_nz.const import DOMAIN
from custom_components.mercury_co_nz.coordinator import MercuryDataUpdateCoordinator
from custom_components.mercury_co_nz.mercury_api import MercuryAPI, MercuryRewardsError
from custom_components.mercury_co_nz.rewards import (
    FreePowerOffer,
    parse_free_power_offers,
)
from custom_components.mercury_co_nz.sensor import MercuryNextFreePowerDay
from custom_components.mercury_co_nz.sensor import async_setup_entry as setup_sensor

URL = "https://apis.mercury.co.nz/rewards/v1/customers/test-customer/offers/free-power"
OFFER = {
    "serviceId": "meter-a",
    "validFrom": "2026-12-12",
    "validTo": "2026-12-13",
}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"offers": None},
        {"offers": [None]},
        {"offers": [{**OFFER, "serviceId": ""}]},
        {"offers": [{**OFFER, "validFrom": "2026-02-30"}]},
        {"offers": [{**OFFER, "validFrom": "20261212"}]},
        {"offers": [{**OFFER, "validTo": "2026-12-11"}]},
    ],
)
def test_invalid_rewards_are_not_empty_success(payload):
    with pytest.raises(ValueError):
        parse_free_power_offers(payload)


def test_normalization_retains_only_scheduling_data():
    offers = parse_free_power_offers(
        {
            "offers": [
                {**OFFER, "installationAddress": "private", "accountId": "private"}
            ]
        }
    )
    assert offers == [FreePowerOffer("meter-a", date(2026, 12, 12), date(2026, 12, 13))]
    assert parse_free_power_offers({"offers": []}) == []


def make_client(token="fresh-token"):
    client = MagicMock()
    client.access_token = token
    client.customer_id = "test-customer"
    client.config.api_subscription_key = "test-key"
    return client


def make_api(*statuses):
    session = MagicMock()
    responses = []
    for status in statuses:
        response = MagicMock(status=status)
        response.json = AsyncMock(return_value={"offers": [OFFER]})
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        responses.append(context)
    session.get.side_effect = responses
    api = MercuryAPI(session, "test@example.com", "test-password")
    api._client = make_client()
    api._authenticated = True
    return api


async def test_rewards_refresh_before_using_token():
    api = make_api(200)
    api._client.access_token = "expired-token"
    api._client.refresh_if_needed.side_effect = lambda: setattr(
        api._client, "access_token", "fresh-token"
    )
    offers = await api.get_free_power_offers()
    request = api._session.get.call_args
    assert request.args == (URL,)
    assert request.kwargs["headers"] == {
        "Authorization": "Bearer fresh-token",
        "Ocp-Apim-Subscription-Key": "test-key",
    }
    assert request.kwargs["allow_redirects"] is False
    assert offers[0].service_id == "meter-a"


@pytest.mark.parametrize("second_status", [200, 401])
async def test_unauthorized_reauthenticates_once(second_status):
    api = make_api(401, second_status)
    old_client = api._client

    async def authenticate():
        if not api._authenticated:
            api._client = make_client("new-token")
            api._authenticated = True
        return True

    api.authenticate = AsyncMock(side_effect=authenticate)
    if second_status == 200:
        assert await api.get_free_power_offers() == parse_free_power_offers(
            {"offers": [OFFER]}
        )
    else:
        with pytest.raises(MercuryRewardsError, match="HTTP 401"):
            await api.get_free_power_offers()
    requests = api._session.get.call_args_list
    assert len(requests) == 2
    assert requests[1].kwargs["headers"]["Authorization"] == "Bearer new-token"
    assert api.authenticate.await_count == 2
    old_client.close.assert_called_once()


async def test_forbidden_does_not_repeat_login():
    api = make_api(403)
    api.authenticate = AsyncMock(return_value=True)
    with pytest.raises(MercuryRewardsError, match="HTTP 403"):
        await api.get_free_power_offers()
    api.authenticate.assert_awaited_once()
    api._session.get.assert_called_once()


async def test_login_failure_does_not_request_rewards():
    api = make_api()
    api.authenticate = AsyncMock(return_value=False)
    with pytest.raises(MercuryRewardsError, match="authentication failed"):
        await api.get_free_power_offers()
    api._session.get.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        MercuryRewardsError("HTTP 403"),
        aiohttp.ClientConnectionError("offline"),
        TimeoutError(),
        ValueError("invalid payload"),
    ],
)
async def test_rewards_failure_does_not_invalidate_usage(error, caplog):
    coordinator = MercuryDataUpdateCoordinator.__new__(MercuryDataUpdateCoordinator)
    coordinator.api = SimpleNamespace(
        get_free_power_offers=AsyncMock(side_effect=error)
    )
    coordinator.data = {"total_usage": 12}
    coordinator.last_update_success = True
    assert await coordinator._async_update_free_power_offers() is None
    assert coordinator.data == {"total_usage": 12}
    assert coordinator.last_update_success
    assert "free-power rewards unavailable" in caplog.text
    coordinator.api.get_free_power_offers = AsyncMock(return_value=[])
    assert await coordinator._async_update_free_power_offers() == []


async def test_full_update_preserves_usage_when_rewards_fail():
    coordinator = MercuryDataUpdateCoordinator.__new__(MercuryDataUpdateCoordinator)
    coordinator.api = SimpleNamespace(
        get_usage_data=AsyncMock(return_value={"meter-a": {"total_usage": 12}}),
        get_bill_summary=AsyncMock(return_value={"balance": 5}),
        get_monthly_summary=AsyncMock(return_value={}),
        get_weekly_summary=AsyncMock(return_value={}),
        get_usage_content=AsyncMock(return_value={}),
        get_electricity_plans=AsyncMock(return_value={}),
        get_free_power_offers=AsyncMock(side_effect=MercuryRewardsError("HTTP 403")),
    )
    coordinator._primary_service_id = "meter-a"
    coordinator._discovered_gas_services = []
    coordinator._importers = {}
    coordinator._discover_icps_if_needed = AsyncMock()
    coordinator._store_daily_data_json = AsyncMock()
    coordinator._store_hourly_data_json = AsyncMock()
    coordinator._load_extended_historical_data = AsyncMock(return_value={})
    coordinator._load_extended_hourly_data = AsyncMock(return_value={})
    data = await coordinator._async_update_data()
    assert data["total_usage"] == 12
    assert data["bill_balance"] == 5
    assert data["free_power_offers"] is None


@pytest.mark.parametrize("discovered", [True, False])
async def test_both_platforms_create_rewards_for_discovered_services(hass, discovered):
    coordinator = MagicMock()
    coordinator._discovered = discovered
    coordinator._discovered_electricity_services = [
        SimpleNamespace(service_id="pinned-meter")
    ]
    coordinator._discovered_gas_services = []
    coordinator._primary_service_id = "pinned-meter"
    entry = SimpleNamespace(
        entry_id="test",
        data={"email": "test@example.com"},
        async_on_unload=MagicMock(),
    )
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    sensors, binaries = [], []
    await setup_sensor(hass, entry, lambda entities: sensors.extend(entities))
    if not discovered:
        assert not any(
            isinstance(entity, MercuryNextFreePowerDay) for entity in sensors
        )
        with pytest.raises(ConfigEntryNotReady):
            await setup_binary(hass, entry, lambda entities: binaries.extend(entities))
        coordinator._discovered = True
        coordinator.async_add_listener.call_args.args[0]()
        coordinator.async_add_listener.return_value.assert_called_once()
        entry.async_on_unload.call_args.args[0]()
        coordinator.async_add_listener.return_value.assert_called_once()
    await setup_binary(hass, entry, lambda entities: binaries.extend(entities))
    rewards = [
        entity for entity in sensors if isinstance(entity, MercuryNextFreePowerDay)
    ]
    assert len(rewards) == len(binaries) == 1
    assert rewards[0]._service_id == binaries[0]._service_id == "pinned-meter"


@pytest.mark.parametrize(
    ("day", "expected", "active"),
    [
        (11, date(2026, 12, 12), False),
        (12, date(2026, 12, 12), True),
        (13, date(2026, 12, 13), True),
        (14, None, False),
    ],
)
def test_inclusive_ranges_service_filter_and_no_future_days(day, expected, active):
    coordinator = MagicMock()
    coordinator.data = {
        "free_power_offers": parse_free_power_offers(
            {
                "offers": [
                    {
                        **OFFER,
                        "serviceId": "other-meter",
                        "validFrom": "2026-12-01",
                        "validTo": "2027-01-01",
                    },
                    OFFER,
                    OFFER,
                    {**OFFER, "validFrom": "2025-12-01", "validTo": "2025-12-01"},
                ]
            }
        )
    }
    sensor = MercuryNextFreePowerDay(coordinator, "test@example.com", "meter-a")
    binary = MercuryFreePowerToday(coordinator, "test@example.com", "meter-a")
    with patch(
        "custom_components.mercury_co_nz.rewards.dt_util.now",
        return_value=datetime(2026, 12, day, tzinfo=ZoneInfo("Pacific/Auckland")),
    ):
        assert sensor.native_value == expected
        assert binary.is_on is active
    assert sensor.device_info["identifiers"] == {
        ("mercury_co_nz", "test@example.com_meter-a")
    }


@pytest.mark.parametrize(
    ("offers", "success", "available"),
    [
        (None, True, False),
        ([], True, True),
        ([], False, False),
    ],
)
def test_availability_distinguishes_failure_from_empty(offers, success, available):
    coordinator = MagicMock(last_update_success=success)
    coordinator.data = {"free_power_offers": offers}
    for cls in (MercuryNextFreePowerDay, MercuryFreePowerToday):
        entity = cls(coordinator, "test@example.com", "meter-a")
        assert entity.available is available


async def test_local_midnight_updates_without_poll_and_removes_listener(hass):
    coordinator = DataUpdateCoordinator(hass, logging.getLogger(__name__), name="test")
    coordinator.async_set_updated_data(
        {"free_power_offers": parse_free_power_offers({"offers": [OFFER]})}
    )
    sensor = MercuryNextFreePowerDay(coordinator, "test@example.com", "meter-a")
    binary = MercuryFreePowerToday(coordinator, "test@example.com", "meter-a")
    sensor.hass = binary.hass = hass
    sensor.entity_id = "sensor.test_rewards"
    binary.entity_id = "binary_sensor.test_rewards"
    old_tz = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZoneInfo("Pacific/Auckland"))
    try:
        before = datetime(2026, 12, 11, 23, 59, tzinfo=ZoneInfo("Pacific/Auckland"))
        with patch("homeassistant.util.dt.now", return_value=before):
            await sensor.async_added_to_hass()
            await binary.async_added_to_hass()
            sensor.async_write_ha_state()
            binary.async_write_ha_state()
        assert hass.states.get(binary.entity_id).state == "off"
        midnight = before + timedelta(minutes=1)
        with patch("homeassistant.util.dt.now", return_value=midnight):
            async_fire_time_changed(hass, midnight)
            await hass.async_block_till_done()
        assert hass.states.get(binary.entity_id).state == "on"
        assert hass.states.get(sensor.entity_id).state == "2026-12-12"
        await sensor.async_remove()
        await binary.async_remove()
    finally:
        dt_util.set_default_time_zone(old_tz)
