"""Lights that exist only in memory. They hear commands and answer status checks and scans; no packet leaves the computer."""
from contextlib import ExitStack
from unittest.mock import patch
import time


class FakeLights:
    def __init__(self, app, names):
        self.app = app
        self.on = dict.fromkeys(names, False)
        self.gone = set()  # out of reach: hears nothing, answers nothing
        self.drop = 0  # how many of the next answers get lost on the way
        self.heard = []

    def patches(self):
        stack = ExitStack()
        app = self.app
        stack.enter_context(patch.multiple(app, DRY=False, lan_asked=True, GAP=0, transmit=self.transmit,
                                           statuses=self.statuses, discover=self.discover))
        return stack

    def transmit(self, key, cmd, data):
        if cmd == "turn":
            self.app.command_at[key] = time.monotonic()
        if key in self.gone:
            return  # UDP: the send works, the packet goes nowhere
        if cmd != "razer":
            self.heard.append((key, cmd, data))
        if cmd == "turn":
            self.on[key] = bool(data["value"])

    def statuses(self, addrs, timeout=2, colors=None):
        for key, light in list(self.app.lights.items()):
            if light["ip"] in addrs and key not in self.gone:
                if self.drop:
                    self.drop -= 1
                    continue
                yield light["ip"], self.on[key]

    def discover(self):
        asked = time.monotonic()
        seen = {k: self.app.lights[k] for k in self.on if k not in self.gone}
        for k in seen:
            self.app.light_answered(k, asked)
        return seen
