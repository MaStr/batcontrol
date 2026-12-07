"""Tests for the batcontrol scheduler module.

These tests guard against the regression described in issue #325 where
scheduled jobs were stored on the ``schedule`` library's global singleton
and therefore leaked state across test cases.
"""

import logging

import schedule

from batcontrol import scheduler


def _noop():
    """Trivial callable used for scheduling."""


def test_scheduler_uses_private_instance():
    """batcontrol must not share state with ``schedule.default_scheduler``."""
    schedule.default_scheduler.clear()
    scheduler.reset_scheduler()

    scheduler.schedule_every(1, "minutes", _noop, "private-instance-job")

    assert len(scheduler.get_jobs()) == 1
    assert len(schedule.default_scheduler.jobs) == 0


def test_reset_scheduler_drops_pending_jobs():
    """scheduler.reset_scheduler() must guarantee an empty scheduler instance."""
    scheduler.schedule_every(1, "minutes", _noop, "job-before-reset")
    assert len(scheduler.get_jobs()) >= 1

    scheduler.reset_scheduler()

    assert scheduler.get_jobs() == []


def test_clear_jobs_clears_batcontrol_only():
    """clear_jobs() must only clear our instance, not the library singleton."""
    schedule.default_scheduler.clear()
    schedule.default_scheduler.every(1).minutes.do(_noop)

    scheduler.schedule_every(1, "minutes", _noop, "isolated-job")
    scheduler.clear_jobs()

    assert scheduler.get_jobs() == []
    # The external singleton remains untouched.
    assert len(schedule.default_scheduler.jobs) == 1

    # House-keeping so we do not leak into other tests.
    schedule.default_scheduler.clear()


def test_schedule_every_rejects_invalid_unit():
    """Invalid time units must raise ValueError."""
    import pytest

    with pytest.raises(ValueError):
        scheduler.schedule_every(1, "fortnights", _noop, "bad-unit")


def test_schedule_at_registers_daily_job():
    """schedule_at() must register exactly one job."""
    scheduler.reset_scheduler()
    scheduler.schedule_at("12:30", _noop, "daily-job")
    assert len(scheduler.get_jobs()) == 1
    scheduler.reset_scheduler()


def test_schedule_at_with_utc_timezone():
    """schedule_at() with tz='UTC' must register a job without raising."""
    scheduler.reset_scheduler()
    scheduler.schedule_at("12:30", _noop, "utc-job", tz="UTC")
    assert len(scheduler.get_jobs()) == 1
    scheduler.reset_scheduler()


def test_schedule_at_without_tz_uses_local_time():
    """schedule_at() without tz must register a job (uses server local time)."""
    scheduler.reset_scheduler()
    scheduler.schedule_at("14:00", _noop, "local-job")
    assert len(scheduler.get_jobs()) == 1
    scheduler.reset_scheduler()


def test_schedule_at_empty_tz_treated_as_local():
    """schedule_at() with tz='' must not forward the empty string to schedule."""
    scheduler.reset_scheduler()
    # Would raise if "" were passed through to schedule.Job.at()
    scheduler.schedule_at("14:00", _noop, "empty-tz-job", tz="")
    assert len(scheduler.get_jobs()) == 1
    scheduler.reset_scheduler()


def test_schedule_at_whitespace_tz_treated_as_local():
    """schedule_at() with tz containing only whitespace must be treated as None."""
    scheduler.reset_scheduler()
    scheduler.schedule_at("14:00", _noop, "whitespace-tz-job", tz="   ")
    assert len(scheduler.get_jobs()) == 1
    scheduler.reset_scheduler()


def test_schedule_at_tz_with_surrounding_whitespace_is_stripped():
    """schedule_at() with tz=' UTC ' must forward 'UTC', not ' UTC '."""
    scheduler.reset_scheduler()
    # Would raise UnknownTimeZoneError if the spaces were not stripped.
    scheduler.schedule_at("12:30", _noop, "padded-tz-job", tz=" UTC ")
    assert len(scheduler.get_jobs()) == 1
    scheduler.reset_scheduler()


def test_schedule_hourly_at_registers_an_hourly_job():
    """schedule_hourly_at(':15') runs every hour at minute 15."""
    scheduler.reset_scheduler()
    job = scheduler.schedule_hourly_at(":15", _noop, "hourly-job")
    assert job.unit == "hours"
    assert job.next_run.minute == 15
    assert job.next_run.second == 0


def test_schedule_until_done_drops_the_job_once_it_reports_success():
    """The job is retried until it returns True, then removed."""
    registry = scheduler.reset_scheduler()
    calls = []

    def attempt():
        calls.append(1)
        return len(calls) >= 2

    scheduler.schedule_until_done(10, attempt, "until-done")
    registry.run_all()
    assert len(registry.get_jobs()) == 1      # not done yet
    registry.run_all()
    assert len(calls) == 2
    assert registry.get_jobs() == []          # done, dropped


def test_quiet_jobs_log_their_runs_only_at_debug(caplog):
    """Frequent jobs must not write two INFO lines per run."""
    registry = scheduler.reset_scheduler()
    scheduler.schedule_hourly_at(":00", _noop, "quiet-job")
    # Scheduling logs one INFO line, only the runs have to be quiet. It is
    # captured when pytest runs with --log-cli-level (run_tests.sh).
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="batcontrol.scheduler"):
        registry.run_all()
    assert "quiet-job" not in caplog.text
