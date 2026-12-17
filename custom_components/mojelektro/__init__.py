from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from .const import DOMAIN
import logging

_LOGGER = logging.getLogger(__name__)

# Define CONFIG_SCHEMA as config entry only
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the integration via configuration.yaml (if applicable)."""
    return True

def _entry_meter_id(entry: ConfigEntry) -> str | None:
    meter_id = entry.data.get("meter_id")
    if isinstance(meter_id, str) and meter_id:
        return meter_id
    return None


def entry_has_meter(entry: ConfigEntry, meter_id: str) -> bool:
    """True for a matching unique id or a stored meter id, including disabled entries."""

    return entry.unique_id == meter_id or entry.data.get("meter_id") == meter_id


def meter_already_configured(entries: list[ConfigEntry], meter_id: str) -> bool:
    """True when any entry, including a disabled one, already has this meter."""

    return any(entry_has_meter(entry, meter_id) for entry in entries)


def other_entry_owns_meter(entry: ConfigEntry, entries: list[ConfigEntry]) -> bool:
    """True when an earlier enabled entry already owns this meter.

    Disabled entries are skipped. ``entries`` must be insertion order:
    assigning a unique id appends the entry on the domain index, so that
    index cannot be used to decide which duplicate keeps running.
    """

    meter_id = _entry_meter_id(entry)
    if meter_id is None:
        return False
    for other in entries:
        if getattr(other, "disabled_by", None):
            continue
        if not entry_has_meter(other, meter_id):
            continue
        return other.entry_id != entry.entry_id
    return False


def _unique_id_taken(
    entry: ConfigEntry,
    entries: list[ConfigEntry],
    meter_id: str,
) -> bool:
    """True when another entry, including a disabled one, already has this id."""

    return any(
        other.entry_id != entry.entry_id and other.unique_id == meter_id
        for other in entries
    )


def configured_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Domain entries in insertion order, including disabled ones."""

    return [
        item
        for item in hass.config_entries.async_entries()
        if item.domain == DOMAIN
    ]


def _other_enabled_entries(
    entry: ConfigEntry,
    entries: list[ConfigEntry],
    meter_id: str,
) -> list[ConfigEntry]:
    """Other enabled entries for this meter. Disabled rows are not pollers."""

    return [
        other
        for other in entries
        if other.entry_id != entry.entry_id
        and not getattr(other, "disabled_by", None)
        and entry_has_meter(other, meter_id)
    ]


def _yearly_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, version=1, key=f"mojelektro_yearly_{entry_id}")


async def _adopt_yearly_store(
    hass: HomeAssistant,
    entry: ConfigEntry,
    others: list[ConfigEntry],
) -> None:
    """Copy a duplicate's yearly file when this entry has none of its own."""

    if not others:
        return
    ours = _yearly_store(hass, entry.entry_id)
    if await ours.async_load():
        return
    for other in others:
        payload = await _yearly_store(hass, other.entry_id).async_load()
        if payload:
            await ours.async_save(payload)
            return


async def _unload_loaded_duplicates(
    hass: HomeAssistant,
    others: list[ConfigEntry],
) -> bool:
    """Stop entries that are already polling. False when one will not stop."""

    for other in others:
        if getattr(other, "state", None) != ConfigEntryState.LOADED:
            continue
        if not await hass.config_entries.async_unload(other.entry_id):
            _LOGGER.error(
                "Could not unload duplicate meter entry %s",
                other.entry_id,
            )
            return False
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up the integration from a config entry."""
    entries = configured_entries(hass)
    if other_entry_owns_meter(entry, entries):
        _LOGGER.error("Meter %s is already configured", entry.data.get("meter_id"))
        return False
    meter_id = _entry_meter_id(entry)
    if meter_id is not None:
        others = _other_enabled_entries(entry, entries, meter_id)
        if not await _unload_loaded_duplicates(hass, others):
            return False
        await _adopt_yearly_store(hass, entry, others)
    if (
        entry.unique_id is None
        and isinstance(meter_id, str)
        and meter_id
        and not _unique_id_taken(entry, entries, meter_id)
    ):
        hass.config_entries.async_update_entry(entry, unique_id=meter_id)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry.data

    # Migrate existing entities to be grouped under a single device
    await migrate_existing_entities_to_device(hass, entry)

    # Forward the setup to sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    
    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Handle removal of an entry."""
    unload_ok = await hass.config_entries.async_forward_entry_unload(entry, "sensor")
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok

async def migrate_existing_entities_to_device(hass: HomeAssistant, entry: ConfigEntry):
    """Migrate old entities without devices to a single device."""
    entity_registry = er.async_get(hass)
    meter_id = entry.data.get("meter_id")
    
    _LOGGER.info(f"Entity migration started for meter_id {meter_id}.")

    # Find all entities for this integration
    for entity_entry in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        # If the entity doesn't have a device_id, we'll assign it to the new device
        if entity_entry.device_id is None:
            _LOGGER.debug(f"Migrating entity {entity_entry.entity_id} to new device.")
    
    _LOGGER.debug(f"Entity migration completed for integration {DOMAIN}.")
