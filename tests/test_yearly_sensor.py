"""Yearly entity tests. Importing the platform does not start Home Assistant."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from dataclasses import replace

import pytest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.util import dt as dt_util

from custom_components.mojelektro import (
    async_setup_entry as async_setup_domain_entry,
    configured_entries,
    meter_already_configured,
    other_entry_owns_meter,
)
from custom_components.mojelektro.const import (
    DOMAIN,
    YEARLY_READING_TYPE_EXPORT,
    YEARLY_READING_TYPE_IMPORT,
)
from custom_components.mojelektro.sensor import (
    MojElektroSensor,
    MojElektroYearlySensor,
    YearlyCoordinator,
    _register_yearly_listeners,
    async_setup_entry as async_setup_sensors,
    build_yearly_entities,
)
from custom_components.mojelektro.yearly import (
    Reading,
    RegisterFetch,
    Pair,
    YearlySnapshot,
    build_meter_readings_url,
    expected_register_date,
    is_stale,
    opening_snapshot,
    register_windows,
    select_baseline,
    snapshot_to_dict,
)

UTC = timezone.utc


@contextmanager
def _frozen(moment: datetime):
    """Pin the Home Assistant clock so a 2026 fixture does not follow the host year."""

    with (
        patch(
            "custom_components.mojelektro.sensor.dt_util.now",
            return_value=moment,
        ),
        patch(
            "custom_components.mojelektro.sensor.dt_util.utcnow",
            return_value=moment,
        ),
    ):
        yield


class _Coordinator:
    def __init__(self, data, success=True):
        self.data = data
        self.last_update_success = success


def _reading(raw: str, civil: date) -> Reading:
    stamp = datetime(civil.year, civil.month, civil.day, 0, 0, 15, tzinfo=UTC)
    return Reading(value=Decimal(raw), timestamp=stamp, local_date=civil, raw=raw)


def _snapshot(
    balance: str = "1.0",
    imported: str = "1.0",
    exported: str = "1.0",
    import_day: date | None = None,
    export_day: date | None = None,
) -> YearlySnapshot:
    today = dt_util.now().date()
    expected = expected_register_date(today)
    import_day = expected if import_day is None else import_day
    export_day = expected if export_day is None else export_day
    baseline = _reading("1", date(today.year, 1, 1))
    return YearlySnapshot(
        balance_year=today.year,
        baseline_date=date(today.year, 1, 1),
        fetched_on=today,
        decimal_places=3,
        import_baseline=baseline,
        import_latest=_reading("8", import_day),
        export_baseline=baseline,
        export_latest=_reading("3", export_day),
        yearly_input=Decimal(imported),
        yearly_output=Decimal(exported),
        yearly_balance=Decimal(balance),
    )


def test_entities_are_registered_without_coordinator_data() -> None:
    coordinator = _Coordinator(None)
    entities = build_yearly_entities(coordinator, "12-345", 3, "0.2.7")
    assert len(entities) == 3
    assert all(isinstance(entity, MojElektroYearlySensor) for entity in entities)
    assert all(not isinstance(entity, MojElektroSensor) for entity in entities)
    assert "state" not in MojElektroYearlySensor.__dict__
    by_id = {entity.entity_id: entity for entity in entities}
    assert set(by_id) == {
        "sensor.mojelektro_12_345_yearly_input",
        "sensor.mojelektro_12_345_yearly_output",
        "sensor.mojelektro_12_345_yearly_balance",
    }
    balance = by_id["sensor.mojelektro_12_345_yearly_balance"]
    assert balance.unique_id == "12-345:yearly_balance"
    assert "sensor." not in balance.unique_id
    assert balance.name == "Moj Elektro yearly balance"
    assert balance.device_class is SensorDeviceClass.ENERGY
    assert balance.state_class is None
    assert balance.state_class is not SensorStateClass.TOTAL
    assert balance.state_class is not SensorStateClass.TOTAL_INCREASING
    assert balance.state_class is not SensorStateClass.MEASUREMENT
    assert balance.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert "_attr_unit_of_measurement" not in balance.__dict__
    assert balance.suggested_display_precision == 3
    assert balance.icon == "mdi:scale-balance"
    assert balance._attr_has_entity_name is False
    imported = by_id["sensor.mojelektro_12_345_yearly_input"]
    exported = by_id["sensor.mojelektro_12_345_yearly_output"]
    assert imported.state_class is None
    assert exported.state_class is None
    assert imported.last_reset is None
    assert exported.last_reset is None
    assert balance.last_reset is None
    assert imported.device_class is SensorDeviceClass.ENERGY
    assert imported.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert imported.unique_id == "12-345:yearly_input"
    assert exported.unique_id == "12-345:yearly_output"


def test_missing_snapshot_is_unavailable_without_attributes() -> None:
    entity = build_yearly_entities(_Coordinator(None), "12-345", 2, None)[0]
    assert entity.available is False
    assert entity.native_value is None
    assert entity.extra_state_attributes is None


def test_real_zero_is_available_float_and_negative_balance_is_kept() -> None:
    zeros = _snapshot(balance="0.0", imported="0.0", exported="0.0")
    entities = build_yearly_entities(_Coordinator(zeros), "9-1", 1, "0.2.7")
    for entity in entities:
        assert entity.available is True
        assert entity.native_value == 0.0
        assert isinstance(entity.native_value, float)
        assert entity.native_value != "0.0"
    by_id = {entity.entity_id: entity for entity in entities}
    assert by_id["sensor.mojelektro_9_1_yearly_input"].last_reset is None
    assert by_id["sensor.mojelektro_9_1_yearly_output"].last_reset is None
    assert by_id["sensor.mojelektro_9_1_yearly_balance"].state_class is None
    negative = _snapshot(balance="-2.0")
    balance = [
        entity
        for entity in build_yearly_entities(_Coordinator(negative), "9-1", 1, "0.2.7")
        if entity.entity_id.endswith("yearly_balance")
    ][0]
    assert balance.available is True
    assert balance.native_value == -2.0
    assert isinstance(balance.native_value, float)


def test_attributes_are_only_the_locked_set() -> None:
    today = dt_util.now().date()
    expected = expected_register_date(today)
    snapshot = _snapshot(import_day=expected, export_day=expected - timedelta(days=1))
    entities = {
        entity.entity_id: entity
        for entity in build_yearly_entities(_Coordinator(snapshot), "9-1", 4, "0.2.7")
    }
    balance = entities["sensor.mojelektro_9_1_yearly_balance"]
    attrs = balance.extra_state_attributes
    assert set(attrs) == {
        "register_date",
        "baseline_date",
        "balance_year",
        "fetched_on",
        "stale",
    }
    assert attrs["register_date"] == (expected - timedelta(days=1)).isoformat()
    assert attrs["baseline_date"] == date(today.year, 1, 1).isoformat()
    assert attrs["balance_year"] == today.year
    assert attrs["fetched_on"] == today.isoformat()
    assert attrs["stale"] is is_stale(expected - timedelta(days=1), today)
    assert attrs["stale"] is True
    fresh = entities["sensor.mojelektro_9_1_yearly_input"].extra_state_attributes
    assert fresh["register_date"] == expected.isoformat()
    assert fresh["stale"] is False
    output = entities["sensor.mojelektro_9_1_yearly_output"].extra_state_attributes
    assert output["register_date"] == (expected - timedelta(days=1)).isoformat()
    assert output["stale"] is True


def test_completed_previous_year_stays_visible() -> None:
    snapshot = _snapshot()
    hidden = YearlySnapshot(
        balance_year=snapshot.balance_year - 1,
        baseline_date=snapshot.baseline_date,
        fetched_on=snapshot.fetched_on,
        decimal_places=snapshot.decimal_places,
        import_baseline=snapshot.import_baseline,
        import_latest=snapshot.import_latest,
        export_baseline=snapshot.export_baseline,
        export_latest=snapshot.export_latest,
        yearly_input=snapshot.yearly_input,
        yearly_output=snapshot.yearly_output,
        yearly_balance=snapshot.yearly_balance,
    )
    entity = build_yearly_entities(_Coordinator(hidden), "9-1", 1, "0.2.7")[0]
    assert entity.available is True
    assert entity.native_value == float(hidden.yearly_input)


def _previous_year_snapshot() -> YearlySnapshot:
    return YearlySnapshot(
        balance_year=2025,
        baseline_date=date(2025, 1, 1),
        fetched_on=date(2025, 12, 31),
        decimal_places=0,
        import_baseline=_reading("100", date(2025, 1, 1)),
        import_latest=_reading("108", date(2025, 12, 31)),
        export_baseline=_reading("40", date(2025, 1, 1)),
        export_latest=_reading("44", date(2025, 12, 31)),
        yearly_input=Decimal("8"),
        yearly_output=Decimal("4"),
        yearly_balance=Decimal("4"),
        accepted=True,
    )


def test_january_publishes_the_completed_year_before_zero() -> None:
    coordinator = _coordinator()
    coordinator._previous_snapshot = _previous_year_snapshot()
    published: list[YearlySnapshot] = []
    saved: list[dict] = []

    def push(data: YearlySnapshot) -> None:
        published.append(data)

    async def save(payload: dict) -> None:
        saved.append(dict(payload))

    coordinator.async_set_updated_data = push
    coordinator._store.async_save = save
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        return RegisterFetch(
            status=200,
            blocks=[
                _register(
                    YEARLY_READING_TYPE_IMPORT,
                    "2026-01-01T00:00:15+01:00",
                    "110",
                ),
                _register(
                    YEARLY_READING_TYPE_EXPORT,
                    "2026-01-01T00:00:15+01:00",
                    "45",
                ),
            ],
        )

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> None:
        await coordinator._fetch_pair(
            datetime(2026, 1, 1, 7, tzinfo=UTC),
            date(2026, 1, 1),
        )

    with _frozen(datetime(2026, 1, 1, 7, tzinfo=UTC)):
        asyncio.run(run())
    assert len(calls) == 1
    assert published[0].balance_year == 2025
    assert published[0].yearly_input == Decimal("10")
    assert published[0].yearly_output == Decimal("5")
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.balance_year == 2026
    assert coordinator._snapshot.accepted is True
    assert coordinator._snapshot.yearly_input == Decimal("0")
    assert coordinator._previous_snapshot is None
    assert saved[-1]["balance_year"] == 2026
    assert "previous_year" not in saved[-1]


def test_failed_new_year_window_keeps_the_previous_opening() -> None:
    coordinator = _coordinator()
    previous = _previous_year_snapshot()
    coordinator._previous_snapshot = previous
    saved: list[dict] = []

    async def save(payload: dict) -> None:
        saved.append(dict(payload))

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._store.async_save = save
    coordinator._api.get_register_blocks = get_blocks

    async def run() -> None:
        await coordinator._fetch_pair(
            datetime(2026, 1, 1, 7, tzinfo=UTC),
            date(2026, 1, 1),
        )

    with _frozen(datetime(2026, 1, 1, 7, tzinfo=UTC)):
        asyncio.run(run())
    assert saved[-1]["balance_year"] == 2025
    assert coordinator._previous_snapshot is previous
    assert coordinator._snapshot is None


def test_stale_follow_up_keeps_the_completed_year_visible() -> None:
    coordinator = _coordinator()
    previous = _previous_year_snapshot()
    coordinator._previous_snapshot = previous
    saved: list[dict] = []

    async def save(payload: dict) -> None:
        saved.append(dict(payload))

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        if (start, end) == (date(2026, 1, 1), date(2026, 1, 2)):
            return RegisterFetch(
                status=200,
                blocks=[
                    _register(
                        YEARLY_READING_TYPE_IMPORT,
                        "2026-01-01T00:00:15+01:00",
                        "110",
                    ),
                    _register(
                        YEARLY_READING_TYPE_EXPORT,
                        "2026-01-01T00:00:15+01:00",
                        "45",
                    ),
                ],
            )
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._store.async_save = save
    coordinator._api.get_register_blocks = get_blocks

    async def run() -> None:
        await coordinator._fetch_pair(
            datetime(2026, 1, 2, 11, tzinfo=UTC),
            date(2026, 1, 2),
        )

    moment = datetime(2026, 1, 2, 11, tzinfo=UTC)
    with _frozen(moment):
        asyncio.run(run())
        shown = coordinator._result_snapshot()
        assert shown is not None
        assert shown.balance_year == 2025
        assert shown.accepted is True
        assert shown.yearly_input == Decimal("10")
        assert coordinator._snapshot is not None
        assert coordinator._snapshot.accepted is False
        assert coordinator._previous_snapshot is previous
        assert saved[-1]["balance_year"] == 2026
        assert saved[-1]["previous_year"]["balance_year"] == 2025
        assert saved[-1]["closed_year"]["balance_year"] == 2025
        visible = build_yearly_entities(_Coordinator(shown), "1-2", 0, "0.2.6")[0]
        assert visible.available is True
        assert visible.native_value == 10.0


def test_opening_window_that_includes_today_is_not_fetched_again() -> None:
    coordinator = _coordinator()
    calls: list[str] = []
    today = date(2026, 1, 20)

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        return RegisterFetch(
            status=200,
            blocks=[
                {
                    "readingType": YEARLY_READING_TYPE_IMPORT,
                    "intervalReadings": [
                        {"timestamp": "2026-01-01T00:00:15+01:00", "value": "10"},
                        {"timestamp": "2026-01-20T00:00:15+01:00", "value": "16"},
                    ],
                },
                {
                    "readingType": YEARLY_READING_TYPE_EXPORT,
                    "intervalReadings": [
                        {"timestamp": "2026-01-01T00:00:15+01:00", "value": "4"},
                        {"timestamp": "2026-01-20T00:00:15+01:00", "value": "7"},
                    ],
                },
            ],
        )

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> None:
        await coordinator._fetch_pair(datetime(2026, 1, 20, 11, tzinfo=UTC), today)

    with _frozen(datetime(2026, 1, 20, 11, tzinfo=UTC)):
        asyncio.run(run())
    assert len(calls) == 1
    assert "startTime=2026-01-01" in calls[0]
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.accepted is True
    assert coordinator._snapshot.baseline_date == date(2026, 1, 1)
    assert coordinator._snapshot.yearly_input == Decimal("6")
    assert coordinator._snapshot.yearly_output == Decimal("3")


def test_device_info_matches_legacy_shape_and_omits_failed_version() -> None:
    present = build_yearly_entities(_Coordinator(None), "12-345", 2, "0.2.7")[0]
    info = present.device_info
    assert info["identifiers"] == {(DOMAIN, "12-345")}
    assert info["name"] == "Moj Elektro"
    assert info["manufacturer"] == "Moj Elektro"
    assert info["model"] == "12-345"
    assert isinstance(info["model"], str)
    assert info["entry_type"] is DeviceEntryType.SERVICE
    assert info["sw_version"] == "0.2.7"
    missing = build_yearly_entities(_Coordinator(None), "12-345", 2, None)[0]
    assert "sw_version" not in missing.device_info


def _coordinator() -> YearlyCoordinator:
    coordinator = YearlyCoordinator.__new__(YearlyCoordinator)
    coordinator._shutdown_requested = False
    coordinator._auth_stopped = False
    coordinator._slot_unsubs = []
    coordinator._snapshot = None
    coordinator._previous_snapshot = None
    coordinator._closing_snapshot = None
    coordinator._previous_closed = False
    coordinator._opening_blocks = None
    coordinator._retry_not_before = None
    coordinator._retry_logged_on = None
    coordinator._resume_on = None
    coordinator._no_opening_on = None
    coordinator._zone = UTC
    coordinator._lock = asyncio.Lock()
    coordinator._decimal_places = 0
    coordinator._entry = MagicMock()
    coordinator._entry.pref_disable_polling = False
    coordinator.hass = object()
    coordinator._api = MagicMock(meter_id="1-2")
    coordinator._store = MagicMock()
    coordinator._store.async_save = AsyncMock()
    coordinator.async_set_updated_data = MagicMock()
    coordinator._listeners = {}
    return coordinator


def _register(reading_type: str, stamp: str, value: str) -> dict:
    return {
        "readingType": reading_type,
        "intervalReadings": [{"timestamp": stamp, "value": value}],
    }


def test_opening_is_kept_when_the_latest_call_is_rate_limited() -> None:
    coordinator = _coordinator()
    coordinator._decimal_places = 0
    coordinator._store.async_save = AsyncMock()
    coordinator.async_set_updated_data = MagicMock()
    calls: list[tuple[date, date]] = []
    opening = "2026-01-01T00:00:15+01:00"
    today = date(2026, 6, 15)
    now = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append((start, end))
        if start == date(2026, 1, 1):
            return RegisterFetch(
                status=200,
                blocks=[
                    _register(YEARLY_READING_TYPE_IMPORT, opening, "10"),
                    _register(YEARLY_READING_TYPE_EXPORT, opening, "4"),
                ],
            )
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> list[tuple[date, date]]:
        await coordinator._fetch_pair(now, today)
        first = list(calls)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return first

    with _frozen(now):
        first = asyncio.run(run())
    assert any(start == date(2026, 1, 1) for start, _end in first)
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.accepted is False
    assert calls
    assert all(start != date(2026, 1, 1) for start, _end in calls)


def test_second_fetch_after_401_does_not_call_the_api() -> None:
    coordinator = _coordinator()
    coordinator._zone = UTC
    coordinator._lock = asyncio.Lock()
    unsub = MagicMock()
    coordinator._slot_unsubs = [unsub]
    calls: list[tuple[date, date]] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append((start, end))
        return RegisterFetch(status=401, blocks=None)

    coordinator._api.get_register_blocks = get_blocks
    noon = datetime(2026, 6, 15, 12, tzinfo=UTC)

    async def run() -> None:
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._fetch_locked()
        await coordinator._fetch_locked()

    with (
        patch("custom_components.mojelektro.sensor.dt_util.now", return_value=noon),
        patch("custom_components.mojelektro.sensor.dt_util.utcnow", return_value=noon),
    ):
        asyncio.run(run())
    assert len(calls) == 1
    unsub.assert_called_once()


def test_auth_failure_keeps_the_last_total_available() -> None:
    api = MagicMock()
    api.decimal = 1
    api.meter_id = "1-2"
    entry = MagicMock()
    entry.pref_disable_polling = False
    coordinator = YearlyCoordinator(
        MagicMock(),
        logging.getLogger("mojelektro-test"),
        api,
        entry,
        MagicMock(),
        UTC,
    )
    stored = _snapshot()
    coordinator._snapshot = stored
    coordinator.data = stored
    coordinator.last_update_success = True
    coordinator._zone = UTC

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        return RegisterFetch(status=401, blocks=None)

    coordinator._api.get_register_blocks = get_blocks
    entity = build_yearly_entities(coordinator, "1-2", 1, None)[0]
    noon = datetime(2026, 6, 15, 12, tzinfo=UTC)

    async def run() -> None:
        await coordinator.async_refresh()

    with (
        patch("custom_components.mojelektro.sensor.dt_util.now", return_value=noon),
        patch("custom_components.mojelektro.sensor.dt_util.utcnow", return_value=noon),
    ):
        asyncio.run(run())
    assert coordinator.last_update_success is False
    assert entity.available is True
    assert entity.native_value == float(stored.yearly_input)


def test_unauthorized_raises_for_the_meter() -> None:
    coordinator = _coordinator()
    with pytest.raises(ConfigEntryAuthFailed, match="1-2"):
        coordinator._note_http_failure(RegisterFetch(status=401, blocks=None), date(2026, 6, 15))
    assert coordinator._auth_stopped is True
    forbidden = _coordinator()
    forbidden._note_http_failure(RegisterFetch(status=403, blocks=None), date(2026, 6, 15))
    assert forbidden._auth_stopped is False
    assert forbidden._retry_not_before == datetime(2026, 6, 16, tzinfo=UTC)


def test_forbidden_does_not_call_again_the_same_day() -> None:
    coordinator = _coordinator()
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        return RegisterFetch(status=403, blocks=None)

    coordinator._api.get_register_blocks = get_blocks
    noon = datetime(2026, 6, 15, 12, tzinfo=UTC)

    async def run() -> None:
        await coordinator._fetch_locked()
        await coordinator._fetch_locked()

    with (
        patch("custom_components.mojelektro.sensor.dt_util.now", return_value=noon),
        patch("custom_components.mojelektro.sensor.dt_util.utcnow", return_value=noon),
    ):
        asyncio.run(run())
    window = register_windows(date(2026, 1, 1), noon.date())[0]
    assert calls == [build_meter_readings_url("1-2", window[0], window[1])]
    assert coordinator._auth_stopped is False
    assert coordinator._retry_not_before == datetime(2026, 6, 16, tzinfo=UTC)


def _opening_blocks(stamp: str) -> list[dict]:
    return [
        _register(YEARLY_READING_TYPE_IMPORT, stamp, "10"),
        _register(YEARLY_READING_TYPE_EXPORT, stamp, "4"),
    ]


def test_opening_search_uses_a_second_window() -> None:
    coordinator = _coordinator()
    today = date(2026, 2, 6)
    now = datetime(2026, 2, 6, 11, 0, tzinfo=UTC)
    windows = register_windows(date(2026, 1, 1), today)
    assert len(windows) == 2
    first, second = windows
    stamp = "2026-02-06T00:00:15+01:00"
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if (start, end) == first:
            return RegisterFetch(status=200, blocks=[])
        return RegisterFetch(status=200, blocks=_opening_blocks(stamp))

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> None:
        await coordinator._fetch_pair(now, today)

    with _frozen(now):
        asyncio.run(run())
    assert f"startTime={first[0].isoformat()}" in calls[0]
    assert f"startTime={second[0].isoformat()}" in calls[1]
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.baseline_date == today
    assert coordinator._resume_on is None


def test_opening_search_resumes_after_a_rate_limit(caplog) -> None:
    coordinator = _coordinator()
    today = date(2026, 2, 6)
    now = datetime(2026, 2, 6, 11, 0, tzinfo=UTC)
    windows = register_windows(date(2026, 1, 1), today)
    first, second = windows
    calls: list[str] = []
    saved: list[dict] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if (start, end) == first:
            return RegisterFetch(status=200, blocks=[])
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    async def save(payload: dict) -> None:
        saved.append(dict(payload))

    coordinator._api.get_register_blocks = get_blocks
    coordinator._store.async_save = save

    async def run() -> list[list[str]]:
        await coordinator._fetch_pair(now, today)
        first_attempt = list(calls)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return [first_attempt, list(calls)]

    with _frozen(now):
        attempts = asyncio.run(run())
    assert f"startTime={first[0].isoformat()}" in attempts[0][0]
    assert f"startTime={second[0].isoformat()}" in attempts[0][1]
    assert f"startTime={first[0].isoformat()}" in attempts[1][0]
    assert saved[-1]["discovery_resume_on"] == first[0].isoformat()

    restored = _coordinator()

    async def load() -> dict:
        return dict(saved[-1])

    restored._store.async_load = load

    async def reload() -> None:
        await restored.async_load_snapshot()

    with patch("custom_components.mojelektro.sensor.dt_util.now", return_value=now):
        asyncio.run(reload())
    assert restored._resume_on == first[0]


def test_samples_without_a_pair_stay_behind_a_later_failure() -> None:
    coordinator = _coordinator()
    today = date(2026, 2, 6)
    now = datetime(2026, 2, 6, 11, 0, tzinfo=UTC)
    windows = register_windows(date(2026, 1, 1), today)
    first, second = windows
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if (start, end) == first:
            return RegisterFetch(
                status=200,
                blocks=[
                    _register(
                        YEARLY_READING_TYPE_IMPORT,
                        "2026-01-01T00:00:15+01:00",
                        "10",
                    ),
                    _register(
                        YEARLY_READING_TYPE_EXPORT,
                        "2026-01-02T00:00:15+01:00",
                        "4",
                    ),
                ],
            )
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> list[list[str]]:
        await coordinator._fetch_pair(now, today)
        first_attempt = list(calls)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return [first_attempt, list(calls)]

    with _frozen(now):
        attempts = asyncio.run(run())
    assert f"startTime={second[0].isoformat()}" in attempts[1][0]
    assert all("startTime=2026-01-01" not in url for url in attempts[1])
    assert coordinator._resume_on == second[0]


def test_empty_window_is_not_skipped_by_a_later_reading() -> None:
    coordinator = _coordinator()
    today = date(2026, 3, 20)
    now = datetime(2026, 3, 20, 11, tzinfo=UTC)
    first, second, third = register_windows(date(2026, 1, 1), today)
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if (start, end) == first:
            return RegisterFetch(status=200, blocks=[])
        if (start, end) == second:
            return RegisterFetch(
                status=200,
                blocks=[
                    _register(
                        YEARLY_READING_TYPE_IMPORT,
                        "2026-02-10T00:00:15+01:00",
                        "10",
                    ),
                    _register(
                        YEARLY_READING_TYPE_EXPORT,
                        "2026-02-11T00:00:15+01:00",
                        "4",
                    ),
                ],
            )
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> list[str]:
        await coordinator._fetch_pair(now, today)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return list(calls)

    with _frozen(now):
        follow_up = asyncio.run(run())
    assert f"startTime={first[0].isoformat()}" in follow_up[0]
    assert coordinator._resume_on == first[0]
    assert third[0] != first[0]


def test_usable_prefix_resumes_at_the_failed_window() -> None:
    coordinator = _coordinator()
    today = date(2026, 3, 20)
    now = datetime(2026, 3, 20, 11, tzinfo=UTC)
    first, second, third = register_windows(date(2026, 1, 1), today)
    calls: list[str] = []

    def unpaired(day: str) -> list[dict]:
        return [
            _register(YEARLY_READING_TYPE_IMPORT, f"{day}T00:00:15+01:00", "10"),
            _register(
                YEARLY_READING_TYPE_EXPORT,
                "2026-02-11T00:00:15+01:00",
                "4",
            ),
        ]

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if (start, end) == first:
            return RegisterFetch(status=200, blocks=unpaired("2026-01-05"))
        if (start, end) == second:
            return RegisterFetch(status=200, blocks=unpaired("2026-02-10"))
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> list[str]:
        await coordinator._fetch_pair(now, today)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return list(calls)

    with _frozen(now):
        follow_up = asyncio.run(run())
    assert f"startTime={third[0].isoformat()}" in follow_up[0]
    assert all("startTime=2026-01-01" not in url for url in follow_up)
    assert coordinator._resume_on == third[0]


def test_rejected_samples_do_not_skip_the_window() -> None:
    coordinator = _coordinator()
    today = date(2026, 2, 6)
    now = datetime(2026, 2, 6, 11, 0, tzinfo=UTC)
    windows = register_windows(date(2026, 1, 1), today)
    first, _second = windows
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if (start, end) == first:
            flagged = {
                "timestamp": "2026-01-01T00:00:15+01:00",
                "readingQualities": [{"quality": "1.4.2"}],
            }
            return RegisterFetch(
                status=200,
                blocks=[
                    {
                        "readingType": YEARLY_READING_TYPE_IMPORT,
                        "intervalReadings": [{**flagged, "value": "10"}],
                    },
                    {
                        "readingType": YEARLY_READING_TYPE_EXPORT,
                        "intervalReadings": [{**flagged, "value": "nope"}],
                    },
                ],
            )
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> list[str]:
        await coordinator._fetch_pair(now, today)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return list(calls)

    with _frozen(now):
        follow_up = asyncio.run(run())
    assert f"startTime={first[0].isoformat()}" in follow_up[0]
    assert coordinator._resume_on == first[0]


def test_remember_after_midnight_keeps_the_previous_year() -> None:
    coordinator = _coordinator()
    finished = _previous_year_snapshot()
    saved: list[dict] = []

    async def save(payload: dict) -> None:
        saved.append(dict(payload))

    coordinator._store.async_save = save
    moment = datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    opening = opening_snapshot(
        Pair(
            import_reading=_reading("110", date(2026, 1, 1)),
            export_reading=_reading("45", date(2026, 1, 1)),
        ),
        date(2026, 1, 1),
        0,
    )

    async def run() -> None:
        await coordinator._remember(finished)
        await coordinator._remember(opening)

    with _frozen(moment):
        asyncio.run(run())
    assert coordinator._snapshot is opening
    assert coordinator._previous_snapshot is finished
    assert saved[0]["balance_year"] == 2025
    assert saved[1]["balance_year"] == 2026
    assert saved[1]["previous_year"]["balance_year"] == 2025


def test_midnight_does_not_replace_a_snapshot_finished_after_midnight() -> None:
    coordinator = _coordinator()
    finished = _previous_year_snapshot()
    older = replace(finished, fetched_on=date(2025, 12, 30), yearly_input=Decimal("1"))
    coordinator._snapshot = older
    moment = datetime(2026, 1, 1, 0, 5, tzinfo=UTC)

    async def run() -> None:
        await coordinator._remember(finished)
        await coordinator.async_on_local_midnight(datetime(2026, 1, 1, tzinfo=UTC))

    with _frozen(moment):
        asyncio.run(run())
    assert coordinator._previous_snapshot is finished
    assert coordinator._snapshot is None


def test_shutdown_stops_the_opening_walk() -> None:
    coordinator = _coordinator()
    today = date(2026, 2, 6)
    now = datetime(2026, 2, 6, 11, tzinfo=UTC)
    calls: list[date] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(start)
        coordinator._shutdown_requested = True
        return RegisterFetch(status=200, blocks=[])

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> None:
        await coordinator._fetch_pair(now, today)

    with _frozen(now):
        asyncio.run(run())
    assert calls == [date(2026, 1, 1)]


def test_year_end_close_runs_again_the_following_year() -> None:
    coordinator = _coordinator()
    coordinator._previous_snapshot = _previous_year_snapshot()
    first_january = datetime(2026, 1, 1, 7, tzinfo=UTC)
    first_blocks = [
        _register(YEARLY_READING_TYPE_IMPORT, "2026-01-01T00:00:15+01:00", "110"),
        _register(YEARLY_READING_TYPE_EXPORT, "2026-01-01T00:00:15+01:00", "45"),
    ]
    with _frozen(first_january):
        coordinator._maybe_close_previous_year(
            first_blocks,
            first_january,
            date(2026, 1, 1),
        )
    assert coordinator._previous_closed is True
    assert coordinator._closing_snapshot is not None
    assert coordinator._closing_snapshot.balance_year == 2025

    accepted_2026 = replace(
        _previous_year_snapshot(),
        balance_year=2026,
        baseline_date=date(2026, 1, 1),
        fetched_on=date(2026, 12, 31),
        import_baseline=_reading("110", date(2026, 1, 1)),
        import_latest=_reading("180", date(2026, 12, 31)),
        export_baseline=_reading("45", date(2026, 1, 1)),
        export_latest=_reading("60", date(2026, 12, 31)),
        yearly_input=Decimal("70"),
        yearly_output=Decimal("15"),
        yearly_balance=Decimal("55"),
    )
    with _frozen(datetime(2026, 6, 15, 11, tzinfo=UTC)):
        asyncio.run(coordinator._remember(accepted_2026))
    assert coordinator._previous_closed is False
    assert coordinator._closing_snapshot is None

    coordinator._previous_closed = True
    coordinator._snapshot = accepted_2026
    new_year = datetime(2027, 1, 1, tzinfo=UTC)
    with _frozen(new_year):
        asyncio.run(coordinator.async_on_local_midnight(new_year))
    assert coordinator._previous_closed is False
    assert coordinator._previous_snapshot is accepted_2026

    second_january = datetime(2027, 1, 1, 7, tzinfo=UTC)
    second_blocks = [
        _register(YEARLY_READING_TYPE_IMPORT, "2027-01-01T00:00:15+01:00", "200"),
        _register(YEARLY_READING_TYPE_EXPORT, "2027-01-01T00:00:15+01:00", "70"),
    ]
    with _frozen(second_january):
        coordinator._maybe_close_previous_year(
            second_blocks,
            second_january,
            date(2027, 1, 1),
        )
    assert coordinator._previous_closed is True
    assert coordinator._closing_snapshot is not None
    assert coordinator._closing_snapshot.balance_year == 2026
    assert coordinator._closing_snapshot.yearly_input == Decimal("90")


def test_midnight_keeps_december_when_january_fetch_fails() -> None:
    coordinator = _coordinator()
    previous = _previous_year_snapshot()
    coordinator._snapshot = previous
    published: list[YearlySnapshot | None] = []
    coordinator.async_set_updated_data = published.append

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        return RegisterFetch(status=429, blocks=None, retry_after="60")

    coordinator._api.get_register_blocks = get_blocks
    moment = datetime(2026, 1, 1, 7, tzinfo=UTC)

    async def run() -> None:
        await coordinator.async_on_local_midnight(datetime(2026, 1, 1, tzinfo=UTC))
        await coordinator._fetch_pair(moment, date(2026, 1, 1))

    with _frozen(moment):
        asyncio.run(run())
        shown = coordinator._result_snapshot()
        entity = build_yearly_entities(_Coordinator(shown), "1-2", 0, None)[0]
        assert entity.available is True
        assert entity.native_value == 8.0
    assert published[0] is not None
    assert published[0].balance_year == 2025
    assert published[0].yearly_input == Decimal("8")
    assert shown is not None
    assert shown.yearly_input == Decimal("8")
    assert coordinator._previous_snapshot is previous


def test_january_reload_shows_the_december_total() -> None:
    coordinator = _coordinator()
    previous = _previous_year_snapshot()

    async def load() -> dict:
        return snapshot_to_dict(previous)

    coordinator._store.async_load = load
    moment = datetime(2026, 1, 1, 8, tzinfo=UTC)
    with _frozen(moment):
        asyncio.run(coordinator.async_load_snapshot())
        shown = coordinator._result_snapshot()
        entity = build_yearly_entities(_Coordinator(shown), "1-2", 0, None)[0]
        assert entity.available is True
        assert entity.native_value == 8.0
    assert coordinator._previous_snapshot is not None
    assert coordinator._previous_snapshot.balance_year == 2025
    assert shown is not None
    assert shown.yearly_input == Decimal("8")
    coordinator.async_set_updated_data.assert_called()


def test_empty_opening_walk_is_not_repeated_the_same_day(caplog) -> None:
    caplog.set_level(logging.WARNING)
    coordinator = _coordinator()
    today = date(2026, 2, 6)
    now = datetime(2026, 2, 6, 11, 0, tzinfo=UTC)
    calls: list[str] = []

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        return RegisterFetch(status=200, blocks=[])

    coordinator._api.get_register_blocks = get_blocks

    async def run() -> int:
        await coordinator._fetch_pair(now, today)
        first = len(calls)
        calls.clear()
        await coordinator._fetch_pair(now, today)
        return first

    with _frozen(now):
        first_count = asyncio.run(run())
    assert first_count == len(register_windows(date(2026, 1, 1), today))
    assert calls == []
    assert coordinator._no_opening_on == today
    assert coordinator._resume_on is None
    assert caplog.text.count("No shared yearly opening") == 1
    assert "1-2" in caplog.text


def test_empty_opening_walk_reads_january_again_the_next_day() -> None:
    coordinator = _coordinator()
    today = date(2026, 1, 1)
    now = datetime(2026, 1, 1, 7, 0, tzinfo=UTC)
    tomorrow = date(2026, 1, 2)
    later = datetime(2026, 1, 2, 7, 0, tzinfo=UTC)
    jan1 = "2026-01-01T00:00:15+01:00"
    jan2 = "2026-01-02T00:00:15+01:00"
    calls: list[str] = []
    saved: list[dict] = []
    published = {"ready": False}

    async def get_blocks(start: date, end: date) -> RegisterFetch:
        calls.append(build_meter_readings_url("1-2", start, end))
        if not published["ready"]:
            return RegisterFetch(status=200, blocks=[])
        return RegisterFetch(
            status=200,
            blocks=[
                {
                    "readingType": YEARLY_READING_TYPE_IMPORT,
                    "intervalReadings": [
                        {"timestamp": jan1, "value": "10"},
                        {"timestamp": jan2, "value": "12"},
                    ],
                },
                {
                    "readingType": YEARLY_READING_TYPE_EXPORT,
                    "intervalReadings": [
                        {"timestamp": jan1, "value": "4"},
                        {"timestamp": jan2, "value": "5"},
                    ],
                },
            ],
        )

    async def save(payload: dict) -> None:
        saved.append(dict(payload))

    coordinator._api.get_register_blocks = get_blocks
    coordinator._store.async_save = save

    async def run() -> list[str]:
        await coordinator._fetch_pair(now, today)
        await coordinator._fetch_pair(now, today)
        published["ready"] = True
        calls.clear()
        await coordinator._fetch_pair(later, tomorrow)
        return list(calls)

    with _frozen(later):
        next_day = asyncio.run(run())
    assert saved[0]["discovery_empty_on"] == today.isoformat()
    assert "discovery_resume_on" not in saved[0]
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.baseline_date == date(2026, 1, 1)
    assert "startTime=2026-01-01" in next_day[0]


def test_disabled_polling_does_not_call_the_api() -> None:
    coordinator = _coordinator()
    coordinator._zone = UTC
    coordinator._entry.pref_disable_polling = True

    async def run() -> None:
        await coordinator._fetch_locked()

    asyncio.run(run())
    coordinator._api.get_register_blocks.assert_not_called()


def test_backwards_register_removes_the_stored_snapshot() -> None:
    coordinator = _coordinator()
    coordinator._snapshot = _snapshot()
    coordinator._decimal_places = 0
    coordinator._store.async_save = AsyncMock()
    coordinator._store.async_remove = AsyncMock()
    coordinator.async_set_updated_data = MagicMock()
    opening = "2026-01-01T00:00:15+01:00"
    current = "2026-06-15T00:00:15+02:00"
    blocks = [
        {
            "readingType": "32.0.4.1.1.2.12.0.0.0.0.0.0.0.0.3.72.0",
            "intervalReadings": [
                {"timestamp": opening, "value": "10"},
                {"timestamp": current, "value": "9"},
            ],
        },
        {
            "readingType": "32.0.4.1.19.2.12.0.0.0.0.0.0.0.0.3.72.0",
            "intervalReadings": [
                {"timestamp": opening, "value": "5"},
                {"timestamp": current, "value": "8"},
            ],
        },
    ]
    now = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)

    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    assert baseline is not None

    async def run() -> None:
        await coordinator._accept(baseline, blocks, date(2026, 6, 15), now)

    with _frozen(now):
        asyncio.run(run())
    assert coordinator._snapshot is not None
    assert coordinator._snapshot.accepted is False
    assert coordinator._snapshot.baseline_date == date(2026, 1, 1)
    coordinator._store.async_remove.assert_not_called()
    coordinator._store.async_save.assert_called()





def test_remember_does_not_save_after_shutdown() -> None:
    coordinator = _coordinator()
    coordinator._shutdown_requested = True

    async def run() -> None:
        await coordinator._remember(_snapshot())

    asyncio.run(run())
    coordinator._store.async_save.assert_not_called()


class _Entry:
    def __init__(
        self,
        entry_id: str,
        unique_id: str | None,
        meter_id: str,
        disabled_by: str | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.unique_id = unique_id
        self.disabled_by = disabled_by
        self.domain = DOMAIN
        self.data = {"meter_id": meter_id}


def test_existing_entry_without_unique_id_still_owns_the_meter() -> None:
    current = _Entry("new", None, "12-345")
    legacy = _Entry("old", None, "12-345")
    other_meter = _Entry("other", None, "9-1")
    assert other_entry_owns_meter(current, [legacy, current]) is True
    assert other_entry_owns_meter(legacy, [legacy, current]) is False
    assert other_entry_owns_meter(current, [other_meter, current]) is False
    claimed = _Entry("old", "12-345", "12-345")
    assert other_entry_owns_meter(current, [claimed]) is True
    disabled = _Entry("disabled", None, "12-345", disabled_by="user")
    assert meter_already_configured([disabled], "12-345") is True
    assert meter_already_configured([other_meter], "12-345") is False
    assert other_entry_owns_meter(current, [disabled, current]) is False
    assert other_entry_owns_meter(disabled, [disabled, current]) is True


def test_setup_ignores_a_disabled_entry_and_the_reshuffled_index() -> None:
    disabled = _Entry("disabled", None, "12-345", disabled_by="user")
    enabled = _Entry("enabled", None, "12-345")
    duplicate = _Entry("duplicate", None, "12-345")
    hass = MagicMock()
    hass.data = {}

    def async_entries(domain: str | None = None) -> list[_Entry]:
        if domain is None:
            return [disabled, enabled, duplicate]
        return [duplicate, enabled, disabled]

    hass.config_entries.async_entries.side_effect = async_entries
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    async def run() -> tuple[bool, bool]:
        with (
            patch(
                "custom_components.mojelektro.migrate_existing_entities_to_device",
                new=AsyncMock(),
            ),
            patch("custom_components.mojelektro.Store", _MemoryStore),
        ):
            enabled_result = await async_setup_domain_entry(hass, enabled)
            duplicate_result = await async_setup_domain_entry(hass, duplicate)
        return enabled_result, duplicate_result

    enabled_result, duplicate_result = asyncio.run(run())
    assert configured_entries(hass) == [disabled, enabled, duplicate]
    hass.config_entries.async_entries.assert_called_with()
    assert enabled_result is True
    assert duplicate_result is False
    hass.config_entries.async_update_entry.assert_called_once_with(
        enabled, unique_id="12-345"
    )


def test_setup_does_not_copy_a_unique_id_a_disabled_entry_holds() -> None:
    disabled = _Entry("disabled", "12-345", "12-345", disabled_by="user")
    enabled = _Entry("enabled", None, "12-345")
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_entries.return_value = [disabled, enabled]
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    async def run() -> bool:
        with patch(
            "custom_components.mojelektro.migrate_existing_entities_to_device",
            new=AsyncMock(),
        ):
            return await async_setup_domain_entry(hass, enabled)

    assert asyncio.run(run()) is True
    hass.config_entries.async_update_entry.assert_not_called()


class _MemoryStore:
    saved: dict[str, dict] = {}

    def __init__(self, hass: object, version: int, key: str) -> None:
        self.key = key

    async def async_load(self) -> dict | None:
        return self.saved.get(self.key)

    async def async_save(self, data: dict) -> None:
        self.saved[self.key] = data


def test_enabling_the_earlier_entry_stops_the_one_already_polling() -> None:
    _MemoryStore.saved = {
        "mojelektro_yearly_later": {"balance_year": 2026, "kept": True},
    }
    earlier = _Entry("earlier", None, "12-345")
    later = _Entry("later", "12-345", "12-345")
    later.state = ConfigEntryState.LOADED
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_entries.return_value = [earlier, later]
    hass.config_entries.async_unload = AsyncMock(return_value=True)
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    async def run() -> bool:
        with (
            patch(
                "custom_components.mojelektro.migrate_existing_entities_to_device",
                new=AsyncMock(),
            ),
            patch("custom_components.mojelektro.Store", _MemoryStore),
        ):
            return await async_setup_domain_entry(hass, earlier)

    assert asyncio.run(run()) is True
    hass.config_entries.async_unload.assert_awaited_once_with("later")
    assert _MemoryStore.saved["mojelektro_yearly_earlier"] == {
        "balance_year": 2026,
        "kept": True,
    }
    hass.config_entries.async_forward_entry_setups.assert_awaited()


def test_setup_stops_when_the_running_duplicate_will_not_unload() -> None:
    earlier = _Entry("earlier", None, "12-345")
    later = _Entry("later", "12-345", "12-345")
    later.state = ConfigEntryState.LOADED
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_entries.return_value = [earlier, later]
    hass.config_entries.async_unload = AsyncMock(return_value=False)
    hass.config_entries.async_forward_entry_setups = AsyncMock()

    async def run() -> bool:
        with patch("custom_components.mojelektro.Store", _MemoryStore):
            return await async_setup_domain_entry(hass, earlier)

    assert asyncio.run(run()) is False
    hass.config_entries.async_forward_entry_setups.assert_not_called()


class _LegacyCoordinator:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.data: dict | None = None
        self.listeners: list = []

    async def async_refresh(self) -> None:
        return None

    def async_add_listener(self, update_callback, context=None):
        self.listeners.append(update_callback)

        def _unsub() -> None:
            if update_callback in self.listeners:
                self.listeners.remove(update_callback)

        return _unsub

    def push(self, data: dict) -> None:
        self.data = data
        for update_callback in list(self.listeners):
            update_callback()


class _YearlyStub:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.data = None

    async def async_load_snapshot(self) -> None:
        return None


def test_failed_first_refresh_adds_legacy_sensors_when_data_arrives() -> None:
    legacy = _LegacyCoordinator()
    added: list[list] = []
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"token": "secret", "meter_id": "12-345", "decimal": 2}
    hass = MagicMock()
    hass.data = {}
    hass.config.time_zone = "Europe/Ljubljana"
    hass.states.async_entity_ids.return_value = []

    async def _job(func, *args):
        return func(*args)

    hass.async_add_executor_job = _job

    async def run() -> None:
        with (
            patch(
                "custom_components.mojelektro.sensor.async_get_clientsession",
                return_value=object(),
            ),
            patch(
                "custom_components.mojelektro.sensor.DataUpdateCoordinator",
                return_value=legacy,
            ),
            patch(
                "custom_components.mojelektro.sensor.YearlyCoordinator",
                _YearlyStub,
            ),
            patch(
                "custom_components.mojelektro.sensor.dt_util.get_time_zone",
                return_value=None,
            ),
        ):
            await async_setup_sensors(hass, entry, added.append)

    asyncio.run(run())
    assert len(added) == 1
    assert added[0]
    assert all(isinstance(entity, MojElektroYearlySensor) for entity in added[0])
    assert not any(isinstance(entity, MojElektroSensor) for entity in added[0])
    assert legacy.listeners
    legacy.push({})
    assert len(added) == 1
    legacy.push({"daily_input": "1.0"})
    assert len(added) == 2
    assert any(isinstance(entity, MojElektroSensor) for entity in added[1])
    assert legacy.listeners == []
    legacy.push({"daily_output": "2.0"})
    assert len(added) == 2


def test_coordinator_constructor_creates_the_lock() -> None:
    api = MagicMock()
    api.decimal = 1
    coordinator = YearlyCoordinator(
        MagicMock(),
        logging.getLogger("mojelektro-test"),
        api,
        MagicMock(),
        MagicMock(),
        UTC,
    )
    assert isinstance(coordinator._lock, asyncio.Lock)


def test_startup_fetch_uses_a_background_task() -> None:
    hass = MagicMock()
    hass.is_running = False
    entry = MagicMock()
    yearly = MagicMock()
    tracked: list = []

    def _track(_hass: object, action: object, **_kwargs: object) -> object:
        tracked.append(action)
        return lambda: None

    with patch(
        "custom_components.mojelektro.sensor.async_track_time_change",
        side_effect=_track,
    ):
        _register_yearly_listeners(hass, entry, yearly)
    entry.async_create_background_task.assert_not_called()
    tracked[0](datetime(2026, 6, 15, 7, tzinfo=UTC))
    entry.async_create_background_task.assert_called_once()
    callback = hass.bus.async_listen_once.call_args[0][1]
    callback(None)
    assert entry.async_create_background_task.call_count == 2
    assert entry.async_create_background_task.call_args.args[0] is hass
    assert entry.async_create_background_task.call_args.args[2] == "mojelektro yearly fetch"
