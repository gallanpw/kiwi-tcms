"""In-process reservations shared by run imports and syncs."""
from threading import Lock

_active = {}
_lock = Lock()


class RunOperation:
    def __init__(self, url, *, sync=False, writing=False):
        self.key = (url.project, url.id)
        self.sync = sync
        self.writing = writing
        self.started = self.released = False

    def reserve(self):
        """Reserve this run and return any conflicting operation."""
        with _lock:
            operations = _active.setdefault(self.key, set())
            # Preserve concurrent import previews. A sync needs a stable import snapshot.
            for op in operations:
                if self.sync or op.sync or (self.writing and op.writing):
                    return op
            operations.add(self)
            return None

    def _release(self):
        self.released = True
        _active[self.key].remove(self)
        if not _active[self.key]:
            del _active[self.key]

    def cancel_pending(self):
        with _lock:
            if not self.started:
                self._release()

    def run(self, work):
        with _lock:
            if self.released:
                return  # The caller was cancelled before this worker took ownership.
            self.started = True
        try:
            work()
        finally:
            with _lock:
                self._release()
