"""Pure reconciliation decisions. No cloud dependencies."""

def is_pending(job):
    # Match the KEDA queue API's unfinished and not-yet-received semantics.
    return job.get('result') is None and not job.get('finishTime') and not job.get('receiveTime')


def busy(agent):
    return bool(agent and agent.get('assignedRequest'))


def completed(agent):
    return bool(agent and agent.get('lastCompletedRequest') and not busy(agent))


def count_to_create(pending, available, existing, maximum):
    return max(0, min(pending - available, maximum - existing))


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
