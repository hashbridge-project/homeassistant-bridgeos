"""NAND flash wear guard for power-limit writes.

Because committing a power limit writes a settings revision to on-miner flash,
every watt update is routed through this coalescer:

* The first update, and any update at least ``min_interval_s`` after the last
  committed write, dispatches immediately (when it is outside the deadband).
* Rapid subsequent updates coalesce in memory; only the latest pending target
  is flushed, automatically, once ``min_interval_s`` has elapsed.
* Updates within ``deadband_w`` of the last committed target are ignored and
  cancel any pending flush that has converged back inside the deadband. An
  explicit operator edit is never ignored, only spaced out.

This module is pure: it decides *what* to do and *when*, driven by an injected
``now`` timestamp (seconds). The coordinator owns the actual timer and the
network dispatch, and ``curtail`` writes bypass this guard entirely.
"""

from __future__ import annotations

from dataclasses import dataclass

from .const import DEFAULT_WEAR_DEADBAND_W, DEFAULT_WEAR_MIN_INTERVAL_S


@dataclass(frozen=True)
class WearDecision:
    """Outcome of a wear-guard evaluation.

    * ``dispatch`` True means the coordinator should commit ``watts`` now.
    * ``schedule_at`` (when not ``None``) is the monotonic time at which the
      coordinator should call :meth:`WearGuard.flush` for a coalesced update.
    """

    dispatch: bool = False
    watts: float | None = None
    schedule_at: float | None = None


@dataclass
class WearGuard:
    min_interval_s: float = float(DEFAULT_WEAR_MIN_INTERVAL_S)
    deadband_w: float = float(DEFAULT_WEAR_DEADBAND_W)
    # last_sent_* reflect only *confirmed* commits (set via note_committed).
    last_sent_w: float | None = None
    last_sent_time: float | None = None
    pending_w: float | None = None
    _in_flight: bool = False
    # Watts of the write currently awaiting confirmation (``None`` when idle).
    _in_flight_w: float | None = None
    # While a failed write is backing off, no new dispatch fires before this
    # monotonic time; a fresh request only updates the pending target.
    retry_after: float | None = None

    def _reference_w(self) -> float | None:
        """The target the deadband is measured against.

        While a write is in flight, that write's target is the reference, not
        the last confirmed commit: otherwise reversing from an in-flight
        ``3000 W`` back to the committed ``1500 W`` would be wrongly dropped as
        "within deadband of 1500 W" and the reversal would never be written.
        """
        if self._in_flight and self._in_flight_w is not None:
            return self._in_flight_w
        return self.last_sent_w

    def _within_deadband(self, target_w: float) -> bool:
        ref = self._reference_w()
        return ref is not None and abs(target_w - ref) <= self.deadband_w

    def _elapsed(self, now: float) -> float:
        if self.last_sent_time is None:
            return float("inf")
        return now - self.last_sent_time

    def request(self, target_w: float, now: float, *,
                user_initiated: bool = False) -> WearDecision:
        """Register a desired watt target and decide what to do with it.

        A ``dispatch`` decision only *intends* a write; the caller must call
        :meth:`note_committed` after the write succeeds (or :meth:`note_failed`
        if it does not) so the committed figure is recorded only on success.

        An operator edit (``user_initiated``) skips the deadband: the exact
        figure is wanted, and the in-flight write it is close to may yet be
        revoked or fail. It still honours the minimum interval and backoff.
        """
        if not user_initiated and self._within_deadband(target_w):
            # Converged back inside the deadband: nothing to write, and any
            # coalesced flush (or failed-write backoff) is no longer needed.
            self.pending_w = None
            self.retry_after = None
            return WearDecision(dispatch=False)

        if self._in_flight:
            # A write is already outstanding; coalesce the latest target.
            self.pending_w = target_w
            return WearDecision(dispatch=False, schedule_at=self.due_time())

        if self.retry_after is not None and now < self.retry_after:
            # A failed write is still backing off: update the pending target so
            # the latest wins, but do NOT fire an early duplicate before the
            # backoff expires.
            self.pending_w = target_w
            return WearDecision(dispatch=False, schedule_at=self.retry_after)

        if self._elapsed(now) >= self.min_interval_s:
            self._in_flight = True
            self._in_flight_w = target_w
            self.pending_w = None
            self.retry_after = None
            return WearDecision(dispatch=True, watts=target_w)

        # Inside the minimum interval: coalesce; latest target wins.
        self.pending_w = target_w
        return WearDecision(
            dispatch=False,
            schedule_at=self.last_sent_time + self.min_interval_s,
        )

    def due_time(self) -> float | None:
        """When a pending coalesced write becomes eligible, if any."""
        if self.pending_w is None:
            return None
        if self.last_sent_time is None:
            return None
        return self.last_sent_time + self.min_interval_s

    def must_wait(self, now: float) -> bool:
        """Whether the last confirmed commit is too recent to write again."""
        return (self.last_sent_time is not None
                and now + 1e-9 < self.last_sent_time + self.min_interval_s)

    def flush(self, now: float) -> WearDecision:
        """Fire a coalesced write if its interval has elapsed and none is in flight."""
        if self.pending_w is None or self._in_flight:
            return WearDecision(dispatch=False)
        if self.retry_after is not None and now + 1e-9 < self.retry_after:
            # Still inside the failed-write backoff; retry at its expiry.
            return WearDecision(dispatch=False, schedule_at=self.retry_after)
        due = self.due_time()
        if due is not None and now + 1e-9 < due:
            # Not yet eligible; ask to be called again at the due time.
            return WearDecision(dispatch=False, schedule_at=due)
        target = self.pending_w
        self._in_flight = True
        self._in_flight_w = target
        self.pending_w = None
        self.retry_after = None
        return WearDecision(dispatch=True, watts=target)

    def note_committed(self, watts: float, now: float) -> None:
        """Record a confirmed, successful commit at ``now``."""
        self.last_sent_w = watts
        self.last_sent_time = now
        self._in_flight = False
        self._in_flight_w = None
        self.retry_after = None

    def note_failed(self, watts: float, now: float,
                    retry_backoff_s: float = 0.0) -> None:
        """A dispatched write failed: do not record it; keep it pending to retry.

        Arms a bounded backoff (``retry_after = now + retry_backoff_s``) so that
        a poll/refresh arriving before it expires updates the pending target
        without firing an immediate duplicate write, and no committed timestamp
        is needed for :meth:`due_time` to key the retry flush off.
        """
        self._in_flight = False
        self._in_flight_w = None
        if self.pending_w is None:
            self.pending_w = watts
        self.retry_after = now + max(0.0, retry_backoff_s)

    def note_aborted(self) -> None:
        """A dispatched write was called off before it was sent.

        Nothing was committed and nothing failed: just stop treating it as in
        flight, so later requests and flushes can dispatch again.
        """
        self._in_flight = False
        self._in_flight_w = None

    def note_external_commit(self, watts: float, now: float) -> None:
        """Record a watt commit that happened outside the guard."""
        self.last_sent_w = watts
        self.last_sent_time = now
        self.pending_w = None
        self._in_flight = False
        self._in_flight_w = None
        self.retry_after = None
