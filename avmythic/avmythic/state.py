"""Task-polling state machine and dead-beacon detection.

The problem this fixes: the agent (LLM) must neither hang on a task that will
never complete (beacon silent, a component down) nor spend its own cycles
polling. So the tool itself owns the wait: a background process in the pod runs
the poll loop and ends it based on beacon LIVENESS rather than a single fixed
timeout. The "is the task alive or dead" decision is a pure function with no
network and no filesystem access, so it is easy to cover with edge-case tests.

Canonical task states (written to the spool by the background process, read by
the agent):
  SUBMITTED   - issued, beacon has not picked it up yet.
  RUNNING     - beacon picked it up, task is executing.
  DONE        - completed successfully, output available.
  ERRORED     - Mythic marked the task as errored.
  UNREACHABLE - beacon not responding (overdue check-in or callback inactive)
                and nobody can pick the task up - terminal, we do NOT keep
                waiting.
  TIMED_OUT   - absolute wait ceiling reached (beacon alive but too slow) - a
                backstop so nothing hangs forever.
"""

from __future__ import annotations

import json

SUBMITTED = "submitted"
RUNNING = "running"
DONE = "done"
ERRORED = "errored"
UNREACHABLE = "unreachable"
TIMED_OUT = "timed_out"

TERMINAL_STATES = frozenset({DONE, ERRORED, UNREACHABLE, TIMED_OUT})

# Mythic statuses in which the task is NOT yet picked up by the beacon (queued).
# While the task sits in one of these and the beacon is silent, that is the
# signature of a "dead" task. Once the status moves past this set the task is
# picked up and is no longer considered dead (execution may be long by itself -
# that is not death).
_UNPICKED_STATUSES = frozenset({"", "submitted", "preprocessing", "delegating"})


def is_terminal(state: str) -> bool:
    return state in TERMINAL_STATES


def parse_sleep_info(raw: object) -> tuple[int | None, int | None]:
    """Extract (interval, jitter_%) from Mythic callback.sleep_info.

    sleep_info is a JSON string whose shape depends on the C2 profile
    (http/websocket/...), so we do not bind to a profile-specific key: we find
    the first dict that contains 'interval'. If it does not parse we return
    (None, None): the liveness threshold then falls back to the floor rather than
    the beacon interval.
    """
    if raw is None:
        return None, None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None, None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return None, None
    else:
        data = raw

    def walk(node: object) -> tuple[int | None, int | None]:
        if isinstance(node, dict):
            if "interval" in node:
                interval = _as_int(node.get("interval"))
                jitter = _as_int(node.get("jitter"))
                if interval is not None:
                    return interval, jitter
            for value in node.values():
                found = walk(value)
                if found[0] is not None:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = walk(value)
                if found[0] is not None:
                    return found
        return None, None

    return walk(data)


def _as_int(value: object) -> int | None:
    try:
        if isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def dead_threshold(
    interval: int | None,
    jitter_pct: int | None,
    *,
    factor: float,
    floor: int,
) -> float:
    """Check-in overdue threshold (s) past which the beacon is treated as dead.

    If the beacon sleep interval is known, the threshold is the interval (with
    jitter) times a safety factor: one or two missed check-ins are not death yet,
    but a multiple overrun is. If the interval is unknown, use a fixed floor. The
    floor is always the lower bound, so a fast beacon (sleep=1-2 s) is not flagged
    dead by network jitter.
    """
    if interval is None or interval <= 0:
        return float(floor)
    base = interval * (1 + max(0, jitter_pct or 0) / 100.0)
    return max(float(floor), base * factor)


def decide_state(
    *,
    status: str,
    completed: bool,
    picked: bool,
    callback_active: bool | None,
    seconds_since_checkin: float | None,
    dead_threshold: float,
    elapsed: float,
    max_total: float,
) -> str:
    """Decide the task state from a Mythic snapshot. Pure function.

    Terminal precedence: error and success outweigh liveness (a completed task is
    returned even if the beacon later dies); beacon death outweighs the absolute
    ceiling (do not wait on a clearly dead task until the backstop expires).

    `picked` - "the task was seen picked up at least once": the status once moved
    past the queue. Passed in as a sticky flag so a transient status regression
    does not reset the picked-up mark.
    """
    s = (status or "").strip().casefold()

    if "error" in s:
        return ERRORED
    if completed:
        return DONE

    picked_now = picked or s not in _UNPICKED_STATUSES

    # Dead-beacon detection only matters while the task is still unpicked: a
    # picked-up task executes on the host and no longer depends on beacon
    # check-ins.
    if not picked_now:
        if callback_active is False:
            return UNREACHABLE
        if seconds_since_checkin is not None and seconds_since_checkin > dead_threshold:
            return UNREACHABLE

    if elapsed >= max_total:
        return TIMED_OUT

    return RUNNING if picked_now else SUBMITTED
