"""Phone address checks without network access."""
from collections import deque
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPResponse
import gzip
import json
import socket
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import server


class PhoneChecks(unittest.TestCase):
    def test_local_and_ip_fallback(self):
        with patch.object(server.socket, 'gethostname', return_value='test-computer.example'), patch.object(server.socket, 'gethostbyname', return_value='10.0.0.2') as resolve:
            self.assertEqual(server.phone_address('10.0.0.2'), f'http://test-computer.local:{server.PORT}')
            resolve.assert_called_once_with('test-computer.local')
        with patch.object(server.socket, 'gethostbyname', side_effect=OSError):
            self.assertEqual(server.phone_address('10.0.0.2'), f'http://10.0.0.2:{server.PORT}')


class AnywhereChecks(unittest.TestCase):
    origin = 'https://abcdefghijklmnopqrstuvwxya.srv.us'

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tunnel = SimpleNamespace(url=self.origin, error='', configure=lambda *_: None)
        stack.enter_context(patch.multiple(server, phone_tunnel=self.tunnel, phone_enabled=True,
                                          phone_secret=server.secrets.token_urlsafe(32), phone_multiple=False,
                                          phone_device='', phone_seen={}, phone_failures=deque(), phone_asks=deque(),
                                          ask_on=True))
        self.save = stack.enter_context(patch.object(server, 'save', return_value=True))

    def call(self, path, *, public=True, host=None, cookie='', headers=None, body=None, method=None):
        """Run the real HTTP parser and handler over a local socket pair."""
        client, peer = socket.socketpair()
        def serve():
            with peer:
                handler = server.PhoneHandler if public else server.H
                handler(peer, ('127.0.0.1', 0), SimpleNamespace(public=public))
        with client:
            client.settimeout(3)
            thread = Thread(target=serve)
            thread.start()
            try:
                data = b'' if body is None else json.dumps(body).encode()
                method = method or ('GET' if body is None else 'POST')
                host = host or (self.origin.removeprefix('https://') if public else 'lights.local')
                request = [f'{method} {path} HTTP/1.1', f'Host: {host}', 'Connection: close']
                if cookie:
                    request.append('Cookie: ' + cookie)
                if body is not None:
                    request += ['Content-Type: application/json', f'Content-Length: {len(data)}']
                request.extend(headers or [])
                client.sendall(('\r\n'.join(request) + '\r\n\r\n').encode() + data)
                response = HTTPResponse(client)
                response.begin()
                return response.status, response.headers, response.read()
            finally:
                thread.join(timeout=3)

    @property
    def link(self):
        return '/phone/' + server.invite_secret(server.phone_secret)

    def pair(self):
        status, headers, _ = self.call(self.link)
        self.assertEqual(status, 200)
        return headers['Set-Cookie'].split(';', 1)[0]

    def test_tunnel_requires_link_or_cookie_for_pages_assets_and_methods(self):
        for path in ('/', '/api/state', '/api/phone-status', '/manifest.json', '/phone-worker.js',
                     '/phone-offline', '/vendor/qrcode.min.js'):
            self.assertEqual(self.call(path)[0], 403, path)
        # Home Screen icons load without the cookie, or iOS shows a letter; only on the tunnel's own host
        for path in ('/docs/icon-192.png', '/docs/apple-touch-icon.png', '/apple-touch-icon.png', '/apple-touch-icon-precomposed.png'):
            status, headers, body = self.call(path)
            self.assertEqual((status, headers['Content-Type'], body[:4]), (200, 'image/png', b'\x89PNG'), path)
        self.assertEqual(self.call('/apple-touch-icon.png', host='evil.example')[0], 403)
        self.assertEqual(self.call('/apple-touch-icon.png', public=False)[0], 200)
        self.assertEqual(self.call('/phone/wrong')[0], 403)
        self.assertEqual(self.call('/', method='HEAD')[0], 403)
        self.assertEqual(self.call('/', host='localhost', headers=['X-Forwarded-Host: ' + self.origin])[0], 403)
        status, headers, _ = self.call(self.link)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        for option in ('Secure', 'HttpOnly', 'SameSite=Lax', 'Path=/'):
            self.assertIn(option, headers['Set-Cookie'])
        self.assertEqual(self.call('/manifest.json', cookie=headers['Set-Cookie'].split(';', 1)[0])[0], 200)

    def test_remote_fallback_documents_keep_status_and_assets_protected(self):
        old = self.link
        cookie = self.pair()
        for path in ('/phone-offline', '/phone-worker.js', '/api/phone-status'):
            status, headers, body = self.call(path, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(headers['X-Lights-Response'], '1')
            self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn(b'data-status="offline"', self.call('/phone-offline', cookie=cookie)[2])
        self.assertIn(b'data-status="in-use"', self.call(old)[2])
        server.set_phone_access({'rotate': True})
        self.assertIn(b'data-status="replaced"', self.call(old)[2])
        self.assertIn(b'data-status="replaced"', self.call('/', cookie=cookie)[2])
        server.set_phone_access({'enabled': False})
        self.assertIn(b'data-status="off"', self.call('/', cookie=cookie)[2])
        self.assertEqual(self.call('/api/phone-status', cookie=cookie)[0], 403)

    def test_home_wifi_page_is_stamped_too(self):
        # the Mac app and home Wi-Fi phones must also reload when index.html changes
        status, _, page = self.call('/', public=False)
        self.assertEqual(status, 200)
        shell = self.call('/api/state', public=False)[1]['X-Lights-Shell']
        self.assertIn(f'data-shell="{shell}"'.encode(), page)

    def test_paired_shell_revalidation_and_gzip(self):
        cookie = self.pair()
        status, plain, page = self.call('/', cookie=cookie, headers=['Accept-Encoding: *;q=1, gzip;q=0'])
        self.assertEqual(status, 200)
        self.assertNotIn('Content-Encoding', plain)
        status, zipped, body = self.call('/', cookie=cookie, headers=['Accept-Encoding: gzip'])
        self.assertEqual(status, 200)
        self.assertEqual(zipped['Vary'], 'Accept-Encoding')
        self.assertEqual(zipped['Content-Encoding'], 'gzip')
        self.assertEqual(gzip.decompress(body), page)
        self.assertNotEqual(zipped['ETag'], plain['ETag'])
        shell = self.call('/api/state', cookie=cookie)[1]['X-Lights-Shell']
        self.assertIn(f'data-shell="{shell}"'.encode(), page)
        conditional = ['Accept-Encoding: gzip', f"If-None-Match: W/{zipped['ETag']}"]
        status, cached, body = self.call('/', cookie=cookie, headers=conditional)
        self.assertEqual((status, body), (304, b''))
        self.assertEqual(cached['Cache-Control'], 'private, no-cache')
        self.assertEqual(cached['X-Lights-Response'], '1')
        self.assertEqual(self.call('/', cookie=cookie, headers=conditional[1:])[0], 200)
        self.assertEqual(self.call('/', headers=conditional)[0], 403)
        server.set_phone_access({'rotate': True})
        self.assertEqual(self.call('/', cookie=cookie, headers=conditional)[0], 403)

    def test_remote_views_keep_pairing_and_network_details_local(self):
        cookie = self.pair()
        device = dict(name="Lamp", sku="H805D", ip="127.0.0.1")
        state = dict(server.DEFAULT, history=[], frame=[], error="send: 127.0.0.1", said="private answer")
        with patch.multiple(server, lights={"a": device}, st={"a": state}, schedule={}, found={},
                            PHONE="private.local", PHONE_IP="127.0.0.1", location=[12.34, 56.78]), \
                patch.object(server, "push"):
            local = json.loads(self.call("/api/state", public=False)[2])
            self.assertTrue(local["phone_access"]["link"].endswith(self.link))
            for path, data in (("/api/state", None), ("/api/set", {"light":"a", "settings":{"on":False}})):
                status, _, raw = self.call(path, cookie=cookie, body=data)
                self.assertEqual(status, 200)
                view = json.loads(raw)
                self.assertEqual(view["lights"]["a"]["name"], "Lamp")
                for private in (self.link, "private.local", "127.0.0.1", "private answer"):
                    self.assertFalse(private.encode() in raw, path)
            self.assertIs(json.loads(self.call("/api/schedule", cookie=cookie)[2])["location"], True)

    def test_state_forecasts_only_the_selected_animated_light(self):
        cookie = self.pair()
        devices = {k: {"name": k, "sku": "H805D"} for k in ("a", "b")}
        states = {k: dict(server.DEFAULT, history=[], frame=[], error=None) for k in devices}
        headers = ["Accept-Encoding: gzip"]
        with patch.multiple(server, lights=devices, st=states, paused=set()):
            for selection, expected in (("all", "a"), ("b", "b")):
                status, response, body = self.call('/api/state?light=' + selection, cookie=cookie, headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(response["Content-Encoding"], "gzip")
                data = json.loads(gzip.decompress(body))
                self.assertEqual(data["preview"]["light"], expected)
                self.assertNotIn("preview", data["lights"]["a"])
                self.assertNotIn("preview", data["lights"]["b"])
            states["b"]["effect"] = "solid"
            _, _, body = self.call('/api/state?light=b', cookie=cookie)
            self.assertNotIn("preview", json.loads(body))

    def test_first_device_and_multi_device_enrollment(self):
        self.assertEqual(self.call(self.link, headers=['Sec-Purpose: prefetch'])[0], 503)
        self.assertFalse(server.phone_device)
        first = self.pair()
        self.assertEqual(self.call(self.link, cookie=first)[0], 200)
        status, headers, body = self.call(self.link)
        self.assertEqual(status, 403)
        self.assertIn(b'This link is in use', body)
        self.assertNotIn('Set-Cookie', headers)
        self.assertEqual(self.call('/api/phone-access', public=False, body={'multiple': True})[0], 200)
        second = self.pair()
        self.assertNotEqual(first, second)
        self.assertEqual(self.call('/api/state', cookie=first)[0], 200)
        self.assertEqual(self.call('/api/state', cookie=second)[0], 200)
        self.assertEqual(len(server.phone_seen), 2)
        self.assertEqual(self.call('/api/phone-access', public=False, body={'multiple': False})[0], 200)
        self.assertEqual(self.call('/api/state', cookie=first)[0], 200)
        self.assertEqual(self.call('/api/state', cookie=second)[0], 403)

    def test_concurrent_open_only_pairs_one_device(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as threads:
            statuses = list(threads.map(lambda _: self.call(self.link)[0], range(2)))
        self.assertCountEqual(statuses, [200, 403])
        self.save.assert_called_once()

    def test_rotation_invalidates_link_and_sessions_and_keeps_origin(self):
        old_url, cookie = self.link, self.pair()
        self.assertEqual(self.call('/api/phone-access', cookie=cookie, body={'rotate': True})[0], 403)
        status, _, response = self.call('/api/phone-access', public=False, body={'rotate': True})
        self.assertEqual(status, 200)
        self.assertIn(self.origin.encode(), response)
        self.assertNotEqual(self.link, old_url)
        self.assertEqual(self.call(old_url)[0], 403)
        self.assertEqual(self.call('/api/state', cookie=cookie)[0], 403)
        new_cookie = self.pair()
        self.assertEqual(self.call(old_url, cookie=new_cookie)[0], 403)
        self.assertEqual(self.call('/api/state', cookie=new_cookie)[0], 200)
        self.assertEqual(self.call('/api/phone-access', public=False, body={'enabled': False})[0], 200)
        self.assertEqual(self.call('/api/state', cookie=new_cookie)[0], 403)
        self.assertEqual(self.call('/api/state', public=False)[0], 200)

    def test_rotation_revokes_a_reused_http_connection(self):
        cookie = self.pair()
        client, peer = socket.socketpair()
        host = self.origin.removeprefix('https://')
        def serve():
            with peer:
                server.PhoneHandler(peer, ('127.0.0.1', 0), SimpleNamespace(public=True))
        conn = HTTPConnection(host)
        conn.sock = client
        client.settimeout(3)
        worker = Thread(target=serve)
        worker.start()
        try:
            conn.request('GET', '/api/state', headers={'Cookie': cookie})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertFalse(response.will_close)
            response.read()
            server.set_phone_access({'rotate': True})
            conn.request('GET', '/api/state', headers={'Cookie': cookie})
            response = conn.getresponse()
            self.assertEqual(response.status, 403)
            self.assertTrue(response.will_close)
            response.read()
        finally:
            conn.close()
            worker.join(timeout=3)

    def test_ask_undo_follows_the_answer_once_even_after_switching_tabs(self):
        cookie = self.pair()
        with patch.multiple(server, lights={}, st={}, schedule={}, paused=set(), chat={"turns": [], "at": 0}), \
                patch.object(server, "ask_claude", return_value=dict(say="Done", actions=[
                    dict(type="set", target="a", settings=dict(effect="fire"))])):
            for k in ("a", "b"):
                server.add_light(k, k, "H805D", "127.0.0.1")
                server.push(k, {"effect": "shimmer"})
            def ask():
                status, _, raw = self.call("/api/ask", cookie=cookie, body={"light":"b", "text":"Change A"})
                self.assertEqual(status, 200)
                return {"light":"b", "ask_undo":json.loads(raw)["ask_undo"]}
            def undo(body):
                return self.call("/api/undo", cookie=cookie, body=body)[0]
            first = ask()
            self.assertEqual(undo(first), 200)
            self.assertEqual(undo(first), 400)
            self.assertEqual([server.st[k]["effect"] for k in ("a", "b")], ["shimmer", "shimmer"])
            second = ask()
            server.push("a", {"effect":"wave"})
            self.assertEqual(undo(second), 400)
            self.assertEqual(server.st["a"]["effect"], "wave")

    def test_ask_protected_and_lan_still_works(self):
        with patch.object(server, 'ask_keys', return_value=[]), patch.object(server, 'ask_claude', side_effect=ValueError('Ask reached')) as ask:
            payload = {'text': 'A wave', 'light': 'all'}
            self.assertEqual(self.call('/api/ask', body=payload)[0], 403)
            self.assertEqual(self.call('/api/ask', cookie='fake=bad', body=payload)[0], 403)
            ask.assert_not_called()
            cookie = self.pair()
            self.assertEqual(self.call('/api/ask', cookie=cookie, body=payload, headers=['Origin: https://other.example'])[0], 403)
            self.assertEqual(self.call('/api/ask', cookie=cookie, body=payload, headers=['Transfer-Encoding: chunked'])[0], 403)
            ask.assert_not_called()
            for _ in range(6):
                status, _, body = self.call('/api/ask', cookie=cookie, body=payload, headers=['Origin: ' + self.origin])
                self.assertEqual(status, 400)
                self.assertIn(b'Ask reached', body)
            self.assertEqual(self.call('/api/ask', cookie=cookie, body=payload)[0], 429)
            self.assertEqual(self.call('/api/ask', public=False, body=payload)[0], 400)
            self.assertEqual(ask.call_count, 7)

    def test_bad_attempts_are_throttled_without_blocking_paired_phone(self):
        session = self.pair()
        with patch.object(server.time, 'monotonic', return_value=100):
            for _ in range(15):
                self.assertEqual(self.call('/phone/wrong')[0], 403)
            self.assertEqual(len(server.phone_failures), 12)
            self.assertEqual(self.call(self.link)[0], 403)
            self.assertEqual(self.call('/api/state', cookie=session)[0], 200)
        with patch.object(server.time, 'monotonic', return_value=111):
            self.assertIn(b'This link is in use', self.call(self.link)[2])

    def reason(self, path, **kw):
        status, _, body = self.call(path, **kw)
        self.assertEqual(status, 403, path)
        return body.split(b'data-status="', 1)[1].split(b'"', 1)[0].decode()

    def test_prefetch_gets_no_page_then_the_real_tap_pairs(self):
        for purpose in ('Sec-Purpose: prefetch', 'Sec-Purpose: prefetch;prerender', 'Purpose: prefetch'):
            status, headers, body = self.call(self.link, headers=[purpose])
            self.assertEqual((status, body), (503, b''))
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertNotIn('Set-Cookie', headers)
        self.assertEqual(len(server.phone_failures), 0)
        cookie = self.pair()
        self.assertEqual(self.call('/api/state', cookie=cookie)[0], 200)

    def test_each_failure_names_its_real_reason(self):
        good = self.link
        self.assertEqual(self.reason(good[:-5]), 'broken')  # a cut-off paste
        self.assertEqual(self.reason('/phone/not-a-link'), 'broken')
        self.assertEqual(self.reason('/'), 'unlinked')
        cookie = self.pair()
        self.assertEqual(self.reason(good), 'in-use')
        server.set_phone_access({'rotate': True})
        self.assertEqual(self.reason(good), 'replaced')
        self.assertEqual(self.reason('/', cookie=cookie), 'replaced')
        self.assertEqual(self.reason('/phone/other'), 'broken')
        with patch.object(server.time, 'monotonic', return_value=500):
            server.phone_failures.clear()
            for _ in range(12):
                self.call('/phone/wrong')
            self.assertEqual(self.reason(self.link), 'wait')
        server.set_phone_access({'enabled': False})
        self.assertEqual(self.reason(self.link), 'off')

    def test_replaced_link_survives_a_restart(self):
        import tempfile, pathlib
        old = self.link
        server.set_phone_access({'rotate': True})
        saved = {'_phone_access': {'enabled': True, 'secret': server.phone_secret, 'old': server.phone_old_link}}
        with tempfile.TemporaryDirectory() as folder, patch.object(server, 'phone_old_link', ''):
            self.assertEqual(self.reason(old), 'broken')
            path = pathlib.Path(folder, 'state.json')
            path.write_text(json.dumps(saved))
            with patch.object(server, 'SAVE', path):
                server.load()
            self.assertEqual(self.reason(old), 'replaced')

    def test_status_page_shows_steps_without_a_button(self):
        page = server.phone_status_page('broken').decode()
        self.assertNotIn('Show QR steps', page)
        self.assertIn('steps.hidden = false', page)
