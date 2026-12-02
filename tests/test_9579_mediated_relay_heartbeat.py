# SPDX-License-Identifier: AGPL-3.0-only
import socket
import threading
import time
import unittest

from ameesh.mediated_relay_heartbeat import SeatHeartbeat


class SeatHeartbeatTest(unittest.TestCase):
    def test_stream_keeps_renewing_until_closed(self):
        calls = []
        with SeatHeartbeat(renew=lambda: calls.append(1) or True, ttl=0.09) as lease:
            time.sleep(0.13)
            self.assertGreaterEqual(len(calls), 3)
            self.assertFalse(lease.lost.is_set())
        count = len(calls)
        time.sleep(0.06)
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
                    with SeatHeartbeat(renew=renew, ttl=0.06) as lease:
                        self.assertTrue(lease.attach(left))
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
