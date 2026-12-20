import sys
import time
import unittest
from unittest.mock import patch

import server
from phone_access import Tunnel


class PhoneLink(unittest.TestCase):
    def test_startup_logs_counts_without_device_or_network_details(self):
        with patch.object(server, "st", {}), patch("builtins.print") as log, \
                patch.object(server, "discover", side_effect=[{"private": {"ip": "127.0.0.1"}}, OSError("private.local")]):
            server.wake()
            server.wake()
        self.assertNotIn("127.0.0.1", str(log.call_args_list))
        self.assertNotIn("private", str(log.call_args_list))

    def test_new_network_refreshes_fallback(self):
        with patch.object(server, 'PHONE_IP', 'http://10.1.1.1:8765'), patch.object(server, 'PHONE', 'old'), \
             patch.object(server.socket, 'socket') as sock, patch.object(server.socket, 'gethostbyname', side_effect=OSError):
            sock.return_value.__enter__.return_value.getsockname.return_value = ('10.1.1.2', 0)
            server.refresh_phone_address()
            self.assertEqual(server.PHONE_IP, f'http://10.1.1.2:{server.PORT}')
            self.assertEqual(server.PHONE, server.PHONE_IP)

    def test_unexpected_tunnel_error_retries(self):
        with patch.object(Tunnel, "connect", side_effect=[RuntimeError(), SystemExit()]) as connect:
            tunnel = Tunnel(None, 0)
            try:
                tunnel.configure(True)
                tunnel.worker.join(2)
                self.assertEqual(connect.call_count, 2)
            finally:
                tunnel.close()

    def test_lost_tunnel_restarts(self):
        # Local child only. Never resolve SSH tools or open a socket.
        with patch.object(Tunnel, 'command', return_value=[sys.executable, '-c',
                'import time; print("1: https://" + "a"*26 + ".srv.us/", flush=True); time.sleep(20)']):
            tunnel = Tunnel(None, 0)
            try:
                tunnel.configure(True)
                for previous in (None, 'kill'):
                    if previous:
                        child = tunnel.process
                        child.kill()
                    until = time.monotonic() + 3
                    while time.monotonic() < until:
                        if tunnel.url and (not previous or tunnel.process is not child):
                            break
                        time.sleep(.02)
                    else:
                        self.fail("No replacement tunnel within three seconds")
            finally:
                tunnel.close()
