# SPDX-License-Identifier: AGPL-3.0-only
"""Best-effort wakeups for the elected release packet watcher.

The notification is only a hint: the release role and all merge proofs are
checked again by the ordinary fenced release pass. The timer is the fallback.
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading

from . import storage

CHANNEL = "ameesh_packet_ci"


def emit(db):
    storage.of(db).wakeups.notify(CHANNEL, json.dumps({"namespace": db.cfg.schema}))


def receive(cfg, item):
    if item.get("channel") != CHANNEL:
        return False
    try:
        payload = item.get("payload")
        if not isinstance(payload, str) or len(payload) > 1024:
            return False
        return json.loads(payload) == {"namespace": cfg.schema}
    except (ValueError, RecursionError):
        return False


class Service:
    def __init__(self, cfg, stop):
        self.cfg = cfg
        self.stop = stop
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name="packet-ci", daemon=True)

    def start(self):
        self.thread.start()

    def event(self, item):
        if not self.stop.is_set() and receive(self.cfg, item):
            self.wake.set()
            return True
        return False

    def shutdown(self):
        self.wake.set()

    def _run(self):
        while not self.stop.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.stop.is_set():
                break
            try:
                subprocess.run([sys.executable, "-m", "ameesh", "release",
                                "packet-watch", "--ci-notification"],
                               check=False)
            except OSError as exc:
                # The ordinary periodic passage remains the recovery path.
                logging.getLogger(__name__).warning("packet CI wake-up failed: %s", exc)
