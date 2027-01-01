"""Real UDP on loopback, with a paced drawing between two different length strings."""
import base64
import json
import socket
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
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
                wire.sendto(data, rx.getsockname())
                heard.append((clock[0], json.loads(rx.recv(65535))["msg"]))

            start = 1000.0
            clock = [start]  # our own clock: a slow computer must not look like a late light
            clips = {k: app.live_preview(dict(s, paused=False, capabilities=app.capability(k)), start)
                     for k, s in states.items()}

            def sleep(delay):
                clock[0] += delay + .001  # a real sleep wakes a little late
                if clock[0] >= start + 2:
                    raise SystemExit

            class Pool(ThreadPoolExecutor):
                def submit(self, *job):
                    done = super().submit(*job)
                    done.result()
                    return done

            now = lambda: clock[0]
            with patch.object(app, "sock") as sock, patch.object(app, "ThreadPoolExecutor", Pool), \
                    patch.multiple(app.time, time=now, monotonic=now, sleep=sleep):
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
            i = (tick - clip["tick"]) * 3 * n
            self.assertEqual(raw[6:-1], base64.b64decode(clip["rgb"])[i:i + 3*n])
            ticks[key].append(tick)
        first = int(start * app.FPS)
        for key, times in ticks.items():
            self.assertEqual(times, list(range(first, first + 2 * app.FPS, app.FPS // clips[key]["fps"])), key)

    def test_still_look_stops_repeating_after_it_settles(self):
        states = {"still": dict(app.DEFAULT, effect="solid"), "moving": dict(app.DEFAULT, effect="shimmer")}
        clock, sent = [1000.0], {k: [] for k in states}

        def sleep(delay):
            clock[0] += delay + .001
            if clock[0] >= 1010:
                raise SystemExit

        now = lambda: clock[0]
        frame = lambda pool, job, key, s, cap, tick: sent[key].append(tick / app.FPS - 1000) or Future()
        with patch.multiple(app, st=states, lights={k: {"sku": "H805D"} for k in states}, paused=set(), resting=False,
                            sent_at={"still": 1000.0, "moving": 1000.0}), \
                patch.object(Future, "done", return_value=True), patch.object(ThreadPoolExecutor, "submit", frame), \
                patch.multiple(app.time, time=now, monotonic=now, sleep=sleep):
            with self.assertRaises(SystemExit):
                app.streamer()
        self.assertEqual(len(sent["moving"]), 10 * app.FPS)
        self.assertGreaterEqual(len([t for t in sent["still"] if t < app.SETTLE]), app.SETTLE * app.FPS)
        self.assertEqual([t for t in sent["still"] if t > app.SETTLE + .1], [4, 5, 6, 7, 8, 9])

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
