# SPDX-License-Identifier: AGPL-3.0-only
import socket
import threading
import unittest

from ameesh.mediated_relay_heartbeat import SeatHeartbeat


class SeatHeartbeatTest(unittest.TestCase):
    def test_stream_keeps_renewing_until_closed(self):
        calls = []
        renewed = threading.Condition()

        def renew():
            with renewed:
                calls.append(1)
                renewed.notify_all()
            return True

        # ttl=0.6 gives each renewal a ttl/6 = 0.1 s deadline: with ttl=0.09
        # the 15 ms deadline expired on a loaded runner before the `attempt`
        # thread was scheduled, and the watchdog stopped after two renewals.
        with SeatHeartbeat(renew=renew, ttl=0.6) as lease:
            # Wait for the renewals with a deadline: a fixed sleep only leaves
            # one interval of margin and fails when the runner is loaded.
            with renewed:
                renewed.wait_for(lambda: len(calls) >= 3, timeout=5)
            self.assertGreaterEqual(len(calls), 3)
            self.assertFalse(lease.lost.is_set())
            watchdog = lease._thread
        count = len(calls)
        # `__exit__` stops then joins the watchdog. Waiting for that join,
        # rather than a fixed sleep, proves no later renewal cycle can start.
        watchdog.join(timeout=2)
        self.assertFalse(watchdog.is_alive())
        self.assertEqual(len(calls), count)

    def test_failed_or_stalled_renewal_shuts_down_socket(self):
        for stalled in (False, True):
            with self.subTest(stalled=stalled):
                unblock = threading.Event()
                left, right = socket.socketpair()
                try:
                    right.settimeout(1)
                    def renew():
                        if stalled:
                            unblock.wait(1)
                        return False
                    # Attach before the watchdog starts: entering first let a
                    # loaded runner fail the first renewal (ttl/3 = 20 ms)
                    # before attach(), which then rightly returned False.
                    lease = SeatHeartbeat(renew=renew, ttl=0.06)
                    self.assertTrue(lease.attach(left))
                    with lease:
                        self.assertEqual(right.recv(1), b'')
                        self.assertTrue(lease.lost.is_set())
                finally:
                    unblock.set()
                    left.close()
                    right.close()

    def test_attach_after_loss_cannot_send(self):
        left, right = socket.socketpair()
        try:
            with SeatHeartbeat(renew=lambda: False, ttl=0.03) as lease:
                self.assertTrue(lease.lost.wait(1))
                self.assertFalse(lease.attach(left))
                right.settimeout(1)
                self.assertEqual(right.recv(1), b'')
        finally:
            left.close()
            right.close()
