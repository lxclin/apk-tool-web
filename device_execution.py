"""Serialize foreground-changing workflows within one desktop tool instance.

The GUI uses one selected device for these workflows. Read-only install polling
and downloads stay concurrent; startup probes use a nonblocking lease.
"""
from contextlib import contextmanager
import threading


class DeviceExecution:
    def __init__(self):
        self._lock = threading.RLock()

    def run(self, worker):
        # Reentrant because a precheck worker may call a startup probe itself.
        with self._lock:
            return worker()

    @contextmanager
    def try_hold(self):
        acquired = self._lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                self._lock.release()


def execution_for(owner):
    """One gate shared by all workers of the same selected-device GUI."""
    return owner.__dict__.setdefault('_device_execution_gate', DeviceExecution())


def run_device_workflow(owner, worker):
    return execution_for(owner).run(worker)
