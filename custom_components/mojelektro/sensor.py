from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any

from homeassistant.components.sensor import (
    ENTITY_ID_FORMAT,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import generate_entity_id
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DECIMAL,
    CONF_METER_ID,
    CONF_TOKEN,
    DOMAIN,
    YEARLY_EARLIEST_FETCH_HOUR,
    YEARLY_FETCH_HOURS,
    YEARLY_FETCH_MINUTE,
    YEARLY_SENSOR_BALANCE,
    YEARLY_SENSOR_INPUT,
    YEARLY_SENSOR_OUTPUT,
)
from .moj_elektro_api import MojElektroApi
from .yearly import (
    Pair,
    RegisterFetch,
    YearlySnapshot,
    attempt_is_fresh,
    build_snapshot,
    duplicate_reading_types,
    expected_register_date,
    fetch_allowed,
    has_usable_reading,
    is_range_error,
    is_stale,
    latest_window,
    opening_snapshot,
    register_windows,
    shared_opening,
    yearly_balance_start,
    retry_not_before,
    select_latest,
    snapshot_from_dict,
    snapshot_to_dict,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    """Set up MojeElektro sensors dynamically from a config entry."""


    token = entry.data[CONF_TOKEN]
    meter_id = entry.data[CONF_METER_ID]
    decimal = entry.data.get(CONF_DECIMAL)
    session = async_get_clientsession(hass)


    api = MojElektroApi(token, meter_id, decimal, session)

    # Initialize the update coordinator
    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name="mojelektro_sensor",
        update_method=api.getData,
        update_interval=timedelta(seconds=30),  # Adjust as necessary
    )

    # Fetch initial data. A failure leaves data as None and must not skip setup.
    await coordinator.async_refresh()

    # Store coordinator for reference in sensor entities
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    sensors: list[Any] = _legacy_sensors(coordinator, entry.entry_id, meter_id, hass)
    legacy_added = bool(sensors)

    sw_version = await hass.async_add_executor_job(_read_manifest_version)
    zone = dt_util.get_time_zone(hass.config.time_zone)
    store: Store[dict[str, Any]] = Store(
        hass,
        version=1,
        key=f"mojelektro_yearly_{entry.entry_id}",
    )
    yearly = YearlyCoordinator(hass, _LOGGER, api, entry, store, zone)
    if zone is None:
        _LOGGER.error(
            "Yearly balance disabled; time zone %s is unknown",
            hass.config.time_zone,
        )
    else:
        await yearly.async_load_snapshot()

    sensors.extend(build_yearly_entities(yearly, meter_id, api.decimal, sw_version))
    async_add_entities(sensors)
    if not legacy_added:
        _listen_for_legacy_sensors(
            entry,
            coordinator,
            entry.entry_id,
            meter_id,
            hass,
            async_add_entities,
        )

    if zone is not None:
        _register_yearly_listeners(hass, entry, yearly)


def _legacy_sensors(
    coordinator: DataUpdateCoordinator[Any],
    entry_id: str,
    meter_id: str,
    hass: HomeAssistant,
) -> list[MojElektroSensor]:
    """Legacy sensors for one successful payload. An empty payload adds nothing."""

    data = coordinator.data
    if not isinstance(data, dict) or not data:
        return []
    return [
        MojElektroSensor(coordinator, entry_id, measurement, meter_id, hass)
        for measurement in data
    ]


def _listen_for_legacy_sensors(
    entry: ConfigEntry,
    coordinator: DataUpdateCoordinator[Any],
    entry_id: str,
    meter_id: str,
    hass: HomeAssistant,
    async_add_entities: Any,
) -> None:
    """Add the legacy sensors on the first refresh that returns measurements.

    The listener also keeps the quarter-hour poll scheduled until those
    entities exist. Removing it is safe to call twice.
    """

    remove_listener: Any = None

    @callback
    def _add_legacy_sensors() -> None:
        nonlocal remove_listener
        if remove_listener is None:
            return
        created = _legacy_sensors(coordinator, entry_id, meter_id, hass)
        if not created:
            return
        unsub = remove_listener
        remove_listener = None
        try:
            async_add_entities(created)
        finally:
            unsub()

    def _stop_listening() -> None:
        nonlocal remove_listener
        unsub = remove_listener
        remove_listener = None
        if unsub is not None:
            unsub()

    remove_listener = coordinator.async_add_listener(_add_legacy_sensors)
    entry.async_on_unload(_stop_listening)


class MojElektroSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Sensor from MojElektro."""

    def __init__(self, coordinator, entry_id, measurement_name, meter_id, hass):


        super().__init__(coordinator)

        # Store meter_id as an instance variable
        self.meter_id = meter_id

        current_ids = hass.states.async_entity_ids()
        entity_id = generate_entity_id( ENTITY_ID_FORMAT, f"{DOMAIN}_{measurement_name.lower()}", current_ids )

        self._attr_unique_id = f"{meter_id}-{entity_id}"
        self._attr_name = f"Moj Elektro {measurement_name.replace('_', ' ')}"
        self.measurement_name = measurement_name
        self._last_known_state = None

        if self.measurement_name.startswith('casovni_blok'):
            # For casovni_blok sensors
            self._attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
            self._attr_unit_of_measurement = "kW"  # Direct string to avoid any confusion
            self._attr_device_class = SensorDeviceClass.POWER  # Use POWER device class for power sensors
            self._attr_icon = "mdi:flash"
        else:
            # For other sensors
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_unit_of_measurement = "kWh"  # Direct string to avoid any confusion
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            self._attr_icon = "mdi:transmission-tower"

            
    @property
    def device_info(self):
        """Return device information for grouping sensors under a device."""
        return {
            "identifiers": {(DOMAIN, self.meter_id)},  # Use the stored meter_id
            "name": "Moj Elektro",
            "manufacturer": "Moj Elektro",
            "model": self.meter_id,
            "sw_version": self.get_version(),
            "entry_type": DeviceEntryType.SERVICE,  # Use enum instead of string
        }
        _LOGGER.debug(f"Setting up device info {self.meter_id} .")
    @property  # type: ignore[misc]
    def state(self):
        """Return the state of the sensor.

        SensorEntity.state is final. This override keeps the last
        casovni_blok value when a later reading is missing.
        """
        data = self.coordinator.data.get(self.measurement_name)
        if data is not None:
            try:
                # Store the current data as the last known good state
                self._last_known_state = float(data)
                return self._last_known_state
            except ValueError:
                pass
        
        # If data is None or invalid, return the last known good state for casovni_blok sensors
        if self.measurement_name.startswith('casovni_blok'):
            return self._last_known_state
            
        return None

    # Get the version from the manifest.json
    def get_version(self):
        manifest_path = os.path.join(os.path.dirname(__file__), 'manifest.json')
        with open(manifest_path, 'r') as f:
            manifest = json.load(f)
        return manifest.get('version', 'Unknown')

def _coordinator_init_kwargs(entry: ConfigEntry) -> dict[str, Any]:
    """Pass config_entry only on Home Assistant versions that accept it."""

    parameters = inspect.signature(DataUpdateCoordinator.__init__).parameters
    if "config_entry" in parameters:
        return {"config_entry": entry}
    return {}


def _read_manifest_version() -> str | None:
    """Read manifest.json off the event loop. None omits sw_version."""

    manifest_path = os.path.join(os.path.dirname(__file__), "manifest.json")
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    if isinstance(version, str) and version:
        return version
    return None


_YEARLY_DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key=YEARLY_SENSOR_INPUT,
        name="Moj Elektro yearly input",
        icon="mdi:transmission-tower",
        device_class=SensorDeviceClass.ENERGY,
        state_class=None,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key=YEARLY_SENSOR_OUTPUT,
        name="Moj Elektro yearly output",
        icon="mdi:transmission-tower",
        device_class=SensorDeviceClass.ENERGY,
        state_class=None,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key=YEARLY_SENSOR_BALANCE,
        name="Moj Elektro yearly balance",
        icon="mdi:scale-balance",
        device_class=SensorDeviceClass.ENERGY,
        state_class=None,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
)


class YearlyCoordinator(DataUpdateCoordinator[YearlySnapshot | None]):
    """Scheduled register fetch. update_interval is None; failures keep data."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        api: MojElektroApi,
        entry: ConfigEntry,
        store: Store[dict[str, Any]],
        zone: tzinfo | None,
    ) -> None:
        super().__init__(
            hass,
            logger,
            name="mojelektro_yearly",
            update_interval=None,
            update_method=None,
            **_coordinator_init_kwargs(entry),
        )
        self._api = api
        self._entry = entry
        self._store = store
        self._zone = zone
        self._snapshot: YearlySnapshot | None = None
        self._previous_snapshot: YearlySnapshot | None = None
        self._closing_snapshot: YearlySnapshot | None = None
        self._previous_closed = False
        self._opening_blocks: list[dict[str, Any]] | None = None
        self._lock = asyncio.Lock()
        self._retry_not_before: datetime | None = None
        self._retry_logged_on: date | None = None
        self._resume_on: date | None = None
        self._no_opening_on: date | None = None
        self._auth_stopped = False
        self._slot_unsubs: list[Any] = []
        self._decimal_places = api.decimal

    def _result_snapshot(self) -> YearlySnapshot | None:
        """Accepted current year, or the completed previous year until that exists."""

        snapshot = self._snapshot
        year = dt_util.now().date().year
        if (
            isinstance(snapshot, YearlySnapshot)
            and snapshot.accepted
            and snapshot.balance_year == year
        ):
            return snapshot
        if self._closing_snapshot is not None:
            return self._closing_snapshot
        previous = self._previous_snapshot
        if (
            isinstance(previous, YearlySnapshot)
            and previous.accepted
            and previous.balance_year == year - 1
        ):
            return previous
        if isinstance(snapshot, YearlySnapshot) and snapshot.balance_year == year:
            return snapshot
        return None

    async def _async_update_data(self) -> YearlySnapshot | None:
        await self._fetch_if_due()
        return self._result_snapshot()

    async def async_run_fetch(self, *_args: object) -> None:
        await self.async_refresh()

    async def async_on_local_midnight(self, now: datetime) -> None:
        async with self._lock:
            today = now.date()
            if self._resume_on is not None and self._resume_on.year != today.year:
                self._resume_on = None
                self._no_opening_on = None
            snapshot = self._snapshot
            if (
                isinstance(snapshot, YearlySnapshot)
                and snapshot.balance_year != today.year
            ):
                self._previous_snapshot = snapshot
                self._snapshot = None
                self._previous_closed = False
                self.async_set_updated_data(self._result_snapshot())
                _LOGGER.debug("Kept the previous yearly total at local midnight")
                return
            self.async_update_listeners()

    async def async_load_snapshot(self) -> None:
        try:
            payload = await self._store.async_load()
        except Exception as err:
            _LOGGER.warning("Ignoring unreadable yearly snapshot (%s)", type(err).__name__)
            return
        if payload is None:
            return
        self._restore_discovery(payload)
        self._restore_previous_year(payload)
        snapshot = snapshot_from_dict(payload)
        if snapshot is None:
            if (
                not _payload_has_discovery(payload)
                and self._previous_snapshot is None
                and self._closing_snapshot is None
            ):
                _LOGGER.warning("Ignoring invalid yearly balance snapshot")
            shown = self._result_snapshot()
            if shown is not None and shown.accepted:
                self.async_set_updated_data(shown)
            return
        today = dt_util.now().date()
        if snapshot.balance_year == today.year - 1:
            self._previous_snapshot = snapshot
            _LOGGER.debug(
                "Kept %s snapshot for the year-end close",
                snapshot.balance_year,
            )
        elif snapshot.balance_year == today.year:
            self._snapshot = snapshot
        else:
            _LOGGER.debug("Yearly snapshot is for %s and is not shown", snapshot.balance_year)
        shown = self._result_snapshot()
        if shown is not None and shown.accepted:
            self.async_set_updated_data(shown)

    async def _fetch_if_due(self) -> None:
        async with self._lock:
            await self._fetch_locked()

    async def _fetch_locked(self) -> None:
        if (
            self._shutdown_requested
            or self._auth_stopped
            or self._entry.pref_disable_polling
            or self._zone is None
        ):
            return
        now = dt_util.now()
        if now.hour < YEARLY_EARLIEST_FETCH_HOUR:
            _LOGGER.debug("Yearly fetch skipped before %s:00 local", YEARLY_EARLIEST_FETCH_HOUR)
            return
        now_utc = dt_util.utcnow()
        if not fetch_allowed(
            now,
            snapshot=self._snapshot,
            retry_until=self._retry_not_before,
            now_utc=now_utc,
        ):
            _LOGGER.debug("Yearly fetch skipped; retry window or already accepted")
            return
        try:
            await self._fetch_pair(now, now.date())
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            _LOGGER.warning("Yearly fetch failed (%s)", type(err).__name__)

    def _stored_baseline(self, today: date) -> Pair | None:
        snapshot = self._snapshot
        if not isinstance(snapshot, YearlySnapshot):
            return None
        if snapshot.balance_year != today.year:
            return None
        if snapshot.import_baseline.local_date != snapshot.export_baseline.local_date:
            return None
        return Pair(
            import_reading=snapshot.import_baseline,
            export_reading=snapshot.export_baseline,
        )

    def _discovery_start(self, year_start: date, today: date) -> date:
        """First civil date still worth requesting.

        A window that contained samples but no shared date can stay behind.
        An empty HTTP 200 cannot.
        """

        resume = self._resume_on
        if resume is None or resume.year != today.year or resume < year_start:
            return year_start
        return resume

    async def _discover_baseline(
        self,
        year_start: date,
        today: date,
        now: datetime,
    ) -> Pair | None:
        """Walk 35-day windows until both registers share a date.

        A failed window is retried. An empty HTTP 200, or a window whose
        samples are all rejected, is retried too. A window that contained a
        usable reading but no shared date stays behind. A finished walk
        with no shared date waits until the next civil day, then starts
        at 1 January again.
        """

        self._opening_blocks = None
        start_from = self._discovery_start(year_start, today)
        if start_from > today:
            return None
        unproven = start_from
        prefix_is_usable = True
        for start, end in register_windows(start_from, today):
            if self._shutdown_requested:
                return None
            fetch = await self._api.get_register_blocks(start, end)
            if self._shutdown_requested:
                return None
            if _parsed_blocks(fetch) and fetch.blocks is not None:
                self._maybe_close_previous_year(fetch.blocks, now, today)
                found = shared_opening(fetch.blocks, year_start, now)
                if found is not None:
                    self._resume_on = None
                    self._no_opening_on = None
                    self._opening_blocks = fetch.blocks
                    return found
                if prefix_is_usable and has_usable_reading(fetch.blocks, now):
                    unproven = end + timedelta(days=1)
                    self._resume_on = unproven if unproven <= today else None
                    await self._persist_discovery()
                else:
                    prefix_is_usable = False
                continue
            self._resume_on = unproven if unproven <= start else start
            await self._persist_discovery()
            self._note_http_failure(fetch, today)
            return None
        self._no_opening_on = today
        self._resume_on = None
        await self._persist_discovery()
        _LOGGER.warning(
            "No shared yearly opening for meter %s through %s",
            self._api.meter_id,
            today.isoformat(),
        )
        return None

    def _window_has_today(
        self,
        blocks: list[dict[str, Any]],
        today: date,
        now: datetime,
    ) -> bool:
        latest = select_latest(blocks, yearly_balance_start(today), now)
        if latest is None:
            return False
        return attempt_is_fresh(
            latest.import_reading.local_date,
            latest.export_reading.local_date,
            today,
        )

    def _maybe_close_previous_year(
        self,
        blocks: list[dict[str, Any]],
        now: datetime,
        today: date,
    ) -> None:
        """Publish last year once the 1 January register is in hand.

        That register is the end of 31 December. The new year is stored
        afterwards and is what stays on the sensors.
        """

        previous = self._previous_snapshot
        if previous is None or self._previous_closed:
            return
        if previous.balance_year != today.year - 1:
            return
        year_start = date(today.year, 1, 1)
        found = shared_opening(blocks, year_start, now)
        if found is None or found.import_reading.local_date != year_start:
            return
        closing = build_snapshot(
            Pair(
                import_reading=previous.import_baseline,
                export_reading=previous.export_baseline,
            ),
            found,
            day=date(previous.balance_year, 12, 31),
            decimal_places=self._decimal_places,
        )
        if closing is None:
            _LOGGER.warning(
                "Could not close yearly balance for %s",
                previous.balance_year,
            )
            return
        self._previous_closed = True
        self._closing_snapshot = closing
        self.async_set_updated_data(closing)

    async def _fetch_pair(self, now: datetime, today: date) -> None:
        year_start = yearly_balance_start(today)
        self._opening_blocks = None
        baseline = self._stored_baseline(today)
        fresh_blocks: list[dict[str, Any]] | None = None
        if baseline is None:
            if self._no_opening_on == today:
                return
            baseline = await self._discover_baseline(year_start, today, now)
            if baseline is None:
                return
            fresh_blocks = self._opening_blocks
            self._opening_blocks = None
            self._resume_on = None
            self._no_opening_on = None
            await self._remember(opening_snapshot(baseline, today, self._decimal_places))
        if self._shutdown_requested:
            return
        if fresh_blocks is not None and self._window_has_today(
            fresh_blocks, today, now
        ):
            await self._accept(baseline, fresh_blocks, today, now)
            return
        window_start, window_end = latest_window(today)
        latest_fetch = await self._api.get_register_blocks(window_start, window_end)
        if not _parsed_blocks(latest_fetch):
            self._note_http_failure(latest_fetch, today)
            return
        if latest_fetch.blocks is None:
            return
        self._maybe_close_previous_year(latest_fetch.blocks, now, today)
        await self._accept(baseline, latest_fetch.blocks, today, now)

    def _note_http_failure(self, fetch: RegisterFetch, today: date) -> None:
        if fetch.status == 429:
            self._retry_not_before = retry_not_before(fetch.retry_after, dt_util.utcnow())
            if self._retry_logged_on != today:
                self._retry_logged_on = today
                _LOGGER.warning(
                    "Yearly fetch rate limited for meter %s (status 429, error_code %s)",
                    self._api.meter_id,
                    fetch.error_code,
                )
            return
        if fetch.status == 401:
            self._stop_yearly_schedule()
            raise ConfigEntryAuthFailed(
                f"Moj Elektro token rejected for meter {self._api.meter_id}"
            )
        if fetch.status == 403:
            self._retry_not_before = _next_local_midnight_utc(self._zone, today)
            _LOGGER.error(
                "Yearly fetch forbidden for meter %s (status 403); "
                "retrying after local midnight",
                self._api.meter_id,
            )
            return
        if is_range_error(fetch.error_code):
            _LOGGER.error("Yearly fetch rejected with koda %s", fetch.error_code)
            return
        _LOGGER.warning(
            "Yearly fetch failed for meter %s (status %s, error_code %s)",
            self._api.meter_id,
            fetch.status,
            fetch.error_code,
        )

    async def _accept(
        self,
        baseline: Pair,
        latest_blocks: list[dict[str, Any]],
        today: date,
        now: datetime,
    ) -> None:
        self._warn_duplicates(latest_blocks)
        year_start = yearly_balance_start(today)
        expected = expected_register_date(today)
        latest = select_latest(latest_blocks, year_start, now)
        if latest is None:
            _LOGGER.warning(
                "Yearly latest register missing for meter %s; expected %s",
                self._api.meter_id,
                expected.isoformat(),
            )
            return
        if not attempt_is_fresh(
            latest.import_reading.local_date,
            latest.export_reading.local_date,
            today,
        ):
            _LOGGER.warning(
                "Yearly registers stale for meter %s; have %s and %s, expected %s",
                self._api.meter_id,
                latest.import_reading.local_date.isoformat(),
                latest.export_reading.local_date.isoformat(),
                expected.isoformat(),
            )
            return
        snapshot = build_snapshot(
            baseline,
            latest,
            day=today,
            decimal_places=self._decimal_places,
        )
        if snapshot is None:
            _LOGGER.warning("Yearly register moved backwards for meter %s", self._api.meter_id)
            await self._remember(opening_snapshot(baseline, today, self._decimal_places))
            return
        await self._remember(snapshot)

    async def _remember(self, snapshot: YearlySnapshot) -> None:
        if self._shutdown_requested:
            return
        year = dt_util.now().date().year
        if snapshot.balance_year == year - 1:
            self._previous_snapshot = snapshot
            self._previous_closed = False
            if self._snapshot is not snapshot:
                self._snapshot = None
        elif snapshot.accepted and snapshot.balance_year == year:
            self._previous_snapshot = None
            self._closing_snapshot = None
            self._previous_closed = False
        try:
            await self._store.async_save(self._stored_payload(snapshot))
        except Exception as err:
            _LOGGER.warning("Yearly snapshot could not be stored (%s)", type(err).__name__)
        if self._shutdown_requested:
            return
        if snapshot.balance_year != year:
            _LOGGER.debug("Not showing a yearly snapshot from %s", snapshot.balance_year)
            return
        self._snapshot = snapshot
        _LOGGER.debug(
            "Yearly snapshot accepted on %s (input %s, output %s, balance %s)",
            snapshot.fetched_on.isoformat(),
            snapshot.yearly_input,
            snapshot.yearly_output,
            snapshot.yearly_balance,
        )

    def _stored_payload(self, snapshot: YearlySnapshot | None) -> dict[str, Any]:
        """Snapshot plus the opening-search cursor. Unknown keys are ignored on load."""

        payload: dict[str, Any] = {}
        current = snapshot if snapshot is not None else self._snapshot
        if current is not None:
            payload.update(snapshot_to_dict(current))
        elif self._previous_snapshot is not None:
            payload.update(snapshot_to_dict(self._previous_snapshot))
        if (
            self._previous_snapshot is not None
            and current is not None
            and current.balance_year != self._previous_snapshot.balance_year
        ):
            payload["previous_year"] = snapshot_to_dict(self._previous_snapshot)
        if self._closing_snapshot is not None and not (
            current is not None
            and current.accepted
            and current.balance_year == dt_util.now().date().year
        ):
            payload["closed_year"] = snapshot_to_dict(self._closing_snapshot)
        if self._resume_on is not None:
            payload["discovery_resume_on"] = self._resume_on.isoformat()
        if self._no_opening_on is not None:
            payload["discovery_empty_on"] = self._no_opening_on.isoformat()
        return payload

    async def _persist_discovery(self) -> None:
        """Remember how far the opening search got.

        A failed latest call must not drop it.
        """

        if self._shutdown_requested:
            return
        try:
            await self._store.async_save(self._stored_payload(self._snapshot))
        except Exception as err:
            _LOGGER.warning(
                "Yearly opening search could not be stored (%s)",
                type(err).__name__,
            )

    def _restore_previous_year(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        raw = payload.get("previous_year")
        if isinstance(raw, dict):
            previous = snapshot_from_dict(raw)
            if (
                previous is not None
                and previous.balance_year == dt_util.now().date().year - 1
            ):
                self._previous_snapshot = previous
        closed_raw = payload.get("closed_year")
        if isinstance(closed_raw, dict):
            closed = snapshot_from_dict(closed_raw)
            if (
                closed is not None
                and closed.accepted
                and closed.balance_year == dt_util.now().date().year - 1
            ):
                self._closing_snapshot = closed

    def _restore_discovery(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        today = dt_util.now().date()
        resume = _iso_date(payload.get("discovery_resume_on"))
        if resume is not None and resume.year == today.year:
            self._resume_on = resume
        empty_on = _iso_date(payload.get("discovery_empty_on"))
        if empty_on == today:
            self._no_opening_on = empty_on

    def _stop_yearly_schedule(self) -> None:
        """Drop the fetch slots. The midnight listener stays until reload."""

        if self._auth_stopped:
            return
        self._auth_stopped = True
        for unsub in self._slot_unsubs:
            unsub()
        self._slot_unsubs.clear()

    def _warn_duplicates(self, blocks: list[dict[str, Any]]) -> None:
        dupes = duplicate_reading_types(blocks)
        if dupes:
            _LOGGER.warning(
                "Yearly response repeated reading types: %s",
                ", ".join(dupes),
            )


def yearly_object_id(meter_id: str, key: str) -> str:
    """Object id scoped to the meter, so a second meter does not share it."""

    slug = "_".join(
        part
        for part in "".join(
            char.lower() if char.isalnum() else "_" for char in meter_id
        ).split("_")
        if part
    )
    return f"{DOMAIN}_{slug}_{key}"


def _parsed_blocks(fetch: RegisterFetch) -> bool:
    return fetch.status == 200 and isinstance(fetch.blocks, list)


def _payload_has_discovery(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    return "discovery_resume_on" in payload or "discovery_empty_on" in payload


def _iso_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _next_local_midnight_utc(zone: tzinfo | None, today: date) -> datetime:
    """UTC instant of the next local midnight after ``today``."""

    local_zone = zone if zone is not None else timezone.utc
    midnight = datetime.combine(today + timedelta(days=1), time.min, tzinfo=local_zone)
    return dt_util.as_utc(midnight)


class MojElektroYearlySensor(CoordinatorEntity[YearlyCoordinator], SensorEntity):
    """Year-to-date import, export, and balance. Not a MojElektroSensor and has no state()."""

    _attr_has_entity_name = False

    def __init__(
        self,
        coordinator: YearlyCoordinator,
        meter_id: str,
        description: SensorEntityDescription,
        decimal_places: int,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self.meter_id = meter_id
        self._sw_version = sw_version
        key = description.key
        self._attr_unique_id = f"{meter_id}:{key}"
        self._attr_suggested_object_id = yearly_object_id(meter_id, key)
        self.entity_id = f"sensor.{self._attr_suggested_object_id}"
        self._attr_icon = description.icon
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_suggested_display_precision = decimal_places
        # Year-to-date readings, not an energy-dashboard series.
        self._attr_state_class = None

    @property
    def suggested_object_id(self) -> str | None:
        return self._attr_suggested_object_id

    @property
    def device_info(self) -> dict[str, Any]:  # type: ignore[override]
        """Match the legacy device. Model is the meter id string."""

        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, self.meter_id)},
            "name": "Moj Elektro",
            "manufacturer": "Moj Elektro",
            "model": self.meter_id,
            "entry_type": DeviceEntryType.SERVICE,
        }
        if self._sw_version is not None:
            info["sw_version"] = self._sw_version
        return info

    @property
    def available(self) -> bool:
        """Keep the last accepted total visible when a later fetch fails auth."""

        return self._shown_snapshot() is not None

    @property
    def native_value(self) -> float | None:
        snapshot = self._shown_snapshot()
        if snapshot is None:
            return None
        return float(snapshot.value_for(self.entity_description.key))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.available:
            return None
        snapshot = self._shown_snapshot()
        if snapshot is None:
            return None
        register_date = snapshot.register_date_for(self.entity_description.key)
        return {
            "register_date": register_date.isoformat(),
            "baseline_date": snapshot.baseline_date.isoformat(),
            "balance_year": snapshot.balance_year,
            "fetched_on": snapshot.fetched_on.isoformat(),
            "stale": is_stale(register_date, dt_util.now().date()),
        }

    def _shown_snapshot(self) -> YearlySnapshot | None:
        snapshot = self.coordinator.data
        if not isinstance(snapshot, YearlySnapshot) or not snapshot.accepted:
            return None
        year = dt_util.now().date().year
        if snapshot.balance_year == year or snapshot.balance_year == year - 1:
            return snapshot
        return None


def build_yearly_entities(
    coordinator: YearlyCoordinator,
    meter_id: str,
    decimal_places: int,
    sw_version: str | None,
) -> list[MojElektroYearlySensor]:
    """Three entities, even when neither coordinator has data yet."""

    return [
        MojElektroYearlySensor(
            coordinator,
            meter_id,
            description,
            decimal_places,
            sw_version,
        )
        for description in _YEARLY_DESCRIPTIONS
    ]


def _register_yearly_listeners(
    hass: HomeAssistant,
    entry: ConfigEntry,
    yearly: YearlyCoordinator,
) -> None:
    def _run_slot(_now: datetime) -> None:
        entry.async_create_background_task(
            hass,
            yearly.async_run_fetch(),
            "mojelektro yearly fetch",
        )

    slot_unsub = async_track_time_change(
        hass,
        _run_slot,
        hour=list(YEARLY_FETCH_HOURS),
        minute=YEARLY_FETCH_MINUTE,
        second=0,
    )
    midnight_unsub = async_track_time_change(
        hass,
        yearly.async_on_local_midnight,
        hour=0,
        minute=0,
        second=0,
    )
    yearly._slot_unsubs = [slot_unsub]
    entry.async_on_unload(slot_unsub)
    entry.async_on_unload(midnight_unsub)
    def _start_fetch() -> None:
        entry.async_create_background_task(
            hass,
            yearly.async_run_fetch(),
            "mojelektro yearly fetch",
        )

    if hass.is_running:
        _start_fetch()
    else:

        def _fetch_when_started(_event: Event) -> None:
            _start_fetch()

        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _fetch_when_started)
        )
