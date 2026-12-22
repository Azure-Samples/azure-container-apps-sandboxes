"""Pure reconciliation decisions. No cloud dependencies."""
import threading
import time

# A listener needs a few seconds to come online after provisioning. Until this sandbox age, an offline
# agent counts as starting, so the next pass does not create a second worker for the same job.
STARTUP_GRACE_SECONDS = 90


class LeaseLost(RuntimeError):
    """This pass no longer owns the pool and must stop making changes."""


class LeaseClock:
    """Local view of lease ownership that fails closed.

    Validity is measured from *before* each acquire/renew request, on the monotonic clock, minus a
    safety margin. A renewal that stalls or keeps failing therefore stops mutations before the
    lease can expire remotely and be taken by another activity. Loss is final: once guard() has
    failed, a renewal that completes late cannot make this pass an owner again.
    """
    def __init__(self, started, duration=60, margin=15, now=time.monotonic):
        self._now, self._valid_for = now, duration - margin
        self._until = started + self._valid_for
        self._lost = False
        self._lock = threading.Lock()

    def renewed(self, started):
        with self._lock:
            self._until = started + self._valid_for

    def lose(self):
        self._lost = True

    def guard(self):
        with self._lock:
            if self._now() >= self._until:
                self._lost = True
            lost = self._lost
        if lost:
            raise LeaseLost('Controller lease lost')


def is_pending(job):
    # Match the KEDA queue API's unfinished and not-yet-received semantics.
    return job.get('result') is None and not job.get('finishTime') and not job.get('receiveTime')


def busy(agent):
    return bool(agent and agent.get('assignedRequest'))


def completed(agent):
    return bool(agent and agent.get('lastCompletedRequest') and not busy(agent))


def available(agent, draining, age):
    # A sandbox without a registration, or whose listener never came online, cannot take a job.
    if not agent or draining or busy(agent) or completed(agent):
        return False
    return agent.get('status', '').lower() == 'online' or age < STARTUP_GRACE_SECONDS


def count_to_create(pending, ready, existing, maximum):
    return max(0, min(pending - ready, maximum - existing))


def cleanup_reason(age, agent, idle_seconds, max_seconds, pending):
    if age >= max_seconds:
        return 'hard-lifetime'
    if busy(agent):
        return None
    if completed(agent):
        # Wait for run.sh --once to exit before removing a successful build worker.
        return 'completed' if agent.get('status', '').lower() == 'offline' else None
    if age >= idle_seconds and (not agent or agent.get('status', '').lower() == 'offline' or pending == 0):
        return 'idle-or-bootstrap-timeout'
    # A job with unmatched demands must not leave workers up indefinitely.
    if age >= idle_seconds and agent and not busy(agent):
        return 'idle-or-unmatched-demands'
    return None
