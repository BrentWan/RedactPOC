"""Short-lived replay cache for verified worker tokens, with an injected clock.

The token identifier is the claim named by the policy (jti, or uti for Entra v2).

Process-local only: it does not protect across instances or restarts, so it is
defence in depth, not a substitute for a shared store. Fails closed when full.
"""

import threading

from worker_identity import MAX_CLOCK_SKEW_SECONDS, WorkerAuthenticationError


class ReplayGuard:
    def __init__(self, clock, max_entries=10_000):
        if not callable(clock) or not isinstance(max_entries, int) or isinstance(max_entries, bool) \
                or not 1 <= max_entries <= 1_000_000:
            raise ValueError("A clock and a bounded entry limit are required")
        self._clock, self._max = clock, max_entries
        self._seen = {}
        self._lock = threading.Lock()

    def check_and_record(self, worker):
        """Accept a verified token once; replays, a missing token id or a full cache are rejected."""
        token_id = getattr(worker, "token_id", None)
        if not isinstance(token_id, str) or not token_id:
            raise WorkerAuthenticationError("Invalid token")
        key = (worker.tenant_id, worker.object_id, token_id)
        with self._lock:
            now = self._clock()
            self._seen = {k: until for k, until in self._seen.items() if until > now}
            if key in self._seen:
                raise WorkerAuthenticationError("Token already used")
            if len(self._seen) >= self._max:
                raise WorkerAuthenticationError("Authentication unavailable")
            # Kept until the token (plus allowed skew) can no longer validate.
            self._seen[key] = worker.expires_at + MAX_CLOCK_SKEW_SECONDS
