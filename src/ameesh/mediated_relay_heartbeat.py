# SPDX-License-Identifier: AGPL-3.0-only
"""Bound the lifetime of an upstream stream to its database seat lease."""
from __future__ import annotations

import socket
import threading
import time


class SeatHeartbeat:
    """Stop the upstream socket if a renewal fails or stops responding.

    Each renewal uses its own database connection. The watchdog never waits on
    an unbounded database call: a stalled renewal loses its right to stream.
    """
    def __init__(self, *, renew, ttl):
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 0 < ttl < float('inf'):
            raise ValueError('invalid seat lease TTL')
        self.renew = renew
        self.interval = ttl / 3
        # Keep a margin even if the previous renewal completed slowly.
        self.timeout = ttl / 6
        self.stop = threading.Event()
        self.lost = threading.Event()
        self._lock = threading.Lock()
        self._socket = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self._thread.join(timeout=1)

    def attach(self, sock):
        with self._lock:
            self._socket = sock
            if self.lost.is_set():
                self._shutdown(sock)
                return False
            return True

    @staticmethod
    def _shutdown(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _interrupt(self):
        with self._lock:
            self.lost.set()
            self._shutdown(self._socket)

    def _run(self):
        while not self.stop.wait(self.interval):
            done = threading.Event()
            result = []
            def attempt():
                try:
                    result.append(self.renew() is True)
                except Exception:
                    result.append(False)
                finally:
                    done.set()
            threading.Thread(target=attempt, daemon=True).start()
            deadline = time.monotonic() + self.timeout
            while not done.is_set():
                if self.stop.wait(min(0.05, max(0, deadline - time.monotonic()))):
                    return
                if time.monotonic() >= deadline:
                    self._interrupt()
                    return
            if not result[0]:
                self._interrupt()
                return
