"""Bounded event handoff from quote monitoring to scheduled analysis."""

from copy import deepcopy
import logging
import threading
import time
from typing import Callable


logger = logging.getLogger(__name__)


class BtcAnalysisDispatcher:
    """Keep at most one pending event; a newer event supersedes an older one."""

    def __init__(self, consumer: Callable[[dict], bool], *, clock=time.monotonic):
        self._consumer = consumer
        self._clock = clock
        self._lock = threading.Lock()
        self._pending = None

    def submit(self, context: dict, *, max_age_seconds: float) -> None:
        with self._lock:
            self._pending = (deepcopy(context), self._clock() + max_age_seconds)

    def run_once(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, None
        if pending is None:
            return
        context, deadline = pending
        if self._clock() >= deadline:
            logger.info("[BTCAnalysis] Pending volatility event expired before analysis")
            return
        # The scheduler serializes this consumer. Never hold the mailbox lock
        # while analysis runs: monitoring must be able to submit a reversal.
        if not self._consumer(context):
            with self._lock:
                if self._pending is None and self._clock() < deadline:
                    self._pending = pending
