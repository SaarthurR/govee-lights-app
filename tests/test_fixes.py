"""Dry regressions for the second audit. No device, installer or model calls."""
import copy
import datetime as dt
import io
import json
import os
import random
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

os.environ["GOVEE_DRY"] = "1"
import server as app


class FixChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_save = app.SAVE
        app.SAVE = Path(self.tmp.name) / "state.json"
        for d in (app.lights, app.st, app.schedule, app.themes, app.found, app.outside, app.observed, app.command_at, app.heard, app.unheard, app.retry, app.alive, app.undecided):
            d.clear()
        app.paused.clear(); app.fired.clear()
        app.location = None
        app.add_light("a", "First", "H805D"); app.add_light("b", "Second", "H805D")

    def tearDown(self):
        app.SAVE = self.old_save
        self.tmp.cleanup()

    def post(self, path, body):
        handler = object.__new__(app.H)
        raw = json.dumps(body).encode()
        handler.path, handler.client_address = path, ("127.0.0.1", 0)
        handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        result = []
        handler.reply = lambda code, body: result.append((code, body))
        handler.do_POST()
        return result[0]

    def state(self, k):
        h = object.__new__(app.H)
        h.path, h.client_address, h.headers = "/api/state", ("127.0.0.1", 0), {"Host": "localhost"}
        out = []
        h.reply = lambda code, body, *a: out.append(body)
        h.do_GET()
        return out[0]["lights"][k]

    def test_slow_control_reply_does_not_block_streams(self):
        sent = threading.Event()
        frames = []

        def slow_reply(handler, body, selected):
            frame = threading.Thread(target=app.stream_frame,
                                     args=("b", app.st["b"], app.capability("b"), 10 * app.FPS))
            frames.append(frame)
            frame.start()
            handler.reply(200, sent.wait(.3))

        with patch.object(app.H, "live_json", slow_reply), patch.object(app.time, "time", return_value=10), \
                patch.object(app, "razer", side_effect=lambda k, data: sent.set() if k == "b" else None):
            for path, settings in [("/api/set", {"effect": "march"}), ("/api/undo", {})]:
                sent.clear()
                status, streamed = self.post(path, dict(light="a", settings=settings))
                frames[-1].join(1)
                self.assertEqual(status, 200)
                self.assertTrue(streamed, path)

    def test_power_toggle_resolves_inside_the_lock(self):
        class PendingPowerChange:
            def __enter__(self):
                app.st["a"]["on"] = True  # another power command finished before this one took the lock

            def __exit__(self, *args):
                pass

        app.st["a"]["on"] = False
        app.st["b"]["on"] = True
        with patch.object(app, "lock", PendingPowerChange()):
            self.assertEqual(self.post("/api/set", dict(light="a", toggle=True))[0], 200)
        self.assertFalse(app.st["a"]["on"])
        self.assertTrue(app.st["b"]["on"])
        self.assertEqual(self.post("/api/set", dict(light="all", toggle=True))[0], 400)
        self.assertEqual(self.post("/api/set", dict(light="all", settings=dict(on=True)))[0], 200)
        self.assertTrue(all(s["on"] for s in app.st.values()))

    def test_two_color_effects_use_every_color(self):
        cs = [[255, 0, 0], [0, 0, 255], [0, 255, 0], [255, 255, 0]]
        for e in ("wave", "smoothwave", "twinkle", "comet", "fire"):
            p = dict(app.DEFAULT, effect=e, colors=cs, amount=1)
            seen = {min(range(4), key=lambda j: sum((x - y) ** 2 for x, y in zip(c, cs[j])))
                    for t in range(0, 300) for c in app.render(p, t / 7, 50)}
            self.assertEqual(seen, {0, 1, 2, 3}, e)

    def test_state_sends_only_the_shown_lights_bulbs(self):
        def get(path):
            h = object.__new__(app.H)
            h.path, h.client_address, h.headers = path, ("127.0.0.1", 0), {"Host": "localhost"}
            out = []
            h.reply = lambda code, body, *a: out.append(body)
            h.do_GET()
            return {k: "frame" in v for k, v in out[0]["lights"].items()}
        self.assertEqual(get("/api/state"), {"a": True, "b": True})  # launcher and old pages get everything
        self.assertEqual(get("/api/state?light=all"), {"a": True, "b": True})
        self.assertEqual(get("/api/state?light=b"), {"a": False, "b": True})

    def answer(self, actions):
        return app.apply_answer(dict(say="Done", actions=actions), ["a"])

    def timer(self, time, action="on", id=None):
        return app.clean_timer(dict(time=time, action=action), dict(id=id or time))

    def test_recover_last_saved_user_content(self):
        app.st["a"]["effect"] = "march"
        app.themes["Night"] = {"effect": "chase"}
        app.schedule["a"]["timers"].append(self.timer("18:00"))
        self.assertTrue(app.save())
        for broken in ('{"_lights":', '{}', '{"_themes":null}'):
            app.SAVE.write_text(broken)
            for table in (app.st, app.lights, app.themes, app.schedule):
                table.clear()
            app.load()
            self.assertEqual(app.st["a"]["effect"], "march")
            self.assertEqual(app.themes["Night"]["effect"], "chase")
            self.assertEqual(len(app.schedule["a"]["timers"]), 1)

    def test_disconnect_wins_over_inflight_cloud_reads(self):
        def read(*args):
            self.assertTrue(app.govee_lock.acquire(False), "cloud fetch holds lock")
            app.govee_lock.release()
            app.disconnect_govee()
            return {"code":200, "data":[]}

        for fetch in (lambda: app.import_devices("key"), lambda: app.imported_scenes("a")):
            with patch.multiple(app, govee_read=read, govee_read_at=-100, govee_cache={},
                                govee_key="key", govee_devices=[{"device":"a"}]):
                with self.assertRaisesRegex(ValueError, "changed"):
                    fetch()
                self.assertEqual(app.govee_key, "")
                self.assertFalse(app.govee_cache)

    def test_catalog_fetch_outside_lock_and_look_reads_offline(self):
        with patch.object(app, "scene_cache", {}), patch.object(app.request, "urlopen", side_effect=OSError) as fetch:
            with app.lock:
                self.assertEqual(app.scene_colors("a", "Missing"), [])
            fetch.assert_not_called()
            def offline(*args, **kwargs):
                self.assertFalse(app.scene_lock.locked())
                raise OSError
            fetch.side_effect = offline
            self.assertTrue(app.scene_catalog("H805D")["offline"])
            fetch.assert_called_once()

    def test_command_wait_and_datagram_leave_other_lights_free(self):
        busy = []
        def probe(*args):
            busy.append(app.lock._is_owned() or app.wire._is_owned())
        with patch.object(app, "DRY", False), patch.dict(app.alive, a=0), patch.object(app, "transmit", side_effect=probe), \
                patch.object(app.time, "sleep", side_effect=probe):
            self.assertEqual(self.post("/api/set", dict(light="a", settings={"brightness":60}))[0], 200)
            app.stream_frame("a", app.st["a"], app.capability("a"), int(app.time.time()*app.FPS))
        self.assertGreaterEqual(len(busy), 4)
        self.assertFalse(any(busy))

    def test_command_error_reaches_live_after_dispatch(self):
        with patch.object(app, "transmit", side_effect=OSError("unreachable")):
            code, data = self.post("/api/set", dict(light="a", settings={"on":False}))
        self.assertEqual(code, 200)
        self.assertTrue(data["lights"]["a"]["error"])
        self.assertTrue(data["lights"]["a"]["reconnecting"])

    def test_arm_delay_starts_after_power_reaches_wire(self):
        events = []
        with patch.object(app, "DRY", False), patch.dict(app.alive, a=0), patch.object(app, "GAP", 0), \
                patch.object(app, "transmit", side_effect=lambda k, cmd, data: events.append(cmd)), \
                patch.object(app.threading, "Timer") as timer:
            timer.return_value.start.side_effect = lambda: events.append("arm delay")
            self.post("/api/set", {"light":"a", "settings":{"on":True}})
        self.assertEqual(events, ["turn", "brightness", "arm delay"])

    def test_slow_light_does_not_block_other_lights_or_reorder_commands(self):
        started, release = threading.Event(), threading.Event()
        seen = []
        def send(key, cmd, data):
            if key == "a" and data["value"] == 1:
                started.set()
                release.wait(2)
            seen.append((key, data["value"]))
        def change(key, value):
            app.send(key, "turn", {"value":value})
        with patch.object(app, "transmit", side_effect=send):
            first = threading.Thread(target=change, args=("a",1))
            second = threading.Thread(target=change, args=("a",0))
            first.start()
            try:
                self.assertTrue(started.wait(1))
                second.start()
                change("b", 1)
                self.assertEqual(seen, [("b",1)])
            finally:
                release.set()
                first.join(2)
                second.join(2)
        self.assertEqual(seen, [("b",1), ("a",1), ("a",0)])

    def test_receiver_does_not_hold_mutex_during_network_io(self):
        sent = []
        def check(*args):
            self.assertTrue(app.scan_lock.acquire(False))
            app.scan_lock.release()
            sent.append(args)
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.sendto.side_effect = check
        sock.recvfrom.return_value = (b'{"msg":{"cmd":"devStatus","data":{"onOff":1}}}', ("127.0.0.1",4003))
        with patch.multiple(app, DRY=False, lan_asked=True), patch.object(app.socket, "socket", return_value=sock):
            list(app.statuses(["127.0.0.1"], timeout=.1))
        self.assertTrue(sent)

    def test_all_post_routes_reject_non_objects(self):
        import inspect, re
        routes = re.findall(r'self.path == "(/api/[^"]+)"', inspect.getsource(app.H.do_POST))
        self.assertGreaterEqual(len(routes), 33)
        self.assertEqual({path.removeprefix("/api/") for path in routes}, set(app.POST_FIELDS))
        for path in routes:
            with self.subTest(path=path):
                code, result = self.post(path, [])
                self.assertEqual(code, 400)
                self.assertIn("object", result["error"])

    def test_invalid_request_types_do_not_apply(self):
        for route, body in [
            ("set", {"light":"a", "settings":[]}),
            ("set", {"light":"a", "settings":{"speed":True}}),
            ("set", {"light":"a", "settings":{"brightness":float("nan")}}),
            ("set", {"light":"a", "settings":{"colorz":[]}}),
            ("set", {"light":"a", "setting":{"on":False}}),
            ("schedule", {"light":"a", "edits":[]}),
            ("lights", {"lights":[{"id":"a","name":[]}]}),
            ("theme", {"light":"gone","name":"Missing"}),
            ("theme", {"name":[], "light":"a"}),
            ("theme/delete", {"name":False}),
            ("clip", {"settings":False}),
            ("schedule/use", {"light":"a", "use":"false"}),
            ("ask/use", {}),
            ("location", {"auto":[], "lat":1, "lon":2}),
            ("set", {"light":"a", "again":1, "settings":{"on":True}}),
            ("schedule", {"light":"a", "add":[None]}),
        ]:
            with self.subTest(route=route, body=body):
                code, result = self.post("/api/" + route, body)
                self.assertEqual(code, 400, result)
                self.assertTrue(result["error"])

    def test_background_restart_after_exception(self):
        job = MagicMock(side_effect=[RuntimeError(), SystemExit()])
        job.__name__ = "test"
        with patch.object(app.time, "sleep") as sleep, self.assertRaises(SystemExit):
            app.supervise(job)
        sleep.assert_called_once()
        self.assertEqual(job.call_count, 2)

    def test_bad_state_sections_keep_original_and_good_sections(self):
        for bad in ("not json", "[]"):
            app.SAVE.write_text(bad)
            app.load()
            backup = app.SAVE.with_name("state.json.bad")
            self.assertEqual(backup.read_text(), bad)
            backup.unlink()
        app.save()
        data = json.loads(app.SAVE.read_text())
        data["_lights"]["bad"] = []
        data["_schedule"]["a"] = []
        data["_schedule"]["b"]["timers"] = [self.timer("18:00"), dict(self.timer("19:00"), time="sunset")]
        data["_location"] = ["bad", 0]
        data["a"] = dict(look=dict(colors=[None]), history=[None])
        data["b"]["look"]["colors"] = [[1, 2, 3]]
        data["_themes"] = dict(Bad=[], Good=dict(effect="solid", colors=[[4, 5, 6]]))
        data["_outside"] = dict(a=[dict(at="bad", on=True)], b=[dict(at="2026-11-07T18:00:00", on=True)])
        data["_paused"] = [dict(bad=True)]
        app.SAVE.write_text(json.dumps(data))
        app.load()
        app.save()  # a later good save must not overwrite the bad-file evidence
        self.assertEqual(json.loads(app.SAVE.with_name("state.json.bad").read_text()), data)
        self.assertEqual(app.st["a"]["colors"], app.DEFAULT["colors"])
        self.assertEqual(app.st["a"]["history"], [])
        self.assertFalse(app.st["a"]["on"])
        self.assertEqual(app.st["b"]["colors"], [[1, 2, 3]])
        self.assertEqual(len(app.schedule["b"]["timers"]), 2)
        self.assertEqual(set(app.themes), {"Good"})
        self.assertEqual(len(app.outside["b"]), 1)
        for state in app.st.values():
            app.render(state, 0)

    def test_schedule_look_survives_disable_and_all_power_cycle(self):
        app.themes["Slow"] = dict(app.BUILTIN["Rainbow march"], speed=.35)
        for k in app.st:
            app.push(k, dict(effect="chase", speed=.65, amount=.5, on=False), tile="effect:chase")
            app.schedule[k]["timers"] = [dict(self.timer("18:00"), theme="Slow")]
        app.schedule_tick(dt.datetime(2026, 12, 19, 17, 59), dt.datetime(2026, 12, 19, 18, 0))
        self.assertEqual(self.post("/api/schedule/use", dict(light="all", use=False))[0], 200)
        for on in (False, True):
            status, reply = self.post("/api/set", dict(light="all", settings=dict(on=on)))
            self.assertEqual(status, 200)
            for light in reply["lights"].values():
                self.assertEqual((light["effect"], light["speed"], light["tile"], light["on"]),
                                 ("march", .35, "saved:Slow", on))
            self.assertEqual("preview" in reply, on)
        self.assertEqual(app.render(app.st["a"], 10), app.render(app.st["b"], 10))

    def test_timer_crossing_midnight(self):
        app.schedule["a"]["timers"] = [self.timer("23:59", "off")]
        with patch.object(app, "push") as push:
            app.schedule_tick(dt.datetime(2026, 11, 6, 23, 58, 50), dt.datetime(2026, 11, 7, 0, 0, 10))
        push.assert_called_once_with("a", dict(on=False))
        app.fired.clear()
        app.schedule["a"]["timers"][0]["time"] = "sunset+120"
        with patch.object(app, "when", side_effect=lambda spec, day: dt.datetime.combine(day, dt.time()) + dt.timedelta(hours=25)), patch.object(app, "push") as push:
            app.schedule_tick(dt.datetime(2026, 11, 7, 0, 59), dt.datetime(2026, 11, 7, 1, 1))
        push.assert_called_once_with("a", dict(on=False))

    def test_timer_crossing_order_and_multiple_dates(self):
        app.schedule["a"]["timers"] = [self.timer("18:01", "off"), self.timer("18:00")]
        with patch.object(app, "push") as push:
            app.schedule_tick(dt.datetime(2026, 11, 6, 17, 59), dt.datetime(2026, 11, 7, 18, 2))
        self.assertEqual([c.args[1]["on"] for c in push.call_args_list], [True, False, True, False])

    def test_timer_fall_back_occurrence_runs_once(self):
        app.schedule["a"]["timers"] = [self.timer("01:30")]
        with patch.object(app, "push") as push:
            for start, end in (("01:29:50", "01:30:10"), ("01:59:50", "01:00:10"), ("01:29:50", "01:30:10")):
                app.schedule_tick(dt.datetime.fromisoformat("2026-11-01T" + start), dt.datetime.fromisoformat("2026-11-01T" + end))
            self.assertEqual(push.call_count, 1)
            app.schedule_tick(dt.datetime(2026, 11, 2, 1, 29), dt.datetime(2026, 11, 2, 1, 31))
            self.assertEqual(push.call_count, 2)

    def test_schedule_switch_mutates_only_inside_lock(self):
        attempted = threading.Event()
        underlying = threading.RLock()
        class Gate:
            def __enter__(self):
                if threading.current_thread().name == "switch":
                    attempted.set()
                return underlying.__enter__()
            def __exit__(self, *args):
                return underlying.__exit__(*args)
        result = []
        with patch.object(app, "lock", Gate()):
            with app.lock:
                worker = threading.Thread(name="switch", target=lambda: result.append(self.post("/api/schedule/use", dict(light="a", use=False))))
                worker.start()
                self.assertTrue(attempted.wait(2))
                self.assertTrue(app.schedule["a"]["use"])
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result[0][0], 200)
        self.assertFalse(app.schedule["a"]["use"])

    def test_ask_schedule_commit_excludes_concurrent_edit_and_untouched_lights(self):
        validating, proceed, finished = threading.Event(), threading.Event(), threading.Event()
        original = app.change_timers
        results = []
        def hold(*args, **kwargs):
            if threading.current_thread().name == "ask":
                validating.set()
                if not proceed.wait(2):
                    raise RuntimeError("Test did not release validation")
            return original(*args, **kwargs)
        def direct():
            results.append(self.post("/api/schedule", dict(light="a", add=[dict(time="19:00", action="off")])))
            finished.set()
        with patch.object(app, "change_timers", side_effect=hold):
            ask = threading.Thread(name="ask", target=lambda: results.append(self.answer([dict(type="schedule", schedule=dict(add=[dict(time="18:00", action="on")]))])))
            ask.start()
            self.assertTrue(validating.wait(2))
            edit = threading.Thread(target=direct); edit.start()
            self.assertFalse(finished.wait(.05))  # validation and commit own the state lock
            proceed.set()
            ask.join(2); edit.join(2)
        self.assertFalse(ask.is_alive() or edit.is_alive())
        self.assertEqual({t["time"] for t in app.schedule["a"]["timers"]}, {"18:00", "19:00"})
        untouched = app.schedule["b"]
        self.answer([dict(type="set", settings=dict(brightness=30))])
        self.assertIs(app.schedule["b"], untouched)

    def test_power_mismatch_reconciles_after_command_grace(self):
        app.observed["a"] = (True, 100)
        app.command_at["a"] = 101
        for stamp in (105, 110, 120):
            app.observe_power("a", False, dt.datetime(2026, 11, 7, 12), stamp)
            self.assertTrue(app.st["a"]["on"])
        app.observe_power("a", False, dt.datetime(2026, 11, 7, 12), 125)
        self.assertTrue(app.st["a"]["on"])  # never seen on: the command was lost, so it gets re-sent, not paused
        self.assertTrue(app.st["a"]["error"])
        self.assertNotIn("a", app.paused)
        stamp = 125
        with patch.object(app, "discover", return_value={"a": {}}):
            for _ in range(app.LOST_TRIES):  # each try re-sends the look; the light keeps saying off
                app.reconnect_tick(stamp); app.reconnect_tick(stamp + 5)  # first sight, then the 5 s try
                self.assertFalse(app.st["a"]["error"])
                app.command_at["a"] = stamp
                stamp += 25
                app.observe_power("a", False, dt.datetime(2026, 11, 7, 12), stamp)
        self.assertFalse(app.st["a"]["on"])  # it keeps refusing: believe the light
        self.assertIn("a", app.paused)
        self.assertFalse(app.st["a"]["error"])
        self.assertFalse(app.outside.get("a"))  # ambiguous timing is not a warning event

    def test_matching_option_still_undoes_wake(self):
        app.push("a", dict(effect="wave", on=False))
        app.st["a"]["history"] = []
        trial = dict(light="a", settings=dict(effect="wave", on=True), again=False)
        self.assertEqual(self.post("/api/set", trial)[0], 200)
        self.assertTrue(app.st["a"]["on"])
        self.assertEqual(self.post("/api/undo", dict(light="a"))[0], 200)
        self.assertFalse(app.st["a"]["on"])

    def test_undo_after_trying_options_goes_back_to_off(self):
        app.push("a", dict(effect="solid", on=False))
        app.st["a"]["history"] = []
        self.assertEqual(self.post("/api/set", dict(light="a", settings=dict(effect="wave", on=True)))[0], 200)
        self.assertEqual(self.post("/api/set", dict(light="a", settings=dict(effect="fire", on=True), again=True))[0], 200)
        self.assertEqual(self.post("/api/set", dict(light="a", settings=dict(speed=2), again=True))[0], 200)
        self.assertEqual(len(app.st["a"]["history"]), 1)  # every try is one step
        app.st["a"]["history"] = []
        app.load()  # the step survives a restart
        self.assertEqual(len(app.st["a"]["history"]), 1)
        app.undo("a")
        self.assertFalse(app.st["a"]["on"])
        self.assertEqual(app.st["a"]["effect"], "solid")
        app.push("a", dict(on=True))  # a plain on tap is not an undo step
        app.push("a", dict(effect="wave"))
        app.undo("a")
        self.assertTrue(app.st["a"]["on"])  # the look step did not change power, so undo keeps it on

    def test_wake_puts_off_lights_back_off(self):
        app.st["a"]["on"] = False
        with patch.object(app, "discover", return_value={}), patch.object(app, "send") as sent:
            app.wake()
        self.assertIn(("a", "turn", {"value": 0}), [c.args for c in sent.call_args_list])
        app.paused.add("b")  # an outside change waits for Resume
        with patch.object(app, "discover", return_value={}), patch.object(app, "send") as sent:
            app.wake()
        self.assertNotIn("b", [c.args[0] for c in sent.call_args_list])

    def test_seen_command_clears_lost_count(self):
        app.command_at["a"] = 100
        app.observe_power("a", False, dt.datetime(2026, 11, 7, 12), 125)
        self.assertIn("a", app.unheard)
        app.observe_power("a", True, dt.datetime(2026, 11, 7, 12), 130)
        self.assertNotIn("a", app.unheard)
        app.st["a"]["error"] = None
        app.observe_power("a", True, dt.datetime(2026, 11, 7, 12), 135)
        app.observe_power("a", False, dt.datetime(2026, 11, 7, 12), 140)  # a later change on the light is a real outside change
        self.assertIn("a", app.paused)
        self.assertFalse(app.st["a"]["error"])

    def test_unreachable_light_reconnects_on_its_own(self):
        app.st["a"]["error"] = "stream: Host is down"
        with patch.object(app, "discover", return_value={}), patch.object(app, "reconnect") as again:
            app.reconnect_tick(0)
            self.assertEqual(app.retry["a"][0], 0)
            app.reconnect_tick(4.9)
            self.assertEqual(app.retry["a"][0], 0)
            now = 0
            for tries, wait in enumerate(app.BACKOFF, 1):
                now += wait
                self.assertTrue(self.state("a")["reconnecting"])
                app.reconnect_tick(now)
                self.assertEqual(app.retry["a"][0], tries)
            again.assert_not_called()
        self.assertGreater(now, 600)  # keeps trying for minutes before it asks the user
        self.assertFalse(self.state("a")["reconnecting"])  # gave up the quick tries: the page offers Reconnect
        app.reconnect_tick(now + 119)
        self.assertEqual(app.retry["a"][0], len(app.BACKOFF))  # still trying, every 2 min
        with patch.object(app, "discover", return_value={"a": {}}):
            app.reconnect_tick(now + 120)
        self.assertFalse(app.st["a"]["error"])
        self.assertNotIn("a", app.retry)
        app.st["b"]["error"] = "stream: Host is down"
        self.assertTrue(self.state("b")["reconnecting"])
        app.paused.add("b")
        app.reconnect_tick(now + 999)
        self.assertNotIn("b", app.retry)  # an outside change waits for Resume

    def test_settings_reject_bad_bulbs_and_non_boolean_power(self):
        before = copy.deepcopy(app.st)
        for settings in (dict(effect="paint", bulbs=[[1]]), dict(bulbs=[[1, 2, 3, 4]]), dict(bulbs=[[True, 0, 0]]), dict(on="false"), dict(on=0)):
            self.assertEqual(self.post("/api/set", dict(light="all", settings=settings))[0], 400)
            self.assertEqual(app.st, before)
        app.push("a", dict(effect="paint", bulbs=[[1, 2, 3]], on=False))
        self.assertEqual(len(app.st["a"]["frame"]), 132)
        self.assertTrue(all(len(c) == 3 for c in app.st["a"]["frame"]))

    def test_all_undo_preflights_and_failed_send_keeps_history(self):
        app.push("a", dict(effect="solid"))
        before = copy.deepcopy(app.st)
        self.assertEqual(self.post("/api/undo", dict(light="all"))[0], 400)
        self.assertEqual(app.st, before)
        app.lights["b"]["sku"] = "H619A"
        app.st["b"]["history"] = [dict(app.DEFAULT, effect="custom", animation=dict(frames=[dict(pattern=[[1, 2, 3]], duration=1)], block=42))]
        incompatible = copy.deepcopy(app.st)
        self.assertEqual(self.post("/api/undo", dict(light="all"))[0], 400)
        self.assertEqual(app.st, incompatible)
        with self.assertRaises(ValueError):
            self.answer([dict(type="undo", target="all")])
        self.assertEqual(app.st, incompatible)
        with patch.object(app, "send", side_effect=OSError("test failure")):
            app.undo("a")  # unreachable: the undo still counts and the light gets it on reconnect
        self.assertTrue(app.st["a"]["error"])
        self.assertEqual(app.st["a"]["effect"], app.DEFAULT["effect"])
        self.assertEqual(app.st["a"]["history"], [])
        self.assertEqual(json.loads(app.SAVE.read_text())["a"]["history"], [])
        with patch.object(app, "discover", return_value={"a": {}}):
            app.reconnect_tick(0); app.reconnect_tick(5)
        self.assertFalse(app.st["a"]["error"])

    def test_all_theme_save_requires_one_look(self):
        app.push("a", dict(colors=[[255, 0, 0]]))
        self.assertEqual(self.post("/api/theme", dict(light="all", name="Mixed"))[0], 400)
        self.assertNotIn("Mixed", app.themes)
        app.push("b", dict(colors=[[255, 0, 0]]))
        self.assertEqual(self.post("/api/theme", dict(light="all", name="Same"))[0], 200)
        self.assertEqual(app.themes["Same"]["colors"], [[255, 0, 0]])

    def test_ask_changed_means_new_undoable_look(self):
        for settings in (dict(brightness=30), dict(on=False), dict(effect=app.DEFAULT["effect"])):
            self.assertFalse(self.answer([dict(type="set", settings=settings)])[1])
        self.assertEqual(app.st["a"]["history"], [])
        self.assertTrue(self.answer([dict(type="set", settings=dict(effect="solid"))])[1])
        self.assertFalse(self.answer([dict(type="undo")])[1])
        self.assertFalse(self.answer([])[1])
        self.assertFalse(self.answer([dict(type="set", settings=dict(effect="solid")), dict(type="undo")])[1])
        self.assertEqual(app.st["a"]["history"], [])


    def test_undo_preserves_current_power_and_brightness(self):
        app.push("a", dict(effect="solid"))
        app.push("a", dict(on=False, brightness=23))
        app.undo("a")
        self.assertFalse(app.st["a"]["on"])
        self.assertEqual(app.st["a"]["brightness"], 23)
        self.assertEqual(app.st["a"]["effect"], app.DEFAULT["effect"])
        # Old saved entries and a later theme save in the same answer use current power.
        app.push("a", dict(effect="solid"))
        app.st["a"]["history"][-1].update(on=True, brightness=100)
        self.answer([dict(type="undo"), dict(type="save_theme", name="After undo")])
        self.assertFalse(app.st["a"]["on"])
        self.assertEqual(app.themes["After undo"]["brightness"], 23)

    def test_undo_does_not_wake_an_off_basic_light_with_a_color_command(self):
        app.add_light("c", "Basic", "H6008")
        app.push("c", dict(colors=[[255, 0, 0]]))
        app.push("c", dict(on=False, brightness=23))
        with patch.object(app, "send") as send:
            app.undo("c")
        send.assert_not_called()
        self.assertFalse(app.st["c"]["on"])
        self.assertEqual(app.st["c"]["brightness"], 23)
        self.assertEqual(app.st["c"]["colors"], [app.DEFAULT["colors"][0]])

    def test_colors_require_exactly_three_integer_channels(self):
        before = copy.deepcopy(app.st)
        for colors in ([[255, 0, 0, 9]], [[255, 0]], [[True, 0, 0]], [["255", 0, 0]], [[255, 0, None]], "red"):
            with self.subTest(colors=colors):
                self.assertEqual(self.post("/api/set", dict(light="a", settings=dict(colors=colors)))[0], 400)
                self.assertEqual(app.st, before)
        self.assertEqual(app.clean(dict(colors=[[255, 0, 0]]))["colors"], [[255, 0, 0]])

    def test_theme_snapshot_and_prompt_use_the_state_lock(self):
        case = self
        class Gate:
            held = False
            def __enter__(self): self.held = True
            def __exit__(self, *args): self.held = False
        gate = Gate()
        class Guarded(dict):
            def items(self):
                case.assertTrue(gate.held)
                return super().items()
            def __setitem__(self, key, value):
                case.assertTrue(gate.held)
                super().__setitem__(key, value)
        saved = Guarded(One=dict(effect="solid"))
        def preview(p):
            self.assertFalse(gate.held)
            dict.__setitem__(saved, "Two", dict(effect="wave"))
            return []
        with patch.object(app, "themes", saved), patch.object(app, "st", Guarded(app.st)), patch.object(app, "lock", gate):
            with patch.object(app, "clip", side_effect=preview):
                self.assertEqual([row[0] for row in app.theme_list()], ["One"])
            context = json.loads(app.ask_prompt(["a"], "dim"))
            self.assertEqual(set(context["themes"]), {"One", "Two"})
            with patch.object(app, "save"):
                app.save_theme("Three", dict(effect="twinkle"))
                with self.assertRaisesRegex(ValueError, "already saved as “One”"):
                    app.save_theme("Four", dict(effect="solid"))

    def test_batch_saves_once_including_undo_and_theme(self):
        with patch.object(app, "save", wraps=app.save) as save:
            self.answer([dict(type="set", target="all", settings=dict(effect="solid")),
                         dict(type="save_theme", target="all", name="Solid"),
                         dict(type="undo", target="all")])
            save.assert_called_once()
        saved = json.loads(app.SAVE.read_text())
        self.assertEqual(saved["a"]["history"], [])
        self.assertIn("Solid", saved["_themes"])
        with patch.object(app, "save") as save:
            app.push("a", dict(brightness=50))
            save.assert_called_once()

    def test_batch_saves_successful_sends_if_a_later_send_fails(self):
        original = app.send
        def fail_second(key, *args):
            if key == "b":
                raise OSError("second light failed")
            return original(key, *args)
        with patch.object(app, "send", side_effect=fail_second):
            self.answer([dict(type="set", target="all", settings=dict(on=False))])  # no connection error in the chat
        saved = json.loads(app.SAVE.read_text())
        self.assertFalse(saved["a"]["look"]["on"])
        self.assertFalse(saved["b"]["look"]["on"])  # saved anyway; reconnect_tick sends it when b answers
        self.assertFalse(app.st["a"]["error"])
        self.assertTrue(app.st["b"]["error"])

    def test_reconnect_only_pushes_to_lights_seen_in_scan(self):
        app.st["b"]["error"] = "not found"
        with patch.object(app, "discover", return_value={"a": app.lights["a"]}), patch.object(app, "reconnect", wraps=app.reconnect) as reconnect:
            code, body = self.post("/api/reconnect", dict(light="all"))
        self.assertEqual(code, 400)
        self.assertIn("Second", body["error"])
        reconnect.assert_called_once_with("a")
        self.assertEqual(app.st["b"]["error"], "not found")

    def test_reconnect_all_tries_every_light_and_names_the_failed_one(self):
        sent = []
        def transmit(key, cmd, data):
            sent.append(key)
            if key == "a":
                raise OSError("Host is down")
        with patch.object(app, "discover", return_value=dict(app.lights)), patch.object(app, "transmit", side_effect=transmit):
            code, body = self.post("/api/reconnect", dict(light="all"))
        self.assertEqual(set(sent), {"a", "b"})
        self.assertEqual(code, 400)
        self.assertIn(app.lights["a"]["name"], body["error"])
        self.assertNotIn(app.lights["b"]["name"], body["error"])
        self.assertTrue(app.st["a"]["error"])
        self.assertFalse(app.st["b"]["error"])

    def test_timer_with_a_deleted_theme_can_be_switched_off(self):
        def delete_in_page():
            self.assertEqual(self.post("/api/theme/delete", dict(name="Mine"))[0], 200)
        def delete_with_claude():
            app.apply_answer(dict(say="", actions=[dict(type="delete_theme", name="Mine")]), ["a"])
        def broken_in_saved_state():
            del app.themes["Mine"]
            app.save()
            for table in (app.st, app.lights, app.themes, app.schedule):
                table.clear()
            app.load()
        for remove in (delete_in_page, delete_with_claude, broken_in_saved_state):
            for rename in (False, True):
                with self.subTest(remove=remove.__name__, rename=rename):
                    app.themes.clear()
                    app.themes["Old" if rename else "Mine"] = {"effect": "chase"}
                    timer = dict(self.timer("18:00"), theme="Old" if rename else "Mine")
                    app.schedule["a"]["timers"] = [timer]
                    if rename:
                        self.assertEqual(self.post("/api/theme/rename", dict(name="Old", new="Mine"))[0], 200)
                    remove()
                    expected = dict(timer, theme="Mine")
                    self.assertEqual(app.schedule["a"]["timers"], [expected])
                    for enabled in (False, True):
                        code, body = self.post("/api/schedule", dict(light="a", edit=[dict(id=timer["id"], enabled=enabled)]))
                        self.assertEqual((code, app.schedule["a"]["timers"]), (200, [dict(expected, enabled=enabled)]), body)
                    self.assertEqual(self.post("/api/schedule", dict(light="a", edit=[dict(id=timer["id"], theme="Gone")]))[0], 400)

    def test_discovery_closes_receiver_if_bind_fails(self):
        receiver = MagicMock()
        receiver.bind.side_effect = OSError("address in use")
        with patch.object(app, "DRY", False), patch.object(app, "lan_gate"), patch.object(app.socket, "socket", return_value=receiver):
            with self.assertRaisesRegex(OSError, "address in use"):
                app.discover()
        receiver.close.assert_called_once()

    def test_repeated_changes_matches_original_on_random_events(self):
        def original(events):
            """One warning per power/time cluster, across distinct local dates (within three minutes)."""
            warnings = []
            samples = [(dt.datetime.fromisoformat(e["at"]), e["on"]) for e in events]
            samples = [(at.date(), at.hour * 60 + at.minute, power) for at, power in samples]
            distance = lambda a, b: min(abs(a - b), 1440 - abs(a - b))
            for day, minute, power in samples:
                days = {date for date, other, on in samples if on == power and distance(other, minute) <= 3}
                if len(days) >= 2 and not any(w["on"] == power and distance(w["minute"], minute) <= 6 for w in warnings):
                    warnings.append({"on": power, "minute": minute, "days": len(days)})
            return warnings
        rng = random.Random(20261108)
        start = dt.datetime(2026, 11, 1)
        for run in range(100):
            events = []
            for _ in range(rng.randrange(200)):
                minute = rng.choice([0, 1, 2, 3, 4, 6, 7, 1437, 1439, rng.randrange(1440)])
                at = start + dt.timedelta(days=rng.randrange(8), minutes=minute, seconds=rng.randrange(60))
                events.append(dict(at=at.isoformat(), on=bool(rng.randrange(2))))
            with self.subTest(run=run):
                self.assertEqual(app.repeated_changes(events), original(events))


class HostChecks(unittest.TestCase):
    def test_only_local_host_names_are_answered(self):  # DNS rebinding guard
        def ok(host, ip="127.0.0.1"):
            h = app.H.__new__(app.H)
            h.client_address, h.headers = (ip, 0), {"Host": host}
            return h.allowed()
        for host in ("localhost:8765", "127.0.0.1:8765", "mac.local:8765", "192.168.1.5:8765", "[::1]:8765", "mypc", ""):
            self.assertTrue(ok(host), host)
        for host in ("evil.com:8765", "8.8.8.8", "localhost.evil.com"):
            self.assertFalse(ok(host), host)
        self.assertFalse(ok("localhost", ip="8.8.8.8"))
