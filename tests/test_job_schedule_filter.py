"""Schedule expression and deterministic filter unit tests."""

from __future__ import annotations

from datetime import datetime
from datetime import timezone as dt_timezone

import pytest

from snow_agent.core.errors import SnowError
from snow_agent.core.job_filter import evaluate_filter, validate_filter
from snow_agent.core.job_schedule import (
    CronSchedule,
    compute_next_run,
    validate_cron,
    validate_interval,
    validate_timezone,
)


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=dt_timezone.utc)


# ---- interval -------------------------------------------------------------------


def test_interval_accepts_durations_and_rejects_below_minimum() -> None:
    assert validate_interval("30s") == 30.0
    assert validate_interval("5m") == 300.0
    assert validate_interval(45) == 45.0
    with pytest.raises(SnowError) as err:
        validate_interval("5s")
    assert err.value.code == "invalid_schedule"
    with pytest.raises(SnowError):
        validate_interval("nonsense")


def test_interval_next_run_is_after_plus_interval() -> None:
    after = _utc(2026, 11, 29, 12, 0, 0)
    nxt = compute_next_run("interval", "10m", None, after)
    assert nxt == _utc(2026, 11, 29, 12, 10, 0)


# ---- cron fields -----------------------------------------------------------------


def test_cron_requires_exactly_five_fields() -> None:
    with pytest.raises(SnowError):
        validate_cron("* * * *")
    with pytest.raises(SnowError):
        validate_cron("* * * * * *")


@pytest.mark.parametrize(
    ("field", "low", "high"),
    [("60 * * * *", 0, 59), ("* 24 * * *", 0, 23), ("* * 0 * *", 1, 31), ("* * * 13 *", 1, 12)],
)
def test_cron_rejects_out_of_range_values(field: str, low: int, high: int) -> None:
    del low, high
    with pytest.raises(SnowError):
        validate_cron(field)


def test_cron_parses_step_range_and_lists() -> None:
    schedule = CronSchedule("*/15 9-18/2 1,15 * 1-5")
    assert schedule.minutes == frozenset({0, 15, 30, 45})
    assert schedule.hours == frozenset({9, 11, 13, 15, 17})
    assert schedule.days == frozenset({1, 15})
    assert schedule.months == frozenset(range(1, 13))
    assert schedule.dow == frozenset({1, 2, 3, 4, 5})


def test_cron_dow_zero_and_seven_both_mean_sunday() -> None:
    sunday_a = CronSchedule("0 12 * * 0")
    sunday_b = CronSchedule("0 12 * * 7")
    assert sunday_a.dow == sunday_b.dow == frozenset({0})


def test_cron_next_run_same_day() -> None:
    schedule = CronSchedule("30 14 * * *")
    after = _utc(2026, 11, 29, 10, 0, 0)  # a Sunday
    nxt = schedule.next_after(after, "UTC")
    assert (nxt.hour, nxt.minute) == (14, 30)
    assert nxt.date() == after.date()


def test_cron_next_run_rolls_to_next_matching_day() -> None:
    # 2026-11-29 is a Sunday; weekday 1 = Monday.
    nxt = CronSchedule("0 9 * * 1").next_after(_utc(2026, 11, 29, 10, 0, 0), "UTC")
    assert nxt.weekday() == 0  # Python Monday
    assert nxt.date() == _utc(2026, 11, 30).date()


def test_cron_that_never_matches_fails_bounded() -> None:
    # February 31 never exists; the bounded walk must fail structurally
    # instead of looping forever.
    with pytest.raises(SnowError):
        CronSchedule("0 12 31 2 *").next_after(_utc(2026, 11, 29, 0, 0, 0), "local")


def test_cron_crosses_year_boundary() -> None:
    # Jan 1 00:00 in Shanghai right after Dec 31 12:00 UTC: the next fire is
    # Jan 1 local, i.e. Dec 31 16:00 UTC — the result is a UTC instant.
    nxt = CronSchedule("0 0 1 1 *").next_after(
        _utc(2026, 12, 31, 12, 0, 0), "Asia/Shanghai"
    )
    assert nxt == _utc(2026, 12, 31, 16, 0, 0)


def test_cron_respects_iana_timezone() -> None:
    # 2026-11-29 23:30 UTC is 2026-11-30 07:30 in Shanghai; the 07:00 fire
    # already passed, so the next local 08:00 is 2026-11-30 00:00 UTC.
    nxt = CronSchedule("0 8 * * *").next_after(
        _utc(2026, 11, 29, 23, 30, 0), "Asia/Shanghai"
    )
    assert (nxt.year, nxt.month, nxt.day, nxt.hour) == (2026, 11, 30, 0)
    assert nxt.utcoffset is not None


def test_timezone_validation() -> None:
    assert validate_timezone(None) == "local"
    assert validate_timezone("local") == "local"
    assert validate_timezone("Asia/Shanghai") == "Asia/Shanghai"
    with pytest.raises(SnowError):
        validate_timezone("Mars/Olympus")


def test_cron_minute_precision_from_after() -> None:
    schedule = CronSchedule("*/10 * * * *")
    nxt = schedule.next_after(_utc(2026, 11, 29, 12, 7, 30), "UTC")
    assert (nxt.minute) == 10
    nxt = schedule.next_after(_utc(2026, 11, 29, 12, 10, 0), "UTC")
    assert nxt.minute == 20  # strictly after


# ---- filters ----------------------------------------------------------------------


def test_filter_default_is_always_with_exit_zero() -> None:
    spec = validate_filter(None)
    matched, _ = evaluate_filter(spec, exited=True, exit_code=0, stdout="")
    assert matched


def test_filter_exit_code_mode_is_honest_non_match() -> None:
    spec = validate_filter({"mode": "exit_code", "expect_exit_codes": [0, 2]})
    matched, reason = evaluate_filter(spec, exited=True, exit_code=2, stdout="")
    assert matched and reason == "matched"
    matched, reason = evaluate_filter(spec, exited=True, exit_code=1, stdout="")
    assert not matched and reason == "exit_code_mismatch"


def test_filter_exit_mismatch_outside_exit_code_mode_fails_collection() -> None:
    spec = validate_filter({"mode": "stdout_nonempty"})
    matched, reason = evaluate_filter(spec, exited=True, exit_code=3, stdout="data")
    assert not matched and reason == "collector_exit_mismatch"


def test_filter_collector_did_not_exit() -> None:
    spec = validate_filter({"mode": "always"})
    matched, reason = evaluate_filter(spec, exited=False, exit_code=None, stdout="")
    assert not matched and reason == "collector_did_not_exit"


def test_filter_stdout_nonempty_and_contains() -> None:
    spec = validate_filter({"mode": "stdout_nonempty"})
    assert evaluate_filter(spec, exited=True, exit_code=0, stdout="  x  ")[0]
    assert not evaluate_filter(spec, exited=True, exit_code=0, stdout="   ")[0]
    spec = validate_filter({"mode": "contains", "pattern": "changed"})
    assert evaluate_filter(spec, exited=True, exit_code=0, stdout="2 files changed")[0]
    assert not evaluate_filter(spec, exited=True, exit_code=0, stdout="nothing")[0]


def test_filter_regex_validated_at_add_time() -> None:
    assert validate_filter({"mode": "regex", "pattern": r"\d+ files"})["pattern"]
    with pytest.raises(SnowError):
        validate_filter({"mode": "regex", "pattern": "("})


def test_filter_json_path_ops() -> None:
    spec = validate_filter({"mode": "json_path", "path": "items.0.count", "op": "gt", "value": 3})
    matched, _ = evaluate_filter(spec, exited=True, exit_code=0, stdout='{"items": [{"count": 5}]}')
    assert matched
    matched, reason = evaluate_filter(
        spec, exited=True, exit_code=0, stdout='{"items": [{"count": 2}]}'
    )
    assert not matched and reason == "json_path:gt"
    matched, reason = evaluate_filter(spec, exited=True, exit_code=0, stdout="not json")
    assert not matched and reason == "collector_output_not_json"
    spec = validate_filter({"mode": "json_path", "path": "unread", "op": "nonempty"})
    assert evaluate_filter(spec, exited=True, exit_code=0, stdout='{"unread": [1]}')[0]
    assert not evaluate_filter(spec, exited=True, exit_code=0, stdout='{"unread": []}')[0]


def test_filter_negate_flips_verdict() -> None:
    spec = validate_filter({"mode": "contains", "pattern": "x", "negate": True})
    matched, reason = evaluate_filter(spec, exited=True, exit_code=0, stdout="has x")
    assert not matched and reason.startswith("negated")
