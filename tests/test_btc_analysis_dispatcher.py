from threading import Event, Thread

from src.services.btc_analysis_dispatcher import BtcAnalysisDispatcher


def test_monitor_can_submit_reversal_while_analysis_runs():
    started, release = Event(), Event()
    consumed = []

    def consume(context):
        consumed.append(context)
        started.set()
        assert release.wait(3)
        return True

    dispatcher = BtcAnalysisDispatcher(consume)
    dispatcher.submit({"direction": "long"}, max_age_seconds=60)
    worker = Thread(target=dispatcher.run_once)
    worker.start()
    try:
        assert started.wait(3)
        dispatcher.submit({"direction": "short", "sequence": 2}, max_age_seconds=60)
        dispatcher.submit({"direction": "short", "sequence": 3}, max_age_seconds=60)
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive()
    dispatcher.run_once()
    assert consumed == [{"direction": "long"}, {"direction": "short", "sequence": 3}]


def test_busy_analysis_retries_without_overwriting_newer_event():
    seen = []

    def consume(context):
        seen.append(context)
        if len(seen) == 1:
            dispatcher.submit({"sequence": 2}, max_age_seconds=60)
            return False
        return True

    dispatcher = BtcAnalysisDispatcher(consume)
    dispatcher.submit({"sequence": 1}, max_age_seconds=60)
    dispatcher.run_once()
    dispatcher.run_once()
    assert seen == [{"sequence": 1}, {"sequence": 2}]


def test_busy_event_is_retained_only_until_expiry():
    now = [0]
    seen = []
    dispatcher = BtcAnalysisDispatcher(lambda event: seen.append(event) or False, clock=lambda: now[0])
    dispatcher.submit({"sequence": 1}, max_age_seconds=10)
    dispatcher.run_once()
    dispatcher.run_once()
    now[0] = 10
    dispatcher.run_once()
    assert len(seen) == 2
