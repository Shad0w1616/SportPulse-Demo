"""Transport contract and an explicitly guarded, non-network test adapter."""

from threading import Lock
from typing import Protocol

from app.delivery.queue import Result


class Adapter(Protocol):
    # A future real adapter must enforce a bounded I/O timeout shorter than the
    # lease, and return retry ONLY for a definite refusal (e.g. HTTP 429).
    def send(self, payload: dict) -> Result: ...


class RecordingAdapter:
    """Fictional recipient fixture; never creates an outbound connection."""

    channels = ("email",)

    def __init__(self, engine, *, app_env, outcomes=()):
        if app_env != "test" or not (engine.url.database or "").endswith("_test"):
            raise ValueError("The recording adapter requires an isolated test database")
        self.outcomes = list(outcomes)
        self.accepted = {}
        self.calls = 0
        self.lock = Lock()

    def send(self, payload):
        with self.lock:
            self.calls += 1
            key = payload["idempotency_key"]
            if key in self.accepted:
                return Result("sent")
            result = self.outcomes.pop(0) if self.outcomes else Result("sent")
            if result.outcome == "sent":
                self.accepted[key] = payload
            return result
