"""Real UDP on loopback, with a paced drawing between two different length strings."""
import base64
import json
import socket
import time
import unittest
from unittest.mock import patch

import server as app


class Playback(unittest.TestCase):
    def test_wire_matches_forecast(self):
        devices = {"a": ("H805D", 132), "drawing": ("H705B", 72), "b": ("H805D", 48)}
        lights = {k: dict(sku=sku, bulbs=n, ip="127.0.0.1") for k, (sku, n) in devices.items()}
        states = {k: dict(app.DEFAULT, effect="smoothwave") for k in devices}
        heard = []
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx, patch.multiple(
                app, lights=lights, st=states, paused=set(), resting=False, lan_asked=True,
                DRY=False, sent_at={}, GAMMA={}):
            rx.bind(("127.0.0.1", 0))
            rx.settimeout(.2)
            wire = app.sock

            def capture(data, addr):
                self.assertEqual(addr, ("127.0.0.1", 4003))
                at = time.time()
                wire.sendto(data, rx.getsockname())
                packet = rx.recv(65535)
                heard.append((at, json.loads(packet)["msg"]))

            start = (int(time.time() * app.FPS) + 3) / app.FPS
            clips = {k: app.live_preview(dict(s, paused=False, capabilities=app.capability(k)), start)
                     for k, s in states.items()}
            sleep = time.sleep

            def stop_after_two_seconds(delay):
                sleep(delay)
                if time.time() >= start + 2:
                    raise SystemExit

            sleep(max(0, start - time.time()))
            with patch.object(app, "sock") as sock, patch.object(app.time, "sleep", stop_after_two_seconds):
                sock.sendto.side_effect = capture
                with self.assertRaises(SystemExit):
                    app.streamer()

        ticks = {k: [] for k in devices}
        for at, msg in heard:
            tick = int(at * app.FPS)
            if msg["cmd"] == "ptReal":
                ticks["drawing"].append(tick)
                continue
            raw = base64.b64decode(msg["data"]["pt"])
            n = raw[5]
            key = {132: "a", 48: "b"}[n]
            clip = clips[key]
            rgb = base64.b64decode(clip["rgb"])
            on_time_or_one_late = (tick, tick - 1)
            sent = next((t for t in on_time_or_one_late if raw[6:-1] == rgb[(t - clip["tick"]) * 3 * n:][:3 * n]), None)
            self.assertIsNotNone(sent, f"{key} sent a frame that is not in the forecast")
            ticks[key].append(sent)
        self.assertEqual(ticks["a"], ticks["b"])
        for key in ("a", "b"):
            self.assertEqual(ticks[key], sorted(set(ticks[key])), f"{key} repeated or reordered frames")
        for key, times in ticks.items():
            fps = clips[key]["fps"]
            self.assertAlmostEqual(len(times) / 2, fps, delta=fps * .1)

    def test_busy_drawing_drops_frame_without_reserving_another_slot(self):
        booked = {"slow": time.monotonic() + 1}
        until = booked["slow"]
        with patch.multiple(app, DRY=False, sent_at=booked), patch.object(app, "sock") as sock, \
                patch.object(app.time, "sleep") as sleep:
            app.send("slow", "ptReal", {"command": []}, streaming=True)
            sleep.assert_not_called()
            sock.sendto.assert_not_called()
            self.assertEqual(booked["slow"], until)

    def test_late_render_is_discarded(self):
        state = dict(app.DEFAULT)
        cap = {"razer": True, "bulbs": 20}
        with patch.multiple(app, st={"a": state}, lights={"a": {"sku": "H619A"}}, paused=set(), resting=False), \
                patch.object(app, "send") as send:
            with patch.object(app.time, "time", return_value=10):
                app.stream_frame("a", state, cap, 9 * app.FPS)
                send.assert_not_called()
                app.stream_frame("a", state, cap, 10 * app.FPS)
                send.assert_called_once()
