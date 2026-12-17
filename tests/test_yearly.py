"""Pure yearly balance tests. No Home Assistant, socket, or token."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from custom_components.mojelektro.const import (
    YEARLY_BALANCE_START_DAY,
    YEARLY_BALANCE_START_MONTH,
    YEARLY_EARLIEST_FETCH_HOUR,
    YEARLY_FETCH_HOURS,
    YEARLY_FETCH_MINUTE,
    YEARLY_LATEST_WINDOW_DAYS,
    YEARLY_READING_TYPE_EXPORT,
    YEARLY_READING_TYPE_IMPORT,
)
from custom_components.mojelektro.yearly import (
    Pair,
    Reading,
    YearlySnapshot,
    attempt_is_fresh,
    build_meter_readings_url,
    build_snapshot,
    duplicate_reading_types,
    expected_register_date,
    is_range_error,
    fetch_allowed,
    fetch_window,
    is_stale,
    latest_window,
    register_windows,
    shared_opening,
    yearly_balance_start,
    parse_reading_timestamp,
    reading_error_code,
    retry_not_before,
    sample_civil_date,
    select_baseline,
    select_latest,
    snapshot_accepted_today,
    snapshot_from_dict,
    snapshot_to_dict,
)

LJUBLJANA = ZoneInfo("Europe/Ljubljana")
IMPORT = YEARLY_READING_TYPE_IMPORT
EXPORT = YEARLY_READING_TYPE_EXPORT
UTC = timezone.utc


def _reading(raw: str, stamp: str) -> Reading:
    parsed = parse_reading_timestamp(stamp)
    assert parsed is not None
    civil = sample_civil_date(parsed)
    assert civil is not None
    return Reading(value=Decimal(raw), timestamp=parsed, local_date=civil, raw=raw)


def _pair(
    import_raw: str,
    import_stamp: str,
    export_raw: str,
    export_stamp: str,
) -> Pair:
    return Pair(_reading(import_raw, import_stamp), _reading(export_raw, export_stamp))


def _blocks(*series: tuple[str, list[tuple[str, str]]]) -> list[dict]:
    blocks: list[dict] = []
    for reading_type, readings in series:
        blocks.append(
            {
                "readingType": reading_type,
                "intervalReadings": [
                    {"timestamp": stamp, "value": raw} for stamp, raw in readings
                ],
            }
        )
    return blocks


def _both(stamp: str, import_raw: str = "10", export_raw: str = "4") -> list[dict]:
    return _blocks((IMPORT, [(stamp, import_raw)]), (EXPORT, [(stamp, export_raw)]))


def test_register_delta_quantizes_half_up() -> None:
    baseline = _pair(
        "1000.5",
        "2026-01-01T00:00:15+01:00",
        "10",
        "2026-01-01T00:00:15+01:00",
    )
    latest = _pair(
        "1025.25",
        "2026-06-15T00:00:15+02:00",
        "14.5",
        "2026-06-15T00:00:15+02:00",
    )
    snapshot = build_snapshot(baseline, latest, day=date(2026, 6, 15), decimal_places=2)
    assert snapshot is not None
    assert snapshot.yearly_input == Decimal("24.75")
    assert snapshot.yearly_output == Decimal("4.50")
    assert snapshot.yearly_balance == Decimal("20.25")
    assert snapshot.yearly_balance == snapshot.yearly_input - snapshot.yearly_output


def test_balance_sign_follows_net_import() -> None:
    day = date(2026, 6, 15)
    opening = "2026-01-01T00:00:15+01:00"
    current = "2026-06-15T00:00:15+02:00"

    exported = build_snapshot(
        _pair("0", opening, "0", opening),
        _pair("10", current, "12", current),
        day=day,
        decimal_places=0,
    )
    imported = build_snapshot(
        _pair("0", opening, "0", opening),
        _pair("12", current, "10", current),
        day=day,
        decimal_places=0,
    )
    even = build_snapshot(
        _pair("0", opening, "0", opening),
        _pair("5", current, "5", current),
        day=day,
        decimal_places=0,
    )
    assert exported is not None and exported.yearly_balance == Decimal("-2")
    assert imported is not None and imported.yearly_balance == Decimal("2")
    assert even is not None and even.yearly_balance == Decimal("0")


def test_half_up_from_decimal_strings_not_binary_floats() -> None:
    opening = "2026-01-01T00:00:15+01:00"
    current = "2026-06-15T00:00:15+02:00"
    snapshot = build_snapshot(
        _pair("1.00000", opening, "0", opening),
        _pair("1.23456", current, "0", current),
        day=date(2026, 6, 15),
        decimal_places=4,
    )
    assert snapshot is not None
    assert snapshot.yearly_input == Decimal("0.2346")
    tie = build_snapshot(
        _pair("0", opening, "0", opening),
        _pair("0.23445", current, "0", current),
        day=date(2026, 6, 15),
        decimal_places=4,
    )
    assert tie is not None
    assert tie.yearly_input == Decimal("0.2345")


def test_balance_quantizes_already_quantized_deltas() -> None:
    opening = "2026-01-01T00:00:15+01:00"
    current = "2026-06-15T00:00:15+02:00"
    snapshot = build_snapshot(
        _pair("0", opening, "0", opening),
        _pair("1.005", current, "0.004", current),
        day=date(2026, 6, 15),
        decimal_places=2,
    )
    assert snapshot is not None
    assert snapshot.yearly_input == Decimal("1.01")
    assert snapshot.yearly_output == Decimal("0.00")
    assert snapshot.yearly_balance == Decimal("1.01")


def test_negative_raw_delta_is_rejected_and_not_clamped() -> None:
    opening = "2026-01-01T00:00:15+01:00"
    current = "2026-06-15T00:00:15+02:00"
    assert (
        build_snapshot(
            _pair("10", opening, "5", opening),
            _pair("9", current, "8", current),
            day=date(2026, 6, 15),
            decimal_places=3,
        )
        is None
    )
    assert (
        build_snapshot(
            _pair("10", opening, "5", opening),
            _pair("11", current, "4.999", current),
            day=date(2026, 6, 15),
            decimal_places=2,
        )
        is None
    )


def test_january_open_stamp_keeps_civil_date_in_ljubljana() -> None:
    stamp = datetime.fromisoformat("2026-01-01T00:00:15+02:00")
    assert sample_civil_date(stamp) == date(2026, 1, 1)
    assert stamp.astimezone(LJUBLJANA).date() == date(2025, 12, 31)
    now = datetime(2026, 1, 1, 18, 40, tzinfo=LJUBLJANA)
    blocks = _blocks(
        (IMPORT, [("2026-01-01T00:00:15+02:00", "5")]),
        (EXPORT, [("2026-01-01T00:00:15+02:00", "1")]),
    )
    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    assert baseline is not None
    assert baseline.import_reading.local_date == date(2026, 1, 1)
    assert baseline.export_reading.local_date == date(2026, 1, 1)


def test_naive_timestamp_is_dropped() -> None:
    assert parse_reading_timestamp("2026-01-01T00:00:15") is None
    assert parse_reading_timestamp(None) is None
    assert parse_reading_timestamp(1700000000) is None
    assert sample_civil_date(datetime(2026, 1, 1, 0, 0, 15)) is None


def test_both_numeric_offsets_keep_their_own_date() -> None:
    for text in ("2026-03-29T00:00:00+01:00", "2026-03-29T00:00:00+02:00"):
        stamp = datetime.fromisoformat(text)
        assert sample_civil_date(stamp) == date(2026, 3, 29)
    shifted = datetime.fromisoformat("2026-03-29T00:00:00+02:00")
    assert shifted.astimezone(LJUBLJANA).date() == date(2026, 3, 28)


def test_expected_register_date_table() -> None:
    assert expected_register_date(date(2026, 1, 1)) == date(2026, 1, 1)
    assert expected_register_date(date(2026, 1, 2)) == date(2026, 1, 2)
    assert expected_register_date(date(2026, 1, 3)) == date(2026, 1, 3)
    assert expected_register_date(date(2026, 12, 31)) == date(2026, 12, 31)
    assert expected_register_date(date(2024, 2, 29)) == date(2024, 2, 29)
    assert expected_register_date(date(2026, 3, 15)) == date(2026, 3, 15)


def test_year_start_uses_constants_and_june_window_is_fourteen_days() -> None:
    assert YEARLY_BALANCE_START_MONTH == 1
    assert YEARLY_BALANCE_START_DAY == 1
    assert yearly_balance_start(date(2026, 8, 1)) == date(2026, 1, 1)
    start, end = latest_window(date(2026, 6, 15))
    assert (start, end) == (date(2026, 6, 1), date(2026, 6, 15))
    assert YEARLY_LATEST_WINDOW_DAYS == 14
    assert (end - start).days == 14
    assert (end - start).days <= 34
    assert (end - start).days + 1 == 15


def test_january_without_opening_register_is_not_zero() -> None:
    now = datetime(2026, 1, 1, 18, 40, tzinfo=LJUBLJANA)
    blocks = _blocks(
        (IMPORT, [("2025-12-31T00:00:15+01:00", "100")]),
        (EXPORT, [("2025-12-31T00:00:15+01:00", "40")]),
    )
    assert select_baseline(blocks, date(2026, 1, 1), now) is None
    assert select_latest(blocks, date(2026, 1, 1), now) is None


def test_january_first_with_opening_register_is_real_zero() -> None:
    now = datetime(2026, 1, 1, 18, 40, tzinfo=LJUBLJANA)
    blocks = _blocks(
        (IMPORT, [("2026-01-01T00:00:15+02:00", "100")]),
        (EXPORT, [("2026-01-01T00:00:15+02:00", "40")]),
    )
    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert baseline is not None and latest is not None
    assert attempt_is_fresh(
        latest.import_reading.local_date,
        latest.export_reading.local_date,
        date(2026, 1, 1),
    )
    snapshot = build_snapshot(baseline, latest, day=date(2026, 1, 1), decimal_places=1)
    assert snapshot is not None
    assert snapshot.yearly_input == Decimal("0.0")
    assert snapshot.yearly_output == Decimal("0.0")
    assert snapshot.yearly_balance == Decimal("0.0")
    assert snapshot.balance_year == 2026
    assert snapshot.baseline_date == date(2026, 1, 1)
    assert snapshot.fetched_on == date(2026, 1, 1)
    assert snapshot.import_latest.local_date == date(2026, 1, 1)
    assert is_stale(date(2026, 1, 1), date(2026, 1, 1)) is False


def test_january_second_without_its_own_stamp_stays_retryable() -> None:
    today = date(2026, 1, 2)
    now = datetime(2026, 1, 2, 11, 0, tzinfo=LJUBLJANA)
    blocks = _blocks(
        (IMPORT, [("2026-01-01T00:00:15+02:00", "100")]),
        (EXPORT, [("2026-01-01T00:00:15+02:00", "40")]),
    )
    assert expected_register_date(today) == date(2026, 1, 2)
    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert baseline is not None and latest is not None
    assert latest.import_reading.local_date == date(2026, 1, 1)
    assert (
        attempt_is_fresh(
            latest.import_reading.local_date,
            latest.export_reading.local_date,
            today,
        )
        is False
    )
    assert is_stale(date(2026, 1, 1), today) is True
    opening = build_snapshot(baseline, latest, day=date(2026, 1, 1), decimal_places=1)
    assert opening is not None
    assert opening.fetched_on == date(2026, 1, 1)
    assert opening.yearly_input == Decimal("0.0")
    assert snapshot_accepted_today(opening, today) is False
    assert fetch_allowed(now, snapshot=opening, retry_until=None, now_utc=now) is True


def test_january_third_needs_today_not_yesterday() -> None:
    today = date(2026, 1, 3)
    now = datetime(2026, 1, 3, 18, 40, tzinfo=LJUBLJANA)
    only_open = _blocks(
        (IMPORT, [("2026-01-01T00:00:15+02:00", "100")]),
        (EXPORT, [("2026-01-01T00:00:15+02:00", "40")]),
    )
    latest = select_latest(only_open, date(2026, 1, 1), now)
    assert latest is not None
    assert latest.import_reading.local_date == date(2026, 1, 1)
    assert expected_register_date(today) == date(2026, 1, 3)
    assert (
        attempt_is_fresh(
            latest.import_reading.local_date,
            latest.export_reading.local_date,
            today,
        )
        is False
    )
    assert is_stale(date(2026, 1, 1), today) is True
    assert is_stale(date(2026, 1, 2), today) is True
    january_second = _blocks(
        (IMPORT, [("2026-01-02T00:00:15+01:00", "100")]),
        (EXPORT, [("2026-01-02T00:00:15+01:00", "40")]),
    )
    selected = select_latest(january_second, date(2026, 1, 1), now)
    assert selected is not None
    assert (
        attempt_is_fresh(
            selected.import_reading.local_date,
            selected.export_reading.local_date,
            today,
        )
        is False
    )


def test_march_14_stamp_on_march_15_is_not_fresh() -> None:
    today = date(2026, 3, 15)
    now = datetime(2026, 3, 15, 18, 40, tzinfo=LJUBLJANA)
    blocks = _blocks(
        (
            IMPORT,
            [
                ("2026-01-01T00:00:15+02:00", "1"),
                ("2026-03-14T00:00:15+01:00", "10"),
            ],
        ),
        (
            EXPORT,
            [
                ("2026-03-14T00:00:15+01:00", "4"),
                ("2026-01-01T00:00:15+02:00", "1"),
            ],
        ),
    )
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert latest is not None
    assert latest.import_reading.local_date == date(2026, 3, 14)
    assert latest.export_reading.local_date == date(2026, 3, 14)
    assert (
        attempt_is_fresh(
            latest.import_reading.local_date,
            latest.export_reading.local_date,
            today,
        )
        is False
    )


def test_march_15_stamp_is_fresh_even_when_ljubljana_shifts_it() -> None:
    today = date(2026, 3, 15)
    now = datetime(2026, 3, 15, 18, 40, tzinfo=LJUBLJANA)
    stamp = "2026-03-15T00:00:15+02:00"
    parsed = datetime.fromisoformat(stamp)
    assert parsed.date() == date(2026, 3, 15)
    assert parsed.astimezone(LJUBLJANA).date() == date(2026, 3, 14)
    blocks = _blocks(
        (IMPORT, [("2026-01-01T00:00:15+02:00", "1"), (stamp, "10")]),
        (EXPORT, [(stamp, "4"), ("2026-01-01T00:00:15+02:00", "1")]),
    )
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert latest is not None
    assert latest.import_reading.local_date == date(2026, 3, 15)
    assert latest.export_reading.local_date == date(2026, 3, 15)
    assert attempt_is_fresh(
        latest.import_reading.local_date,
        latest.export_reading.local_date,
        today,
    )
    newer = date(2026, 3, 16)
    assert attempt_is_fresh(newer, newer, today) is False


def test_mismatched_freshness_rejects_the_pair() -> None:
    today = date(2026, 3, 15)
    assert attempt_is_fresh(date(2026, 3, 15), date(2026, 3, 14), today) is False
    assert attempt_is_fresh(date(2026, 3, 14), date(2026, 3, 15), today) is False
    assert attempt_is_fresh(date(2026, 3, 15), date(2026, 3, 16), today) is False


def test_latest_is_max_timestamp_not_last_element_or_block_order() -> None:
    now = datetime(2026, 6, 15, 18, 40, tzinfo=UTC)
    blocks = [
        {
            "readingType": EXPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-12T00:00:15+02:00", "value": "4"},
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "9"},
            ],
        },
        {
            "readingType": IMPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "30"},
                {"timestamp": "2026-06-10T00:00:15+02:00", "value": "10"},
            ],
        },
        {
            "readingType": IMPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T12:00:15+02:00", "value": "999"},
            ],
        },
    ]
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert latest is not None
    assert latest.import_reading.raw == "999"
    assert latest.export_reading.raw == "9"
    assert duplicate_reading_types(blocks) == [IMPORT]


def test_timestamp_ties_use_list_index() -> None:
    now = datetime(2026, 1, 2, 18, tzinfo=UTC)
    stamp = "2026-01-01T00:00:15+01:00"
    blocks = _blocks(
        (IMPORT, [(stamp, "1"), (stamp, "2")]),
        (EXPORT, [(stamp, "8"), (stamp, "9")]),
    )
    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert baseline is not None and latest is not None
    assert baseline.import_reading.raw == "2"
    assert baseline.export_reading.raw == "9"
    assert latest.import_reading.raw == "2"
    assert latest.export_reading.raw == "9"
    snapshot = build_snapshot(baseline, latest, day=date(2026, 1, 2), decimal_places=0)
    assert snapshot is not None
    assert snapshot.yearly_input == Decimal("0")
    assert snapshot.yearly_output == Decimal("0")


def test_opening_day_keeps_the_later_sample() -> None:
    now = datetime(2026, 6, 15, 11, tzinfo=UTC)
    blocks = _blocks(
        (
            IMPORT,
            [
                ("2026-01-01T00:00:15+01:00", "1"),
                ("2026-01-01T00:00:20+01:00", "5"),
                ("2026-06-15T00:00:15+02:00", "20"),
            ],
        ),
        (
            EXPORT,
            [
                ("2026-01-01T00:00:15+01:00", "1"),
                ("2026-01-01T00:00:20+01:00", "2"),
                ("2026-06-15T00:00:15+02:00", "8"),
            ],
        ),
    )
    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert baseline is not None and latest is not None
    assert baseline.import_reading.raw == "5"
    assert baseline.export_reading.raw == "2"
    assert latest.import_reading.raw == "20"
    snapshot = build_snapshot(baseline, latest, day=date(2026, 6, 15), decimal_places=0)
    assert snapshot is not None
    assert snapshot.baseline_date == date(2026, 1, 1)
    assert snapshot.yearly_input == Decimal("15")
    assert snapshot.yearly_output == Decimal("6")


def test_missing_type_empty_or_non_numeric_is_not_zero() -> None:
    now = datetime(2026, 6, 15, 18, tzinfo=UTC)
    year_start = date(2026, 1, 1)
    assert select_latest([], year_start, now) is None
    assert select_baseline([], year_start, now) is None
    only_import = _blocks((IMPORT, [("2026-06-15T00:00:15+02:00", "3")]))
    assert select_latest(only_import, year_start, now) is None
    empty = _blocks(
        (IMPORT, []),
        (EXPORT, [("2026-06-15T00:00:15+02:00", "3")]),
    )
    assert select_latest(empty, year_start, now) is None
    bad_values = _blocks(
        (
            IMPORT,
            [
                ("2026-06-15T00:00:15+02:00", "1e2"),
                ("2026-06-15T00:00:15+02:00", "-1"),
                ("2026-06-15T00:00:15+02:00", " 1"),
                ("2026-06-15T00:00:15+02:00", ""),
            ],
        ),
        (EXPORT, [("2026-06-15T00:00:15+02:00", "3")]),
    )
    assert select_latest(bad_values, year_start, now) is None
    hidden_in_second_block = [
        {"readingType": IMPORT, "intervalReadings": []},
        {
            "readingType": IMPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "9"}
            ],
        },
        {
            "readingType": EXPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "1"}
            ],
        },
    ]
    hidden = select_latest(hidden_in_second_block, year_start, now)
    assert hidden is not None
    assert hidden.import_reading.raw == "9"
    assert hidden.export_reading.raw == "1"
    duplicated = [
        {
            "readingType": IMPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "4"}
            ],
        },
        {
            "readingType": IMPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "9"}
            ],
        },
        {
            "readingType": EXPORT,
            "intervalReadings": [
                {"timestamp": "2026-06-15T00:00:15+02:00", "value": "1"}
            ],
        },
    ]
    chosen = select_latest(duplicated, year_start, now)
    opening = select_baseline(duplicated, year_start, now)
    assert chosen is not None and opening is not None
    assert chosen.import_reading.raw == "9"
    assert opening.import_reading.raw == "9"
    assert chosen.export_reading.raw == "1"
    qualities = [
        {
            "readingType": IMPORT,
            "intervalReadings": [
                {
                    "timestamp": "2026-06-15T00:00:15+02:00",
                    "value": "3",
                    "readingQualities": [{"quality": "1.4.2"}],
                }
            ],
        },
        {
            "readingType": EXPORT,
            "intervalReadings": [
                {
                    "timestamp": "2026-06-15T00:00:15+02:00",
                    "value": "1",
                    "readingQualities": [],
                }
            ],
        },
    ]
    assert select_latest(qualities, year_start, now) is None
    valid_then_flagged = _blocks(
        (
            IMPORT,
            [
                ("2026-06-15T00:00:15+02:00", "2"),
                ("2026-06-15T12:00:15+02:00", "9"),
            ],
        ),
        (EXPORT, [("2026-06-15T00:00:15+02:00", "1")]),
    )
    valid_then_flagged[0]["intervalReadings"][1]["readingQualities"] = [
        {"readingQualityType": "1.4.2"}
    ]
    kept = select_latest(valid_then_flagged, year_start, now)
    assert kept is not None
    assert kept.import_reading.raw == "2"
    flagged_opening = _blocks(
        (
            IMPORT,
            [("2026-01-01T00:00:15+01:00", "10")],
        ),
        (EXPORT, [("2026-01-01T00:00:15+01:00", "4")]),
    )
    flagged_opening[0]["intervalReadings"][0]["readingQualities"] = [
        {"readingQualityType": "1.4.2"}
    ]
    flagged_opening[1]["intervalReadings"][0]["readingQualities"] = [
        {"readingQualityType": "1.4.2"}
    ]
    assert select_baseline(flagged_opening, date(2026, 1, 1), now) is None


def test_a_later_civil_date_cannot_hide_today() -> None:
    now = datetime(2026, 6, 15, 23, 58, tzinfo=UTC)
    today = "2026-06-15T00:00:15+00:00"
    tomorrow = "2026-06-16T00:00:15+00:00"
    blocks = _blocks(
        (IMPORT, [(today, "10"), (tomorrow, "11")]),
        (EXPORT, [(today, "4"), (tomorrow, "5")]),
    )
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert latest is not None
    assert latest.import_reading.raw == "10"
    assert latest.export_reading.raw == "4"
    assert attempt_is_fresh(
        latest.import_reading.local_date,
        latest.export_reading.local_date,
        date(2026, 6, 15),
    )


def test_split_opening_dates_are_not_a_baseline() -> None:
    now = datetime(2026, 6, 15, 12, tzinfo=UTC)
    blocks = _blocks(
        (IMPORT, [("2026-03-01T00:00:15+01:00", "10")]),
        (EXPORT, [("2026-03-03T00:00:15+01:00", "4")]),
    )
    assert select_baseline(blocks, date(2026, 1, 1), now) is None
    assert (
        build_snapshot(
            _pair("10", "2026-03-01T00:00:15+01:00", "4", "2026-03-03T00:00:15+01:00"),
            _pair("12", "2026-06-15T00:00:15+02:00", "5", "2026-06-15T00:00:15+02:00"),
            day=date(2026, 6, 15),
            decimal_places=0,
        )
        is None
    )


def test_register_windows_cover_the_year_without_exceeding_35_days() -> None:
    windows = register_windows(date(2026, 1, 1), date(2026, 6, 15))
    assert windows[0] == (date(2026, 1, 1), date(2026, 2, 5))
    assert (windows[0][1] - windows[0][0]).days == 35
    assert windows[0][1] + timedelta(days=1) == windows[1][0]
    assert windows[-1][1] == date(2026, 6, 15)
    assert all((end - start).days <= 35 for start, end in windows)
    assert register_windows(date(2026, 1, 1), date(2026, 1, 1)) == [
        (date(2026, 1, 1), date(2026, 1, 1))
    ]


def test_future_skew_keeps_five_minutes_and_drops_the_next_midnight() -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    kept = (now + timedelta(minutes=5)).isoformat()
    dropped = (now + timedelta(minutes=5, seconds=1)).isoformat()
    tomorrow = "2026-06-16T00:00:15+00:00"
    assert select_latest(_both(kept), date(2026, 1, 1), now) is not None
    assert select_latest(_both(dropped), date(2026, 1, 1), now) is None
    assert select_latest(_both(tomorrow), date(2026, 1, 1), now) is None


def test_december_sample_is_not_a_new_year_register() -> None:
    now = datetime(2026, 1, 5, 18, 40, tzinfo=LJUBLJANA)
    blocks = _blocks(
        (IMPORT, [("2025-12-31T00:00:15+01:00", "80")]),
        (EXPORT, [("2025-12-31T00:00:15+01:00", "10")]),
    )
    assert select_latest(blocks, date(2026, 1, 1), now) is None
    assert select_baseline(blocks, date(2026, 1, 1), now) is None


def test_missing_january_first_uses_the_earliest_in_year_pair() -> None:
    now = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)
    opening = "2026-03-03T00:00:15+01:00"
    current = "2026-06-15T00:00:15+02:00"
    blocks = _blocks(
        (IMPORT, [("2025-12-31T00:00:15+01:00", "80"), (opening, "100"), (current, "140")]),
        (EXPORT, [(opening, "40"), (current, "55")]),
    )
    baseline = select_baseline(blocks, date(2026, 1, 1), now)
    latest = select_latest(blocks, date(2026, 1, 1), now)
    assert baseline is not None and latest is not None
    assert baseline.import_reading.local_date == date(2026, 3, 3)
    assert baseline.export_reading.local_date == date(2026, 3, 3)
    snapshot = build_snapshot(baseline, latest, day=date(2026, 6, 15), decimal_places=0)
    assert snapshot is not None
    assert snapshot.baseline_date == date(2026, 3, 3)
    assert snapshot.yearly_input == Decimal("40")
    assert snapshot.yearly_output == Decimal("15")


def test_meter_readings_url_encodes_both_options_once() -> None:
    url = build_meter_readings_url("12-345", date(2026, 1, 1), date(2026, 1, 1))
    assert url.startswith("https://api.informatika.si/mojelektro/v1/meter-readings?")
    assert "api-test.informatika.si" not in url
    assert "usagePoint=12-345" in url
    assert "startTime=2026-01-01" in url
    assert "endTime=2026-01-01" in url
    assert f"option=ReadingType%3D{IMPORT}" in url
    assert f"option=ReadingType%3D{EXPORT}" in url
    assert url.index(IMPORT) < url.index(EXPORT)
    assert url.count("%3D") == 2
    assert "%253D" not in url
    assert "token" not in url.lower()
    latest = build_meter_readings_url("12-345", date(2026, 6, 1), date(2026, 6, 15))
    assert "startTime=2026-06-01" in latest
    assert "endTime=2026-06-15" in latest
    assert "endTime=2026-06-16" not in latest


def test_retry_not_before_default_delay_cap_and_http_date() -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    assert retry_not_before(None, now) == now + timedelta(hours=2)
    assert retry_not_before("   ", now) == now + timedelta(hours=2)
    assert retry_not_before("soon", now) == now + timedelta(hours=2)
    assert retry_not_before("-5", now) == now + timedelta(hours=2)
    assert retry_not_before("120", now) == now + timedelta(seconds=120)
    assert retry_not_before(str(24 * 3600), now) == now + timedelta(hours=24)
    assert retry_not_before(str(10**9), now) == now + timedelta(hours=24)
    target = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
    header = format_datetime(target, usegmt=True)
    assert retry_not_before(header, now) == target
    far = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    assert retry_not_before(format_datetime(far, usegmt=True), now) == now + timedelta(
        hours=24
    )


def test_storage_round_trip_preserves_raw_strings_and_civil_date() -> None:
    snapshot = build_snapshot(
        _pair(
            "1000.50", "2026-01-01T00:00:15+02:00", "10", "2026-01-01T00:00:15+02:00"
        ),
        _pair(
            "1100.5", "2026-06-15T00:00:15+02:00", "14.5", "2026-06-15T00:00:15+02:00"
        ),
        day=date(2026, 6, 15),
        decimal_places=4,
    )
    assert snapshot is not None
    payload = snapshot_to_dict(snapshot)
    assert payload["import_baseline"] == {
        "raw": "1000.50",
        "timestamp": "2026-01-01T00:00:15+02:00",
    }
    assert payload["yearly_input"] == format(snapshot.yearly_input, "f")
    assert isinstance(payload["yearly_balance"], str)
    restored = snapshot_from_dict(payload)
    assert restored is not None
    assert restored.import_baseline.raw == "1000.50"
    assert restored.import_baseline.local_date == date(2026, 1, 1)
    assert restored.import_latest.local_date == date(2026, 6, 15)
    assert restored.yearly_input == snapshot.yearly_input
    assert restored.yearly_output == snapshot.yearly_output
    assert restored.yearly_balance == snapshot.yearly_balance
    assert restored.decimal_places == 4
    missing = dict(payload)
    del missing["export_latest"]
    assert snapshot_from_dict(missing) is None
    broken = dict(payload)
    broken["import_latest"] = {"raw": "1", "timestamp": "not-a-stamp"}
    assert snapshot_from_dict(broken) is None
    assert snapshot_from_dict(["nope"]) is None
    naive = dict(payload)
    naive["export_latest"] = {"raw": "1", "timestamp": "2026-06-15T00:00:15"}
    assert snapshot_from_dict(naive) is None


def test_negative_balance_round_trip() -> None:
    snapshot = build_snapshot(
        _pair("0", "2026-01-01T00:00:15+01:00", "0", "2026-01-01T00:00:15+01:00"),
        _pair("10", "2026-06-15T00:00:15+02:00", "12", "2026-06-15T00:00:15+02:00"),
        day=date(2026, 6, 15),
        decimal_places=1,
    )
    assert snapshot is not None
    assert snapshot.yearly_balance < 0
    restored = snapshot_from_dict(snapshot_to_dict(snapshot))
    assert restored is not None
    assert restored.yearly_balance == snapshot.yearly_balance


def test_error_code_reads_first_koda() -> None:
    assert (
        reading_error_code({"errors": [{"koda": "E_4_000", "opis": "x"}]}) == "E_4_000"
    )
    assert is_range_error("E_4_000") is True
    assert is_range_error("E.4.000") is True
    assert is_range_error("E_9") is False
    assert reading_error_code({"errors": []}) is None
    assert reading_error_code([]) is None


def test_balance_register_date_is_the_earlier_civil_date() -> None:
    snapshot = build_snapshot(
        _pair("1", "2026-01-01T00:00:15+01:00", "1", "2026-01-01T00:00:15+01:00"),
        _pair("5", "2026-06-16T00:00:15+02:00", "2", "2026-06-15T00:00:15+02:00"),
        day=date(2026, 6, 16),
        decimal_places=0,
    )
    assert snapshot is not None
    assert snapshot.register_date_for("yearly_input") == date(2026, 6, 16)
    assert snapshot.register_date_for("yearly_output") == date(2026, 6, 15)
    assert snapshot.register_date_for("yearly_balance") == date(2026, 6, 15)
    assert snapshot.value_for("yearly_balance") == snapshot.yearly_balance


def test_fetch_window_starts_at_seven_and_retries_every_four_hours() -> None:
    assert YEARLY_FETCH_HOURS == (7, 11, 15, 19, 23)
    assert YEARLY_FETCH_MINUTE == 0
    assert YEARLY_EARLIEST_FETCH_HOUR == 7
    assert fetch_window(datetime(2026, 6, 15, 6, 59, 0)) is False
    assert fetch_window(datetime(2026, 6, 15, 7, 40, 0)) is False
    assert fetch_window(datetime(2026, 6, 15, 9, 0, 0)) is False
    assert fetch_window(datetime(2026, 6, 15, 23, 0, 1)) is False
    for hour in (7, 11, 15, 19, 23):
        assert fetch_window(datetime(2026, 6, 15, hour, 0, 0)) is True
        assert fetch_window(datetime(2026, 6, 15, hour, 1, 0)) is False


def test_fetch_allowed_uses_hour_gate_not_the_slot_minute() -> None:
    zone = UTC

    def at(hour: int, minute: int) -> datetime:
        return datetime(2026, 6, 15, hour, minute, tzinfo=zone)

    assert (
        fetch_allowed(at(6, 59), snapshot=None, retry_until=None, now_utc=at(6, 59))
        is False
    )
    assert (
        fetch_allowed(at(6, 0), snapshot=None, retry_until=None, now_utc=at(6, 0))
        is False
    )
    assert (
        fetch_allowed(at(7, 0), snapshot=None, retry_until=None, now_utc=at(7, 0))
        is True
    )
    assert (
        fetch_allowed(at(23, 10), snapshot=None, retry_until=None, now_utc=at(23, 10))
        is True
    )
    retry = at(11, 0)
    assert (
        fetch_allowed(at(8, 0), snapshot=None, retry_until=retry, now_utc=at(8, 0))
        is False
    )
    assert (
        fetch_allowed(
            at(11, 0), snapshot=None, retry_until=at(10, 0), now_utc=at(11, 0)
        )
        is True
    )


def test_accepted_today_skips_another_fetch() -> None:
    snapshot = build_snapshot(
        _pair("1", "2026-01-01T00:00:15+02:00", "1", "2026-01-01T00:00:15+02:00"),
        _pair("3", "2026-06-15T00:00:15+02:00", "2", "2026-06-15T00:00:15+02:00"),
        day=date(2026, 6, 15),
        decimal_places=0,
    )
    assert isinstance(snapshot, YearlySnapshot)
    today = date(2026, 6, 15)
    now = datetime(2026, 6, 15, 20, 40, tzinfo=UTC)
    assert snapshot_accepted_today(snapshot, today) is True
    assert fetch_allowed(now, snapshot=snapshot, retry_until=None, now_utc=now) is False
    yesterday = datetime(2026, 6, 16, 16, 40, tzinfo=UTC)
    assert (
        fetch_allowed(yesterday, snapshot=snapshot, retry_until=None, now_utc=yesterday)
        is True
    )
    stale = YearlySnapshot(
        balance_year=2026,
        baseline_date=date(2026, 1, 1),
        fetched_on=today,
        decimal_places=0,
        import_baseline=snapshot.import_baseline,
        import_latest=snapshot.import_baseline,
        export_baseline=snapshot.export_baseline,
        export_latest=snapshot.export_baseline,
        yearly_input=Decimal("0"),
        yearly_output=Decimal("0"),
        yearly_balance=Decimal("0"),
    )
    assert snapshot_accepted_today(stale, today) is False
    assert fetch_allowed(now, snapshot=stale, retry_until=None, now_utc=now) is True


def test_yearly_module_has_no_clock_or_home_assistant_import() -> None:
    source = Path("custom_components/mojelektro/yearly.py").read_text(encoding="utf-8")
    assert "datetime.now" not in source
    assert "date.today" not in source
    assert "homeassistant" not in source
    assert "define_request" not in source
    assert "astimezone" not in source
    assert "as_local" not in source
    assert "ZoneInfo" not in source
