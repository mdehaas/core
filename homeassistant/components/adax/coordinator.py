"""DataUpdateCoordinator for the Adax component."""

from datetime import datetime
import logging
from typing import Any, cast, override

from adax import Adax, AdaxAuthError
from adax_local import Adax as AdaxLocal

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_IP_ADDRESS, CONF_PASSWORD, CONF_TOKEN, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util, slugify
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    ACCOUNT_ID,
    DOMAIN,
    ENERGY_INTERVAL,
    ENERGY_SETTLE_TIME,
    HOUR,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


type AdaxConfigEntry = ConfigEntry[AdaxCloudCoordinator | AdaxLocalCoordinator]


class AdaxCloudCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Coordinator for updating data to and from Adax (cloud)."""

    config_entry: AdaxConfigEntry

    def __init__(self, hass: HomeAssistant, entry: AdaxConfigEntry) -> None:
        """Initialize the Adax coordinator used for Cloud mode."""
        super().__init__(
            hass,
            config_entry=entry,
            logger=_LOGGER,
            name="AdaxCloud",
            update_interval=SCAN_INTERVAL,
        )

        self.adax_data_handler = Adax(
            entry.data[ACCOUNT_ID],
            entry.data[CONF_PASSWORD],
            websession=async_get_clientsession(hass),
        )
        # When rooms were last received from Adax, rather than from the cache.
        self.fresh_data_time: datetime | None = None

    @override
    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch data from the Adax."""
        try:
            if hasattr(self.adax_data_handler, "fetch_rooms_info"):
                rooms = await self.adax_data_handler.fetch_rooms_info() or []
                _LOGGER.debug("fetch_rooms_info returned: %s", rooms)
                if rooms:
                    self.fresh_data_time = dt_util.utcnow()
            else:
                _LOGGER.debug("fetch_rooms_info method not available, using get_rooms")
                rooms = []

            if not rooms:
                _LOGGER.debug(
                    "No rooms from fetch_rooms_info, trying get_rooms as fallback"
                )
                rooms = await self.adax_data_handler.get_rooms() or []
                _LOGGER.debug("get_rooms fallback returned: %s", rooms)

            if not rooms:
                raise UpdateFailed("No rooms available from Adax API")

        except AdaxAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except OSError as e:
            raise UpdateFailed(f"Error communicating with API: {e}") from e

        for room in rooms:
            room["energyWh"] = int(room.get("energyWh", 0))

        return {r["id"]: r for r in rooms}


class AdaxEnergyCoordinator(DataUpdateCoordinator[None]):
    """Record the energy use of each room in hourly long-term statistics.

    The content endpoint gives each room's energy use of the past clock hour,
    which is added once per hour. Whole days missed while Home Assistant was
    not running are filled from the daily energy log. Adax allows one request
    per 30 seconds, so each update fetches the log of one room.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: AdaxConfigEntry,
        cloud_coordinator: AdaxCloudCoordinator,
    ) -> None:
        """Initialize the energy coordinator."""
        super().__init__(
            hass,
            config_entry=entry,
            logger=_LOGGER,
            name="AdaxEnergy",
            update_interval=ENERGY_INTERVAL,
        )
        self._cloud_coordinator = cloud_coordinator
        self._next_log_room = 0

    @override
    async def _async_update_data(self) -> None:
        """Add the past hour, and missed days from the log of the next room."""
        rooms = list(self._cloud_coordinator.data.values())
        if not rooms:
            return
        now = dt_util.utcnow()
        past_hour = now.replace(minute=0, second=0, microsecond=0) - HOUR
        # Adax updates energyWh a few seconds after the hour.
        fresh_data_time = self._cloud_coordinator.fresh_data_time
        has_past_hour = (
            fresh_data_time is not None
            and fresh_data_time >= past_hour + HOUR + ENERGY_SETTLE_TIME
        )

        log_room = rooms[self._next_log_room % len(rooms)]
        try:
            log = await self._cloud_coordinator.adax_data_handler.fetch_room_energy_log(
                log_room["id"]
            )
        except AdaxAuthError:
            # The room data update starts the reauthentication.
            log = None
        if log is not None:
            self._next_log_room += 1

        for room in rooms:
            new: dict[datetime, float] = {}
            if has_past_hour and room.get("energyWh") is not None:
                new[past_hour] = room["energyWh"] / 1000
            days = _complete_days(log, now) if room is log_room and log else {}
            if new or days:
                await self._async_add_statistics(room, new, days)

    async def _async_add_statistics(
        self,
        room: dict[str, Any],
        new: dict[datetime, float],
        days: dict[tuple[datetime, datetime], float],
    ) -> None:
        """Add the new hours and the days without any hour, keeping sums in order."""
        statistic_id = (
            f"{DOMAIN}:energy_{slugify(str(room['homeId']))}_{slugify(str(room['id']))}"
        )
        window_start = min([*new, *(start for start, _ in days)])
        recorder = get_instance(self.hass)
        rows = (
            await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                window_start,
                None,
                {statistic_id},
                "hour",
                None,
                {"state", "sum"},
            )
        ).get(statistic_id, [])
        if rows:
            base = (rows[0]["sum"] or 0.0) - (rows[0]["state"] or 0.0)
        else:
            last_stats = await recorder.async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
            )
            base = (
                last_stats[statistic_id][0]["sum"] or 0.0
                if last_stats.get(statistic_id)
                else 0.0
            )

        existing = {
            dt_util.utc_from_timestamp(row["start"]): row["state"] or 0.0
            for row in rows
        }
        new = {start: energy for start, energy in new.items() if start not in existing}
        hours = existing.keys() | new.keys()
        for (start, end), energy in days.items():
            if not any(start <= hour < end for hour in hours):
                new[start] = energy
        if not new:
            return

        first_new = min(new)
        total = base
        statistics: list[StatisticData] = []
        for start, energy in sorted((existing | new).items()):
            total += energy
            # Rows after an added day get a new sum as well.
            if start >= first_new:
                statistics.append(StatisticData(start=start, state=energy, sum=total))
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{room['name']} energy",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
        async_add_external_statistics(self.hass, metadata, statistics)


def _complete_days(
    log: dict[str, Any], now: datetime
) -> dict[tuple[datetime, datetime], float]:
    """Return the energy in kWh of each day in the log that has ended."""
    days: dict[tuple[datetime, datetime], float] = {}
    for point in log.get("points") or []:
        start = dt_util.utc_from_timestamp(point["fromTime"] / 1000)
        end = dt_util.utc_from_timestamp(point["toTime"] / 1000)
        # The last point is the running total of the current day.
        if end > now or point.get("energyWh") is None or start.minute:
            continue
        days[start, end] = point["energyWh"] / 1000
    return days


class AdaxLocalCoordinator(DataUpdateCoordinator[dict[str, Any] | None]):
    """Coordinator for updating data to and from Adax (local)."""

    def __init__(self, hass: HomeAssistant, entry: AdaxConfigEntry) -> None:
        """Initialize the Adax coordinator used for Local mode."""
        super().__init__(
            hass,
            config_entry=entry,
            logger=_LOGGER,
            name="AdaxLocal",
            update_interval=SCAN_INTERVAL,
        )

        self.adax_data_handler = AdaxLocal(
            entry.data[CONF_IP_ADDRESS],
            entry.data[CONF_TOKEN],
            websession=async_get_clientsession(hass, verify_ssl=False),
        )

    @override
    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from the Adax."""
        if result := await self.adax_data_handler.get_status():
            return cast(dict[str, Any], result)
        raise UpdateFailed("Got invalid status from device")
