"""Pure yearly balance calculations.

Civil dates are ``stamp.date()`` in the timestamp's own offset. Naive
timestamps are dropped. This module does not read a clock, the network,
or Home Assistant.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Any

from .const import (
    YEARLY_BALANCE_START_DAY,
    YEARLY_BALANCE_START_MONTH,
    YEARLY_EARLIEST_FETCH_HOUR,
    YEARLY_FETCH_HOURS,
    YEARLY_FETCH_MINUTE,
    YEARLY_FUTURE_SKEW,
    YEARLY_LATEST_WINDOW_DAYS,
    YEARLY_REGISTER_SPAN_DAYS,
    YEARLY_READING_TYPE_EXPORT,
    YEARLY_READING_TYPE_IMPORT,
    YEARLY_RETRY_AFTER_CAP,
    YEARLY_RETRY_AFTER_DEFAULT,
    YEARLY_SENSOR_BALANCE,
    YEARLY_SENSOR_INPUT,
    YEARLY_SENSOR_OUTPUT,
)

_LOGGER = logging.getLogger(__name__)

_REGISTER_VALUE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
_STORED_DECIMAL = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_METER_READINGS_URL = "https://api.informatika.si/mojelektro/v1/meter-readings"


@dataclass(frozen=True)
class Reading:
    """One cumulative register sample."""

    value: Decimal
    timestamp: datetime
    local_date: date  # civil date in the stamp's own offset
    raw: str


@dataclass(frozen=True)
class Pair:
    """Import and export registers selected together."""

    import_reading: Reading
    export_reading: Reading


@dataclass(frozen=True)
class YearlySnapshot:
    """Accepted year-to-date deltas. ``fetched_on`` marks the day done."""

    balance_year: int
    baseline_date: date
    fetched_on: date
    decimal_places: int
    import_baseline: Reading
    import_latest: Reading
    export_baseline: Reading
    export_latest: Reading
    yearly_input: Decimal
    yearly_output: Decimal
    yearly_balance: Decimal
    accepted: bool = True

    def value_for(self, key: str) -> Decimal:
        if key == YEARLY_SENSOR_INPUT:
            return self.yearly_input
        if key == YEARLY_SENSOR_OUTPUT:
            return self.yearly_output
        if key == YEARLY_SENSOR_BALANCE:
            return self.yearly_balance
        raise KeyError(key)

    def register_date_for(self, key: str) -> date:
        if key == YEARLY_SENSOR_INPUT:
            return self.import_latest.local_date
        if key == YEARLY_SENSOR_OUTPUT:
            return self.export_latest.local_date
        if key == YEARLY_SENSOR_BALANCE:
            return min(self.import_latest.local_date, self.export_latest.local_date)
        raise KeyError(key)


@dataclass(frozen=True)
class RegisterFetch:
    """Result of one yearly meter-readings GET."""

    status: int | None
    blocks: list[dict[str, Any]] | None
    error_code: str | None = None
    retry_after: str | None = None


def yearly_balance_start(day: date) -> date:
    return date(day.year, YEARLY_BALANCE_START_MONTH, YEARLY_BALANCE_START_DAY)


def expected_register_date(day: date) -> date:
    """The civil date the latest stamp must have reached.

    A stamp ``D T00:00:15`` is the register at the start of day D. Every
    day, including 2 January, requires that day's stamp. 1 January is the
    opening register and is not treated as a completed later day.
    """

    return day


def latest_window(day: date) -> tuple[date, date]:
    """Inclusive latest bounds. ``(end - start).days`` is 14."""

    return (day - timedelta(days=YEARLY_LATEST_WINDOW_DAYS), day)


def register_windows(start: date, end: date) -> list[tuple[date, date]]:
    """Inclusive windows of at most 35 days, covering ``start`` through ``end``."""

    if end < start:
        return []
    windows: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        window_end = min(cursor + timedelta(days=YEARLY_REGISTER_SPAN_DAYS), end)
        windows.append((cursor, window_end))
        if window_end >= end:
            break
        cursor = window_end + timedelta(days=1)
    return windows


def shared_opening(
    blocks: list[dict[str, Any]],
    year_start: date,
    now: datetime,
) -> Pair | None:
    """Earliest civil date where both registers exist, on that same date."""

    imported = _select_dates(blocks, YEARLY_READING_TYPE_IMPORT, year_start, now)
    exported = _select_dates(blocks, YEARLY_READING_TYPE_EXPORT, year_start, now)
    for day in sorted(set(imported) & set(exported)):
        pair = _pair_on_day(blocks, day, now)
        if pair is not None:
            return pair
    return None


def attempt_is_fresh(import_civil: date, export_civil: date, today: date) -> bool:
    expected = expected_register_date(today)
    return import_civil == expected and export_civil == expected


def is_stale(register_date: date, day: date) -> bool:
    return register_date < expected_register_date(day)


def fetch_window(moment: datetime) -> bool:
    """True only on a scheduled slot (07:00, 11:00, 15:00, 19:00, 23:00)."""

    return (
        moment.hour in YEARLY_FETCH_HOURS
        and moment.minute == YEARLY_FETCH_MINUTE
        and moment.second == 0
    )


def snapshot_accepted_today(snapshot: YearlySnapshot, today: date) -> bool:
    return (
        snapshot.accepted
        and snapshot.fetched_on == today
        and snapshot.balance_year == today.year
        and attempt_is_fresh(
            snapshot.import_latest.local_date,
            snapshot.export_latest.local_date,
            today,
        )
    )


def fetch_allowed(
    now: datetime,
    *,
    snapshot: YearlySnapshot | None,
    retry_until: datetime | None,
    now_utc: datetime,
) -> bool:
    """Hour gate, Retry-After, and accepted-today. Not limited to the slot minute.

    Startup after 23:00 still fetches when today is not accepted. ``now``
    is an aware Home Assistant local time; its ``date()`` is the local day.
    """

    if now.hour < YEARLY_EARLIEST_FETCH_HOUR:
        return False
    if retry_until is not None and now_utc < retry_until:
        return False
    if snapshot is not None and snapshot_accepted_today(snapshot, now.date()):
        return False
    return True


def sample_civil_date(stamp: datetime) -> date | None:
    """Date printed on the stamp. Does not convert into another zone."""

    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        return None
    return stamp.date()


def parse_reading_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = _parse_iso_datetime(text)
    if (
        parsed is None
        or parsed.tzinfo is None
        or parsed.tzinfo.utcoffset(parsed) is None
    ):
        return None
    return parsed


def build_meter_readings_url(meter_id: str, start: date, end: date) -> str:
    """Both ET reading types, with ``=`` already encoded as ``%3D``."""

    return (
        f"{_METER_READINGS_URL}?usagePoint={meter_id}"
        f"&startTime={start.isoformat()}&endTime={end.isoformat()}"
        f"&option=ReadingType%3D{YEARLY_READING_TYPE_IMPORT}"
        f"&option=ReadingType%3D{YEARLY_READING_TYPE_EXPORT}"
    )


def is_range_error(code: str | None) -> bool:
    """True for the live ``E_4_000`` code and the documented ``E.4.000`` form."""

    return code in {"E_4_000", "E.4.000"}


def reading_error_code(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    errors = body.get("errors")
    if not isinstance(errors, list) or not errors:
        return None
    first = errors[0]
    if not isinstance(first, dict):
        return None
    code = first.get("koda")
    if isinstance(code, str):
        return code
    return None


def select_baseline(
    blocks: list[dict[str, Any]],
    year_start: date,
    now: datetime,
) -> Pair | None:
    """Earliest shared in-year civil date. The later sample on that date is kept."""

    return shared_opening(blocks, year_start, now)


def select_latest(
    blocks: list[dict[str, Any]],
    year_start: date,
    now: datetime,
) -> Pair | None:
    """Greatest in-year timestamp inside the skew window. Not the last element.

    Samples are taken across every block of that type. Freshness is
    equality with today's civil date. One missing register rejects both.
    """

    imported = _select_reading(
        blocks,
        YEARLY_READING_TYPE_IMPORT,
        now,
        lambda reading: year_start <= reading.local_date <= now.date(),
        latest=True,
    )
    exported = _select_reading(
        blocks,
        YEARLY_READING_TYPE_EXPORT,
        now,
        lambda reading: year_start <= reading.local_date <= now.date(),
        latest=True,
    )
    if imported is None or exported is None:
        return None
    return Pair(import_reading=imported, export_reading=exported)


def build_snapshot(
    baseline: Pair,
    latest: Pair,
    *,
    day: date,
    decimal_places: int,
) -> YearlySnapshot | None:
    """Quantize each non-negative delta, then quantize input minus output.

    A negative raw delta rejects the attempt. It is not clamped.
    """

    if baseline.import_reading.local_date != baseline.export_reading.local_date:
        return None
    raw_input = latest.import_reading.value - baseline.import_reading.value
    raw_output = latest.export_reading.value - baseline.export_reading.value
    if raw_input < 0 or raw_output < 0:
        return None
    yearly_input = _quantize(raw_input, decimal_places)
    yearly_output = _quantize(raw_output, decimal_places)
    yearly_balance = _quantize(yearly_input - yearly_output, decimal_places)
    return YearlySnapshot(
        balance_year=day.year,
        baseline_date=baseline.import_reading.local_date,
        fetched_on=day,
        decimal_places=decimal_places,
        import_baseline=baseline.import_reading,
        import_latest=latest.import_reading,
        export_baseline=baseline.export_reading,
        export_latest=latest.export_reading,
        yearly_input=yearly_input,
        yearly_output=yearly_output,
        yearly_balance=yearly_balance,
        accepted=True,
    )


def opening_snapshot(pair: Pair, today: date, places: int) -> YearlySnapshot:
    """Stored opening with no accepted year-to-date value yet."""

    zero = Decimal(0)
    return YearlySnapshot(
        balance_year=today.year,
        baseline_date=pair.import_reading.local_date,
        fetched_on=pair.import_reading.local_date,
        decimal_places=places,
        import_baseline=pair.import_reading,
        import_latest=pair.import_reading,
        export_baseline=pair.export_reading,
        export_latest=pair.export_reading,
        yearly_input=zero,
        yearly_output=zero,
        yearly_balance=zero,
        accepted=False,
    )


def retry_not_before(header: str | None, now_utc: datetime) -> datetime:
    """UTC instant when another attempt may run. Cap is 24 hours."""

    default = now_utc + YEARLY_RETRY_AFTER_DEFAULT
    cap = now_utc + YEARLY_RETRY_AFTER_CAP
    if header is None:
        return default
    text = header.strip()
    if not text:
        return default
    delay = _delay_seconds(text)
    if delay is not None:
        if delay < 0:
            return default
        return _cap_deadline(now_utc, delay, cap)
    parsed = _http_date(text)
    if parsed is None:
        return default
    if parsed > cap:
        return cap
    return parsed


def duplicate_reading_types(blocks: list[dict[str, Any]]) -> list[str]:
    counts: dict[str, int] = {}
    order: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        reading_type = block.get("readingType")
        if not isinstance(reading_type, str):
            continue
        if reading_type not in counts:
            order.append(reading_type)
        counts[reading_type] = counts.get(reading_type, 0) + 1
    return [reading_type for reading_type in order if counts[reading_type] > 1]


def snapshot_to_dict(snapshot: YearlySnapshot) -> dict[str, Any]:
    return {
        "balance_year": snapshot.balance_year,
        "baseline_date": snapshot.baseline_date.isoformat(),
        "fetched_on": snapshot.fetched_on.isoformat(),
        "decimal_places": snapshot.decimal_places,
        "import_baseline": _reading_to_dict(snapshot.import_baseline),
        "import_latest": _reading_to_dict(snapshot.import_latest),
        "export_baseline": _reading_to_dict(snapshot.export_baseline),
        "export_latest": _reading_to_dict(snapshot.export_latest),
        "yearly_input": format(snapshot.yearly_input, "f"),
        "yearly_output": format(snapshot.yearly_output, "f"),
        "yearly_balance": format(snapshot.yearly_balance, "f"),
        "accepted": snapshot.accepted,
    }


def snapshot_from_dict(payload: object) -> YearlySnapshot | None:
    """Restore a snapshot. Civil dates are rederived with ``sample_civil_date``."""

    if not isinstance(payload, dict):
        return None
    year = payload.get("balance_year")
    places = payload.get("decimal_places")
    if isinstance(year, bool) or not isinstance(year, int):
        return None
    if isinstance(places, bool) or not isinstance(places, int) or places < 0:
        return None
    baseline_date = _date_from(payload.get("baseline_date"))
    fetched_on = _date_from(payload.get("fetched_on"))
    if baseline_date is None or fetched_on is None:
        return None
    import_baseline = _reading_from_dict(payload.get("import_baseline"))
    import_latest = _reading_from_dict(payload.get("import_latest"))
    export_baseline = _reading_from_dict(payload.get("export_baseline"))
    export_latest = _reading_from_dict(payload.get("export_latest"))
    yearly_input = _decimal_from_storage(payload.get("yearly_input"))
    yearly_output = _decimal_from_storage(payload.get("yearly_output"))
    yearly_balance = _decimal_from_storage(payload.get("yearly_balance"))
    if (
        import_baseline is None
        or import_latest is None
        or export_baseline is None
        or export_latest is None
        or yearly_input is None
        or yearly_output is None
        or yearly_balance is None
    ):
        return None
    return YearlySnapshot(
        balance_year=year,
        baseline_date=baseline_date,
        fetched_on=fetched_on,
        decimal_places=places,
        import_baseline=import_baseline,
        import_latest=import_latest,
        export_baseline=export_baseline,
        export_latest=export_latest,
        yearly_input=yearly_input,
        yearly_output=yearly_output,
        yearly_balance=yearly_balance,
        accepted=payload.get("accepted", True) is not False,
    )


def _parse_iso_datetime(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def _parse_register_value(raw: object) -> Decimal | None:
    if not isinstance(raw, str) or _REGISTER_VALUE.fullmatch(raw) is None:
        return None
    return Decimal(raw)


def _quantize(value: Decimal, places: int) -> Decimal:
    quantum = Decimal(1).scaleb(-places)
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def _select_dates(
    blocks: list[dict[str, Any]],
    reading_type: str,
    year_start: date,
    now: datetime,
) -> set[date]:
    candidates = _first_populated_candidates(
        blocks,
        reading_type,
        now,
        lambda reading: year_start <= reading.local_date <= now.date(),
    )
    return {reading.local_date for reading, _order in candidates}


def _pair_on_day(
    blocks: list[dict[str, Any]],
    day: date,
    now: datetime,
) -> Pair | None:
    """Both registers on ``day``. A later sample on that day replaces an earlier one."""

    imported = _select_reading(
        blocks,
        YEARLY_READING_TYPE_IMPORT,
        now,
        lambda reading: reading.local_date == day,
        latest=True,
    )
    exported = _select_reading(
        blocks,
        YEARLY_READING_TYPE_EXPORT,
        now,
        lambda reading: reading.local_date == day,
        latest=True,
    )
    if imported is None or exported is None:
        return None
    return Pair(import_reading=imported, export_reading=exported)


def _select_reading(
    blocks: list[dict[str, Any]],
    reading_type: str,
    now: datetime,
    predicate: Any,
    *,
    latest: bool,
) -> Reading | None:
    candidates = _first_populated_candidates(blocks, reading_type, now, predicate)
    if not candidates:
        return None
    if latest:
        chosen = max(candidates, key=lambda item: (item[0].timestamp, item[1]))
    else:
        chosen = min(candidates, key=lambda item: (item[0].timestamp, item[1]))
    return chosen[0]


def _first_populated_candidates(
    blocks: list[dict[str, Any]],
    reading_type: str,
    now: datetime,
    predicate: Any,
) -> list[tuple[Reading, int]]:
    """Every in-range sample of this type, across every block.

    Values are not added together. The caller keeps one timestamp.
    An empty leading block does not hide a later block.
    """

    found: list[tuple[Reading, int]] = []
    order = 0
    for block in blocks:
        if not isinstance(block, dict) or block.get("readingType") != reading_type:
            continue
        for reading, _index in _candidates(block, now, predicate):
            found.append((reading, order))
            order += 1
    return found


def _candidates(
    block: dict[str, Any],
    now: datetime,
    predicate: Any,
) -> list[tuple[Reading, int]]:
    readings = block.get("intervalReadings")
    if not isinstance(readings, list):
        return []
    limit = now + YEARLY_FUTURE_SKEW
    found: list[tuple[Reading, int]] = []
    for index, item in enumerate(readings):
        reading = _reading_from_item(item, limit)
        if reading is not None and predicate(reading):
            found.append((reading, index))
    return found


def has_usable_reading(blocks: list[dict[str, Any]], now: datetime) -> bool:
    """True when at least one sample survives parsing.

    A non-empty ``readingQualities`` list, a naive timestamp, or a value
    that is not a plain number does not count.
    """

    limit = now + YEARLY_FUTURE_SKEW
    for block in blocks:
        if not isinstance(block, dict):
            continue
        readings = block.get("intervalReadings")
        if not isinstance(readings, list):
            continue
        for item in readings:
            if _reading_from_item(item, limit) is not None:
                return True
    return False


def _reading_from_item(item: object, limit: datetime) -> Reading | None:
    if not isinstance(item, dict):
        return None
    qualities = item.get("readingQualities")
    if isinstance(qualities, list) and qualities:
        return None
    stamp = parse_reading_timestamp(item.get("timestamp"))
    if stamp is None or stamp > limit:
        return None
    civil = sample_civil_date(stamp)
    if civil is None:
        return None
    raw = item.get("value")
    value = _parse_register_value(raw)
    if value is None or not isinstance(raw, str):
        return None
    return Reading(value=value, timestamp=stamp, local_date=civil, raw=raw)


def _delay_seconds(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def _cap_deadline(now_utc: datetime, delay: int, cap: datetime) -> datetime:
    try:
        moment = now_utc + timedelta(seconds=delay)
    except OverflowError:
        return cap
    if moment > cap:
        return cap
    return moment


def _http_date(text: str) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _reading_to_dict(reading: Reading) -> dict[str, str]:
    return {"raw": reading.raw, "timestamp": reading.timestamp.isoformat()}


def _reading_from_dict(payload: object) -> Reading | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("raw")
    value = _parse_register_value(raw)
    if value is None or not isinstance(raw, str):
        return None
    stamp = parse_reading_timestamp(payload.get("timestamp"))
    if stamp is None:
        return None
    civil = sample_civil_date(stamp)
    if civil is None:
        return None
    return Reading(value=value, timestamp=stamp, local_date=civil, raw=raw)


def _date_from(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _decimal_from_storage(value: object) -> Decimal | None:
    if not isinstance(value, str) or _STORED_DECIMAL.fullmatch(value) is None:
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    if not parsed.is_finite():
        return None
    return parsed
