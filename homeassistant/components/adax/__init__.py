"""The Adax integration."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, async_noop

from .const import CONNECTION_TYPE, LOCAL
from .coordinator import (
    AdaxCloudCoordinator,
    AdaxConfigEntry,
    AdaxEnergyCoordinator,
    AdaxLocalCoordinator,
)

PLATFORMS = [Platform.CLIMATE, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: AdaxConfigEntry) -> None:
    """Set up Adax from a config entry."""
    if entry.data.get(CONNECTION_TYPE) == LOCAL:
        local_coordinator = AdaxLocalCoordinator(hass, entry)
        entry.runtime_data = local_coordinator
    else:
        cloud_coordinator = AdaxCloudCoordinator(hass, entry)
        entry.runtime_data = cloud_coordinator

    await entry.runtime_data.async_config_entry_first_refresh()

    if (
        isinstance(entry.runtime_data, AdaxCloudCoordinator)
        and "recorder" in hass.config.components
    ):
        energy_coordinator = AdaxEnergyCoordinator(hass, entry, entry.runtime_data)
        # Poll without entities listening, as the data goes to the statistics.
        entry.async_on_unload(energy_coordinator.async_add_listener(async_noop))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: AdaxConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_migrate_entry(
    hass: HomeAssistant, config_entry: AdaxConfigEntry
) -> None:
    """Migrate old entry."""
    # convert title and unique_id to string
    if config_entry.version == 1:
        if isinstance(config_entry.unique_id, int):
            hass.config_entries.async_update_entry(  # type: ignore[unreachable]
                config_entry,
                unique_id=str(config_entry.unique_id),
                title=str(config_entry.title),
            )
