"""Test recording the Adax energy use in long-term statistics."""

from datetime import datetime
from typing import Any
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from homeassistant.components.adax.const import DOMAIN
from homeassistant.components.adax.coordinator import AdaxEnergyCoordinator
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

STATISTIC_ID = f"{DOMAIN}:energy_1_1"


async def _statistics(hass: HomeAssistant) -> list[tuple[str, float, Any]]:
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {STATISTIC_ID},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (
            dt_util.utc_from_timestamp(row["start"]).isoformat(),
            pytest.approx(row["state"]),
            pytest.approx(row["sum"]),
        )
        for row in stats.get(STATISTIC_ID, [])
    ]


@pytest.fixture
def cloud_coordinator() -> MagicMock:
    """Return a cloud coordinator with one room."""
    coordinator = MagicMock()
    coordinator.data = {1: {"id": 1, "homeId": 1, "name": "Slaapkamer"}}
    coordinator.fresh_data_time = None
    return coordinator


@pytest.fixture
def coordinator(
    hass: HomeAssistant, cloud_coordinator: MagicMock
) -> AdaxEnergyCoordinator:
    """Return the energy coordinator."""
    return AdaxEnergyCoordinator(
        hass, MockConfigEntry(domain=DOMAIN), cloud_coordinator
    )


async def _update(
    coordinator: AdaxEnergyCoordinator,
    cloud_coordinator: MagicMock,
    freezer: FrozenDateTimeFactory,
    now: str,
    energy_wh: int,
    fetched: str | None = None,
) -> None:
    """Run an update at now, with energyWh received at fetched."""
    freezer.move_to(now)
    cloud_coordinator.data[1]["energyWh"] = energy_wh
    cloud_coordinator.fresh_data_time = datetime.fromisoformat(fetched or now)
    await coordinator._async_update_data()
    # Updates are ten minutes apart, so the previous one has been written.
    await async_wait_recording_done(coordinator.hass)


@pytest.mark.usefixtures("recorder_mock")
async def test_past_hour_recorded(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    coordinator: AdaxEnergyCoordinator,
    cloud_coordinator: MagicMock,
) -> None:
    """Test the past hour is recorded once, after Adax has updated it."""
    await _update(coordinator, cloud_coordinator, freezer, "2026-12-21T16:10Z", 444)
    await _update(coordinator, cloud_coordinator, freezer, "2026-12-21T16:20Z", 500)
    # Too soon after the hour, energyWh can still be the hour before.
    await _update(coordinator, cloud_coordinator, freezer, "2026-12-21T17:02Z", 300)
    # The data is from before the hour.
    await _update(
        coordinator,
        cloud_coordinator,
        freezer,
        "2026-12-21T17:12Z",
        300,
        fetched="2026-12-21T16:59Z",
    )
    await _update(coordinator, cloud_coordinator, freezer, "2026-12-21T17:22Z", 300)

    assert await _statistics(hass) == [
        ("2026-12-21T15:00:00+00:00", 0.444, 0.444),
        ("2026-12-21T16:00:00+00:00", 0.3, 0.744),
    ]
