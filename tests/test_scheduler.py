from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest

from council_meetings import scheduler


def test_backfill_waits_for_hourly_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler.settings, "backfill_years", 2)
    hourly_running = Event()
    backfill_at_lock = Event()
    finish_hourly = Event()
    backfill_running = Event()
    lock = scheduler._pipeline_lock

    class ObservedLock:
        def __enter__(self) -> None:
            if lock.locked():
                backfill_at_lock.set()
            lock.acquire()

        def __exit__(self, *_: object) -> None:
            lock.release()

    def pipeline(years: list[int] | None) -> None:
        if years is None:
            hourly_running.set()
            assert finish_hourly.wait(timeout=5)
        else:
            backfill_running.set()

    monkeypatch.setattr(scheduler, "_pipeline_lock", ObservedLock())
    runner = Mock(side_effect=pipeline)
    monkeypatch.setattr(scheduler, "_run_pipeline", runner)
    with ThreadPoolExecutor(max_workers=2) as pool:
        hourly = pool.submit(scheduler.run_pipeline)
        try:
            assert hourly_running.wait(timeout=5)
            backfill = pool.submit(scheduler.run_backfill)
            assert backfill_at_lock.wait(timeout=5)
            assert runner.call_count == 1
        finally:
            finish_hourly.set()
        hourly.result(timeout=5)
        backfill.result(timeout=5)

    assert runner.call_count == 2
    assert backfill_running.is_set()


@pytest.mark.parametrize("years, expected", [(0, {"pipeline"}), (2, {"pipeline", "backfill"})])
def test_backfill_job_toggle(
    monkeypatch: pytest.MonkeyPatch, years: int, expected: set[str]
) -> None:
    monkeypatch.setattr(scheduler.settings, "backfill_years", years)
    # Register real jobs without starting background workers.
    monkeypatch.setattr(scheduler.BackgroundScheduler, "start", lambda self: None)
    jobs = scheduler.start_scheduler().get_jobs()
    assert {job.id for job in jobs} == expected
