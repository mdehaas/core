"""Test recording the Adax energy use in long-term statistics."""

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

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
DAY_MS = 86_400_000
# 14 December 2026 03:00 UTC, the start of an Adax energy log day.
FIRST_DAY_MS = 1797217200000


def _point(day: int, energy_wh: int) -> dict[str, int]:
    """Return the log point of the given day after 14 December."""
    start = FIRST_DAY_MS + day * DAY_MS
    return {"fromTime": start, "toTime": start + DAY_MS, "energyWh": energy_wh}


def _log(*points: dict[str, int]) -> dict[str, Any]:
    return {"fromTime": points[0]["fromTime"], "toTime": 0, "points": list(points)}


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
    coordinator.adax_data_handler.fetch_room_energy_log = AsyncMock(return_value=None)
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


@pytest.mark.usefixtures("recorder_mock")
async def test_missed_days_filled_from_log(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    coordinator: AdaxEnergyCoordinator,
    cloud_coordinator: MagicMock,
) -> None:
    """Test whole days without any hour are filled from the energy log."""
    await _update(coordinator, cloud_coordinator, freezer, "2026-12-16T10:10Z", 500)

    cloud_coordinator.adax_data_handler.fetch_room_energy_log.return_value = _log(
        _point(0, 9990),
        _point(1, 4484),
        # Has an hour already, so it is not added.
        _point(2, 8480),
        # Missing 17 December, and 18 December has not ended yet.
        _point(4, 1234),
    )
    await _update(coordinator, cloud_coordinator, freezer, "2026-12-18T12:10Z", 200)

    assert await _statistics(hass) == [
        ("2026-12-14T03:00:00+00:00", 9.99, 9.99),
        ("2026-12-15T03:00:00+00:00", 4.484, 14.474),
        ("2026-12-16T09:00:00+00:00", 0.5, 14.974),
        ("2026-12-18T11:00:00+00:00", 0.2, 15.174),
    ]
    cloud_coordinator.adax_data_handler.fetch_room_energy_log.assert_called_with(1)
