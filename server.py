# Govee light strip control app over Wi-Fi (LAN API, per-bulb "razer" stream). Tested on H805D.
# Run: python3 server.py  → http://localhost:8765 (phone: http://<this computer's IP>:8765)
# Needs "LAN Control" on in the Govee Home app for each light.
import base64, datetime as dt, errno, ipaddress, json, math, os, random, shutil, signal, socket, subprocess, sys, tempfile, threading, time
import gzip
from collections import deque
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest, digest
from http.cookies import CookieError, SimpleCookie
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import re
import secrets
from socketserver import TCPServer
from pathlib import Path
from urllib import request, error
from urllib.parse import parse_qs, urlparse, urlencode
from launcher import update
from phone_access import Tunnel

APP_VERSION = update.settings()['version']

HERE = Path(__file__).parent
SAVE = Path(os.environ.get("GOVEE_STATE", HERE / "state.json"))   # lights, last look + history per light, themes, schedule; survives restarts
phone_enabled, phone_secret, phone_tunnel = False, "", None
phone_multiple, phone_device, phone_seen = False, "", {}
phone_old_link = ""  # sha256 of the last replaced invite, so an old link says "replaced"
phone_failures, phone_asks = deque(), deque()
PHONE_COOKIE = "__Host-lights-phone"
DEVICE_KEY = re.compile(r"[a-zA-Z0-9_-]{22}")
N = 255   # one-byte bulb index/count limit for the supported per-bulb protocols
# Addressable slots, not always physical LED counts. models.json has one model per line.
FALLBACK_MODELS = {"H805D": 132, "H619A": 20}  # used when models.json is missing or unreadable


def read_models(path):
    """models.json -> ({model: slots, enabled by default}, {model: slots, untested: only with Try untested models})."""
    try:
        streamed, untested = {}, {}
        for sku, m in json.loads(Path(path).read_text())["models"].items():
            if type(m["slots"]) is not int or not 0 < m["slots"] <= N:
                raise ValueError(sku)
            (streamed if m.get("stream", m.get("status") == "tested") else untested)[sku] = m["slots"]
        return streamed, untested
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return dict(FALLBACK_MODELS), {}


def read_drawing_models(path):
    """Models that use static ptReal drawings instead of the razer stream."""
    try:
        return {sku for sku, model in json.loads(Path(path).read_text())["models"].items()
                if model.get("backend") == "drawing"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def read_cone_models(path):
    """Models that play their own on-light DIY effects with our colors (H6840/H6841 cone trees)."""
    try:
        return {sku for sku, model in json.loads(Path(path).read_text())["models"].items()
                if model.get("backend") == "cone"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def read_variable_bulb_models(path):
    """models.json -> models whose connected bulb count must be entered by the user."""
    try:
        return {sku for sku, model in json.loads(Path(path).read_text())["models"].items()
                if model.get("variable") is True}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def read_max_bulbs(path):
    """models.json -> {model: most bulbs its per-bulb mode accepts}; past it the light goes dark (issue #8)."""
    try:
        return {sku: m["max"] for sku, m in json.loads(Path(path).read_text())["models"].items()
                if type(m.get("max")) is int and 0 < m["max"] <= N}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def read_gamma(path):
    """models.json -> {model: [gr, gg, gb]} for linear-drive fixtures measured with chroma gamma."""
    try:
        out = {}
        for sku, m in json.loads(Path(path).read_text())["models"].items():
            g = m.get("gamma")
            if g is None:
                continue
            if (isinstance(g, list) and len(g) == 3
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in g)):
                out[sku] = list(g)
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


STREAMED, UNTESTED = read_models(HERE / "models.json")
DRAWING = read_drawing_models(HERE / "models.json")
CONE = read_cone_models(HERE / "models.json")
VARIABLE_BULBS = read_variable_bulb_models(HERE / "models.json")
MAX_BULBS = read_max_bulbs(HERE / "models.json")
GAMMA = read_gamma(HERE / "models.json")
MODELS = {
    sku: ({"bulbs": n, "razer": sku not in DRAWING | CONE}
          | ({"drawing": True} if sku in DRAWING else {})
          | ({"cone": True} if sku in CONE else {})
          | ({"variable": True} if sku in VARIABLE_BULBS else {}))
    for sku, n in STREAMED.items()
} | {"H6008": {"bulbs": 1, "razer": False}}
BASIC = MODELS["H6008"]
FPS = 12
HISTORY = 30
EFFECTS = ("wave", "smoothwave", "shimmer", "twinkle", "comet", "fire", "aurora",
           "solid", "pattern", "chase", "march", "breathe", "rainbow", "paint", "custom")
STATIC_EFFECTS = ("solid", "pattern", "paint", "scene", "white")
KEYS = ("effect", "colors", "speed", "amount", "brightness", "on", "bulbs", "animation", "scene", "kelvin")
DEFAULT = {"effect": "wave", "colors": [[255, 200, 80], [255, 255, 255]], "speed": 1.0, "amount": 0.3,
           "brightness": 100, "on": True, "bulbs": None, "animation": None, "scene": None, "kelvin": 2700}
GOLD, SILVER = [255, 200, 80], [255, 255, 255]
PRESETS = [
    ("Silver & gold wave", {"effect": "wave", "colors": [GOLD, SILVER], "speed": 1, "amount": 0.3}),
    ("Silver & gold smooth", {"effect": "smoothwave", "colors": [GOLD, SILVER], "speed": 1, "amount": 0.3}),
    ("Silver & gold shimmer", {"effect": "shimmer", "colors": [GOLD, SILVER], "speed": 1, "amount": 0.5}),
    ("Starlight", {"effect": "twinkle", "colors": [[40, 30, 10], SILVER], "speed": 1, "amount": 0.4}),
    ("Gold comet", {"effect": "comet", "colors": [[30, 20, 5], GOLD], "speed": 1, "amount": 0.5}),
    ("Fireplace", {"effect": "fire", "colors": [[255, 60, 0], [255, 150, 20]], "speed": 1, "amount": 0.6}),
    ("Aurora", {"effect": "aurora", "colors": [[0, 255, 140], [40, 80, 255], [160, 40, 255]], "speed": 0.6, "amount": 0.5}),
    ("Warm white", {"effect": "solid", "colors": [[255, 190, 110]]}),
    ("Candy cane", {"effect": "chase", "colors": [[255, 20, 20], SILVER], "speed": 0.6, "amount": 0.3}),
    ("Ocean", {"effect": "smoothwave", "colors": [[20, 80, 255], [0, 200, 200]], "speed": 0.6, "amount": 0.5}),
    ("Rainbow", {"effect": "rainbow", "colors": [SILVER], "speed": 1, "amount": 0.5}),
    ("Rainbow march", {"effect": "march", "colors": [[255, 0, 0], [255, 120, 0], [255, 220, 0], [0, 200, 0], [0, 80, 255], [160, 0, 255]], "speed": 1, "amount": 0.5}),
]
BUILTIN = dict(PRESETS)
MAX_BODY, MAX_THEMES, MAX_NAME = 65536, 60, 30

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setblocking(False)
lock = threading.RLock()
scan_lock = threading.Condition(threading.Lock())
receiving = False
lights = {}  # saved lights, in picker order: Govee device id -> {"name", "sku", "ip"}
# Public app icons. The apple one is opaque: older iOS paints transparent corners black. iOS also asks the root apple-touch-icon names when a page's link is missed.
ICONS = {"/docs/icon.svg": "docs/icon.svg", "/docs/icon-192.png": "docs/icon-192.png", "/docs/icon-512.png": "docs/icon-512.png",
         "/docs/apple-touch-icon.png": "docs/apple-touch-icon.png",
         "/apple-touch-icon.png": "docs/apple-touch-icon.png", "/apple-touch-icon-precomposed.png": "docs/apple-touch-icon.png"}
found = {}   # every Govee light that answered the last scan: device id -> {"sku", "ip"}
st = {}
seeds = [random.Random(i).random() * 6.283 for i in range(N)]
rates = [0.6 + random.Random(i + 99).random() * 0.8 for i in range(N)]
themes = {}  # the user's own saved looks: name -> settings
themes_revision, saved_themes = 0, {}
schedule = {}  # per light: {"use": False = Govee timers instead, "timers": [{"id", "time": "HH:MM" / "sunset" / "sunset-15", "action": "on"/"off", "days": [0=Mon .. 6=Sun], "enabled", "theme"?}]}
MAX_TIMERS = 10
location = None  # [lat, lon] for sunset, set from the browser or typed in
ask_lock = threading.Lock()
ask_guard = threading.Lock()  # guards ask_proc and ask_stopped
ask_proc, ask_stopped = None, set()  # (ask id, the running claude process); ask ids the page stopped
PORT = int(os.environ.get("PORT", 8765))
DRY = os.environ.get("GOVEE_DRY") == "1"  # test mode: nothing is sent to the lights
FAKE = int(os.environ.get("GOVEE_FAKE_LIGHTS") or 0) if DRY else 0  # test mode: the scan "finds" this many lights
FAKE_SKUS = os.environ.get("GOVEE_FAKE_SKUS", "H805D").split(",")
# macOS Local Network privacy turns every LAN send into "No route to host" until the user allows the app.
LAN_BLOCKED = ("Allow Govee Lights in System Settings > Privacy & Security > Local Network. "
               "Not listed there? Run xcode-select --install in Terminal, then run the Lights installer again.")
# macOS asks once, on the first LAN packet. Nothing goes out until the page has explained why and the user tapped Continue.
lan_asked = False
lan_seen = (-9.0, "unknown")  # (monotonic time, last probe result)
FAKE_NET = os.environ.get("GOVEE_FAKE_NET", "allowed")  # test mode: what the Local Network check reports after Continue
APP_BIN = Path.home() / "Applications/Govee Lights.app/Contents/MacOS/Govee Lights"
govee_key = ""
govee_devices = []
govee_cache = {}
govee_lock = threading.Lock()
govee_read_at = 0.0
observed = {}  # last successful LAN sample, never persisted as a fresh baseline
command_at = {}
heard = {}  # light -> when a status sample last matched what we think its power is
unheard = {}  # light -> (the lost command's time, lost commands in a row): re-sent a few times before we believe the light
alive = {}  # light -> when it last answered a scan or a status check: nothing else makes a light reachable
undecided = {}  # light -> its state before a change made by hand, kept until the light answers after that change
check = threading.Event()  # a change went out: ask those lights now, not at the next round
NO_ANSWER = "no answer"
retry = {}  # light -> (tries, next try, monotonic): lights with an error get found and re-sent on their own
BACKOFF = (5, 10, 15, 30, 30) + (60,) * 9  # seconds before each try (~11 min): the page says "Reconnecting…", then shows Reconnect
LOST_TRIES = 3  # a light that ignores our power command this many times in a row is believed (someone else changed it)
# Lights drop commands sent back to back. With no gap, per-bulb mode came on for 5 of 12 lights across three runs
# (H608B, H612B, H16C0, H61D3); with a gap it came on for 12 of 12 (tested Nov 11, 2026). See docs/protocol.md.
GAP = 0.12  # seconds between commands to one light; stream frames are not held back
sent_at = {}  # light -> when its last command went out (time.monotonic())
SETTLE = 3  # seconds of full-rate frames after a command; then a still look repeats once a second, in case repeats make a strip flicker
DRAWING_FPS = max(f for f in range(1, FPS + 1) if FPS % f == 0 and 1 / f >= GAP)
outside = {}  # bounded, local power-change history
scene_cache = {}  # public SKU catalogs; no account key
scene_lock = threading.Lock()
paused = set()  # outside changes suspend streaming until a user action or their schedule
flashing = set()  # lights blinking right now for "which one is this?"
SAMPLE = DRY and os.environ.get("GOVEE_SAMPLE") == "1"
CLAUDE = shutil.which("claude") is not None
ask_on = True  # the user's Ask Claude choice; saves from before the choice count as on
fav_scenes = []  # Govee scene names the user starred on the Scenes page
model_ask = {}  # new-model popup per untested model: {"asks": times shown, "uses": looks set since, "done": reported}
MODEL_USES = 3  # looks set on a new model before the app asks how it went
extra_dim = False  # Settings: brightness under 1% darkens the streamed colors (the light's own brightness stops at 1)
used = ""  # last day a light was changed by hand (use_tick)
ping_on, pinged, install_id = True, "", os.urandom(8).hex()  # install_id: random, made once, so the daily count is installs, not pings; Settings: one anonymous daily count (ping_tick); last day sent
try_untested = False  # Settings: also stream per-bulb to models whose count nobody has confirmed (UNTESTED)


def short(dev):
    return dev.replace(":", "")[-4:].upper()  # the 4 characters the Govee app shows, e.g. H805D_1A2B


def per_bulb(cap):
    return cap["razer"] or cap.get("drawing", False)


def capability(dev):
    sku = (lights.get(dev) or found.get(dev) or {}).get("sku")
    cap = MODELS.get(sku) or ({"bulbs": UNTESTED[sku], "razer": True} if try_untested and sku in UNTESTED else BASIC)
    if sku in VARIABLE_BULBS and per_bulb(cap) and not cap.get("variable"):
        cap = dict(cap, variable=True)
    if sku in MAX_BULBS and per_bulb(cap):
        cap = dict(cap, max=MAX_BULBS[sku])
    n = (lights.get(dev) or {}).get("bulbs")  # the user's own count: strings can be unplugged or added
    return dict(cap, bulbs=min(n, cap.get("max", N))) if n and per_bulb(cap) else cap


def light_settings(key, p):
    cap = capability(key)
    if st.get(key, {}).get("effect") == "scene" and set(p) <= {"on", "brightness"}:
        return clean(p, cap["bulbs"])
    if not cap.get("drawing") and not cap["razer"] and not cap.get("cone") and p.get("effect") not in ("scene", "white"):
        p = {k: v for k, v in p.items() if k in ("on", "brightness", "colors", "kelvin")}
        p = dict(p, effect="solid", bulbs=None, animation=None)
        p["colors"] = p.get("colors", (st.get(key) or DEFAULT)["colors"])[:1]
    return clean(p, cap["bulbs"])


def reachable(key):
    return DRY or key in alive


def light_answered(key, asked, power=None):
    """A real reply, to a question sent at `asked`. It brings a lost light back and confirms the last change."""
    with lock:
        back = key not in alive
        alive[key] = time.monotonic()
        s, waiting = st.get(key), undecided.get(key)
        if waiting and waiting["sent"] is not None and asked >= waiting["sent"] and power in (None, s["on"]):
            del undecided[key]
        if back and s and s["error"]:
            retry[key] = (0, 0)  # re-send its look at the next tick


def hold(keys):
    """The lights that can take a change made by hand; raises if none can. Call it inside command_batch, before the change.
    A light that then stays silent goes back to the state kept here, so nothing fires when it returns hours later."""
    up = [k for k in keys if reachable(k)]
    if keys and not up:
        raise ValueError(f"Can’t reach {' and '.join(lights[k]['name'] for k in keys)}. Nothing changed.")
    for k in [] if DRY else up:
        s = st[k]
        before = undecided[k]["before"] if k in undecided else (dict(s, tile=s.get("tile"), history=list(s["history"])), k in paused)
        undecided[k] = {"before": before, "sent": None}
        batch.held.add(k)
    return up


def lose(key):
    """No answer: say so, and drop a change the light never confirmed."""
    with lock:
        alive.pop(key, None)
        waiting = undecided.pop(key, None)
        if key not in st:
            return
        if waiting:
            before, was_paused = waiting["before"]
            st[key].update(before)
            (paused.add if was_paused else paused.discard)(key)
            save()
        st[key]["error"] = NO_ANSWER


def settled(keys, timeout=15):
    """Wait until each light confirmed its change or was lost; the names of the lost ones."""
    end = time.monotonic() + timeout
    while any(k in undecided for k in keys) and time.monotonic() < end:
        time.sleep(0.05)
    return [lights[k]["name"] for k in keys if k in lights and (k in undecided or not reachable(k))]


def off_network(addr):
    """True when no network this computer is on holds the address. SO_DONTROUTE skips the router; nothing is sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_DONTROUTE, 1)
        try:
            s.connect((addr, 4003))
        except OSError as e:
            return e.errno == errno.ENETUNREACH
    return False


def add_light(dev, name, sku="", addr="", bulbs=None):
    lights[dev] = {"name": name, "sku": sku, "ip": addr} | ({"bulbs": bulbs} if bulbs else {})
    st.setdefault(dev, dict(DEFAULT, **light_settings(dev, {}), frame=[[0, 0, 0]] * capability(dev)["bulbs"], error=None, said=None, history=[]))
    schedule.setdefault(dev, {"use": True, "timers": []})


def lan_open():
    return sys.platform != "darwin" or lan_asked


def lan_gate():
    if not lan_open():
        raise OSError(errno.EHOSTUNREACH, "Local Network not asked yet")  # treated like a denied send


def lan_allowed():
    """macOS Local Network access: True, False (denied) or "unknown" (not asked yet, or no network). Probes at most every 2 s."""
    global lan_seen
    if sys.platform != "darwin":
        return True
    if not lan_open():
        return "unknown"
    if DRY:
        return {"allowed": True, "denied": False}.get(FAKE_NET, "unknown")
    if time.monotonic() - lan_seen[0] >= 2:
        # The scan group's discard port: a denied send fails with No route to host, and no light listens there.
        # Unicast is worse (a missing ARP reply gives the same error) and sends to the router are never blocked.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.sendto(b"", ("239.255.255.250", 9))
                ok = True
            except OSError as e:
                ok = False if e.errno == errno.EHOSTUNREACH else "unknown"
        if ok is True and lan_seen[1] is False:
            threading.Thread(target=wake, daemon=True).start()  # just allowed: bring the lights back
        lan_seen = (time.monotonic(), ok)
    return lan_seen[1]


def fallback_app():  # the no-swiftc build is a script, which macOS can't list under Local Network
    try:
        with APP_BIN.open("rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def wake():
    """Startup scan, then every saved look again, off lights too: a light that lost the stream (quit, update, sleep)
    may be playing an old Govee look, and the app must never say off while it is on. status_loop then checks."""
    try:
        print("found:", len(discover()) or "no lights yet (turn on LAN Control in the Govee Home app)")
    except OSError as e:
        print("scan failed:", type(e).__name__)
    for k in list(st):
        restore(k)


def restore(k):
    s = st[k]
    if k not in paused or s["effect"] in ("scene", "white"):  # outside changes stay until the user resumes
        try:
            reconnect(k)
        except (OSError, ValueError) as e:
            s["error"] = f"reconnect: {e}"


# Commit state together, then pace and send without holding the state lock.
# Each light waits only for earlier commands for that light. Frames never queue.
batch = threading.local()
tails = {}


@contextmanager
def command_batch(*, direct=False):
    if hasattr(batch, "out"):
        yield
        return
    out = batch.out = []
    rearm = batch.rearm = set()
    held = batch.held = set()
    errors = {}
    try:
        with lock:
            yield errors
    finally:
        del batch.out, batch.rearm, batch.held
        for key, cmd, data, streaming, cycle, previous, done in out:
            try:
                if previous:
                    previous.wait()
                if cycle == sleep_id:
                    dispatch(key, cmd, data, streaming, cycle)
            except Exception as e:
                if direct:
                    raise
                if key in st:
                    errors[key] = st[key]["error"] = f"send: {e}"
            finally:
                done.set()
        for key in rearm - errors.keys():
            threading.Timer(ARM_WAIT, arm, (key,)).start()
        if held:
            with lock:
                for key in held & undecided.keys():
                    undecided[key]["sent"] = time.monotonic()
            check.set()


def send(key, cmd, data, *, streaming=False):
    if not hasattr(batch, "out"):
        with command_batch(direct=True):
            send(key, cmd, data, streaming=streaming)
        return
    if cmd == "razer" and (not capability(key)["razer"] or key in paused or resting):
        return
    previous = tails.get(key)
    if previous and not previous.is_set() and (streaming or cmd == "razer" and data["pt"] != ARM_PT):
        return
    tails[key] = done = threading.Event()
    batch.out.append((key, cmd, data, streaming, sleep_id, previous, done))


def dispatch(key, cmd, data, streaming, cycle):
    if not DRY and (cmd != "razer" or data["pt"] == ARM_PT):  # stream frames are never held back
        at = max(time.monotonic(), sent_at.get(key, 0) + GAP)
        if streaming and at > time.monotonic():
            return  # a command owns this slot; never queue an old drawing
        sent_at[key] = at
        if not streaming:
            time.sleep(max(0, at - time.monotonic()))
    global sending
    with wire:
        if cycle != sleep_id:
            return
        if resting and threading.current_thread() is not restorer:
            if restorer is not None:
                wake_edits.add(key)
            return
        sending += 1
    try:
        transmit(key, cmd, data)
    finally:
        with wire:
            sending -= 1
            wire.notify_all()


def transmit(key, cmd, data):
    if cmd == "turn":
        command_at[key] = time.monotonic()
    if not DRY:
        lan_gate()
        sock.sendto(json.dumps({"msg": {"cmd": cmd, "data": data}}).encode(), ((lights.get(key) or found[key])["ip"], 4003))


def checksum(data):
    value = 0
    for byte in data:
        value ^= byte
    return value


def finish(data):
    return bytes(data).ljust(19, b"\0") + bytes([checksum(data)])


def encode_scene(param, code):
    """Port of wez/govee2mqtt src/ble.rs SetSceneCode::encode.

    This transports an existing effect; it does not compile animation frames.
    """
    raw = base64.b64decode(param, validate=True)
    if not raw or type(code) is not int or not 0 < code <= 65535:
        raise ValueError("Missing scene bytes or invalid scene code")
    chunks = [bytearray([0xa3, 0, 1, 0, 2]) + raw[:14]]
    for offset in range(14, len(raw), 17):
        chunks.append(bytearray([0xa3, len(chunks)]) + raw[offset:offset + 17])
    if len(chunks) > 255:
        raise ValueError("Too many A3 packets")
    chunks[0][3] = len(chunks)
    chunks[-1][1] = 0xff
    return [base64.b64encode(finish(c)).decode() for c in chunks] + [
        base64.b64encode(finish([0x33, 5, 4, code & 255, code >> 8])).decode()]


def encode_drawing(groups, bulb_count, background=(0, 0, 0)):
    """Encode one static A3 03 drawing as ptReal command strings."""
    if type(bulb_count) is not int or not 1 <= bulb_count <= N:
        raise ValueError("Invalid drawing bulb count")
    def rgb(color):
        if (not isinstance(color, (list, tuple)) or len(color) != 3 or
                any(type(v) is not int or not 0 <= v <= 255 for v in color)):
            raise ValueError("Drawing colors must be RGB bytes")
        return list(color)
    body = bytearray([2, 0, 100, *rgb(background), 0])
    groups = list(groups)
    if len(groups) > 255:
        raise ValueError("Too many drawing color groups")
    body[6] = len(groups)
    assigned = set()
    for color, indices in groups:
        indices = list(indices)
        if not indices or len(indices) > 255 or any(type(i) is not int or not 0 <= i < bulb_count or i in assigned
                                                   for i in indices) or len(set(indices)) != len(indices):
            raise ValueError("Invalid drawing bulb indices")
        assigned.update(indices)
        body.extend([len(indices), *rgb(color), *indices])
    remaining = body[14:]
    chunks = [remaining[i:i + 17] for i in range(0, len(remaining), 17)] or [b""]
    if 1 + len(chunks) > 255:
        raise ValueError("Too many drawing transfer frames")
    frames = [finish([0xa3, 0, 1, 1 + len(chunks), 3, *body[:14]])]
    frames.extend(finish([0xa3, 0xff if i == len(chunks) - 1 else i + 1, *chunk])
                  for i, chunk in enumerate(chunks))
    frames.append(finish([0x33, 5, 0x0a, 0x20, 3, 0, 0]))
    return [base64.b64encode(frame).decode() for frame in frames]


# Cone tree motion for each of our effects. Byte table from eanastasio2 (govee-local-api#436, tested on H6840 + H6841):
# 0 color cycle, 1 static stripes, 2 drifting stripes, 3 fill from bottom, 5 solid color jumps, 6 rotating stripes, 7 twinkle
CONE_FX = {"wave": 6, "chase": 6, "march": 6, "smoothwave": 2, "aurora": 2, "custom": 2, "shimmer": 7, "twinkle": 7,
           "fire": 7, "comet": 3, "breathe": 5, "rainbow": 0, "pattern": 1, "paint": 1}
RAINBOW = [[255, 0, 0], [255, 120, 0], [255, 220, 0], [0, 200, 0], [0, 80, 255], [75, 0, 200], [160, 0, 255]]


def encode_cone(effect, colors, speed, star=None):
    """One cone DIY effect as ptReal commands: star (8 colors) + 18 strands (up to 8 colors), then apply."""
    colors = [[int(v) for v in c] for c in colors[:8]] or [[255, 255, 255]]
    speed = max(1, min(100, round(speed * 50)))
    star = [v for i in range(8) for v in (star or colors[i % len(colors)])]  # the star needs exactly 8 colors or the tree part is ignored
    body = [0x58, 0x01, 0x1b, 0x00, speed, 8, *star, 0x02, effect, 0x01, speed, 0x05, len(colors)]
    for c in colors:
        body += c
    rest = body[15:]
    chunks = [rest[i:i + 17] for i in range(0, len(rest), 17)]
    packets = [[0xa3, 0, 1, 1 + len(chunks), *body[:15]]] + [
        [0xa3, 0xff if i == len(chunks) - 1 else i + 1, *c] for i, c in enumerate(chunks)] + [[0x33, 5, 0x0a, 0xff]]
    return [base64.b64encode(finish(c)).decode() for c in packets]


def cone(key, s):
    """Play the closest cone motion; a one-color solid look already went out as colorwc."""
    if s["effect"] == "solid" or s["effect"] == "white":
        return
    colors = RAINBOW if s["effect"] == "rainbow" else s["colors"]
    packets = encode_cone(CONE_FX.get(s["effect"], 2), colors, s["speed"])
    for _ in range(2):  # UDP drops packets when many lights get commands; the reporter resends 2-3 times
        send(key, "ptReal", {"command": packets})


def drawing_from_colors(colors):
    """Choose the most common color as background and group the other bulb indices."""
    if not isinstance(colors, list) or not 1 <= len(colors) <= N:
        raise ValueError("Invalid drawing colors")
    counts = {}
    for color in colors:
        if (not isinstance(color, (list, tuple)) or len(color) != 3 or
                any(type(v) is not int or not 0 <= v <= 255 for v in color)):
            raise ValueError("Drawing colors must be RGB bytes")
        key = tuple(color)
        counts[key] = counts.get(key, 0) + 1
    background = max(counts, key=counts.get)
    groups = {}
    for i, color in enumerate(colors):
        key = tuple(color)
        if key != background:
            groups.setdefault(key, []).append(i)
    return encode_drawing(groups.items(), len(colors), background)


def filter_scene_catalog(catalog):
    if catalog.get("status") != 200:
        raise ValueError("Govee catalog unavailable")
    categories = []
    for category in catalog["data"]["categories"]:
        scenes = []
        for scene in category["scenes"]:
            effect = next((e for e in scene.get("lightEffects", []) if e.get("scenceParam") and e.get("sceneCode")), None)
            if effect:
                encode_scene(effect["scenceParam"], effect["sceneCode"])
                scenes.append({"name": scene["sceneName"], "param": effect["scenceParam"], "code": effect["sceneCode"]})
        categories.append({"name": category["categoryName"], "scenes": scenes})
    return categories


def disk_scenes():
    path = SAVE.with_name(SAVE.stem + "-scenes.json")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError):
        data = {}
    return path, data if isinstance(data, dict) else {}


def scene_catalog(sku, *, refresh=True):
    # Replaying saved scenes and rendering Live must never wait for a catalog request.
    if sku in scene_cache:
        return scene_cache[sku]
    categories = None
    if refresh:
        try:
            req = request.Request("https://app2.govee.com/appsku/v1/light-effect-libraries?" + urlencode({"sku": sku}), headers={
                "AppVersion": "6.5.02", "User-Agent": "GoveeHome/6.5.02 (com.ihoment.GoVeeSensor; build:2; iOS 16.5.0) Alamofire/5.6.4"})
            with request.urlopen(req, timeout=15) as response:
                raw = response.read(20_000_001)
            if len(raw) > 20_000_000:  # H616D's list is 5.6 MB; only the names and codes are kept
                raise ValueError("Catalog too large")
            categories = filter_scene_catalog(json.loads(raw))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    with scene_lock:
        path, cached = disk_scenes()
        if categories is None:
            return {"categories": cached.get(sku, []), "offline": True}
        cached[sku] = categories
        try:
            write_state(path, cached)
        except OSError:
            pass  # memory catalog still works if the cache directory is read-only
        scene_cache[sku] = {"categories": categories, "offline": False}
        return scene_cache[sku]


def scenes_for_light(dev):
    keys = list(lights) if dev == "all" else [dev]
    if not keys or any(k not in lights for k in keys):
        raise ValueError("Pick a light first")
    catalogs = [scene_catalog(lights[k]["sku"]) for k in keys]
    # All offers only names every selected SKU can play, with each SKU's own bytes.
    common = set.intersection(*[{s["name"] for c in cat["categories"] for s in c["scenes"]} for cat in catalogs])
    shown = [s for c in catalogs[0]["categories"] for s in c["scenes"] if s["name"] in common]
    return {"categories": [{"name": c["name"], "scenes": [s["name"] for s in c["scenes"] if s["name"] in common]} for c in catalogs[0]["categories"]],
            "palettes": {s["name"]: p for s in shown if (p := scene_palette(s["param"]))},  # scenes whose bytes don't decode get no preview
            "offline": any(cat["offline"] for cat in catalogs)}


def play_scene(keys, name, *, remember=True, persist=True, settings=None, tile=None):
    if not isinstance(name, str):
        raise ValueError("Pick a scene")
    commands = {}
    for key in keys:
        catalog = scene_catalog(lights[key]["sku"], refresh=False)
        scene = next((s for c in catalog["categories"] for s in c["scenes"] if s["name"] == name), None)
        if scene is None:
            raise ValueError("Scene unavailable for " + lights[key]["name"])
        commands[key] = encode_scene(scene["param"], scene["code"])
    with command_batch():
        for key, packets in commands.items():
            paused.add(key)
            try:
                if settings:
                    power(key, settings)
                send(key, "ptReal", {"command": packets})
                error = None if reachable(key) else NO_ANSWER
            except OSError as e:  # unreachable: keep the new look; reconnect_tick plays it when the light is back
                error = f"send: {e}"
            if remember:
                st[key]["history"] = (st[key]["history"] + [look_snapshot(st[key])])[-HISTORY:]
            st[key].update(settings or {}, effect="scene", scene=name, tile=tile or None, error=error)
            if persist:
                save()
    return True


def scene_palette(param):
    """A scene's RGB colors, in order (H805D block layout; all catalog scenes fit it). [] if the bytes don't fit."""
    try:
        raw, pos, out = base64.b64decode(param), 1, []
        for _ in range(raw[0]):
            start = pos + 1
            pos = start + raw[pos]
            c = start + 7 + 6 * raw[start + 5]
            out += [list(raw[i:i + 3]) for i in range(c + 3, c + 3 + 3 * raw[c + 2], 3)]
        return [] if pos != len(raw) else [c for i, c in enumerate(out) if c not in out[:i]]
    except (ValueError, TypeError, IndexError):
        return []


def scene_colors(key, name):
    catalog = scene_catalog(lights[key]["sku"], refresh=False)
    scene = next((s for c in catalog["categories"] for s in c["scenes"] if s["name"] == name), None)
    return scene_palette(scene["param"]) if scene else []


def scene_frame(key, colors=None):
    """Preview bulbs in bands of six. The light runs the motion in firmware."""
    if colors is None:
        colors = scene_colors(key, st[key]["scene"])
    return [colors[i // 6 % len(colors)] for i in range(capability(key)["bulbs"])] if colors else None


def razer(key, raw):
    if not capability(key)["razer"]:
        return
    send(key, "razer", {"pt": base64.b64encode(bytes(raw + [checksum(raw)])).decode()})


def drawing(key, colors, *, streaming=False):
    if capability(key).get("drawing"):
        send(key, "ptReal", {"command": drawing_from_colors(colors)}, streaming=streaming)


def chroma_gamma(colors, gamma):
    """Re-encode each color's minor channels against its brightest one, c' = max * (c/max)**g, weighted
    by saturation so near-whites keep no tint. Ported from andyed/suffuse scripts/lan.mjs chromaGamma."""
    if not gamma:
        return colors
    out = []
    for c in colors:
        ch = [max(0, v) for v in c]
        m = max(ch)
        if not m:
            out.append([0, 0, 0]); continue
        u = max(0, min(1, ((m - min(ch)) / m - .05) / .3))  # identity at saturation .05, full from .35
        fade = u * u * (3 - 2 * u)
        px = []
        for v, g in zip(ch, gamma):
            e = 1 + (g - 1) * fade
            enc = v if v == m or e == 1 else m * (v / m) ** e
            px.append(round(enc) if enc >= 1 else 0)  # below one step is off, so it cannot flicker back on
        out.append(px)
    return out


def razer_frame(colors):
    body = [0xB0, 0x00, len(colors)] + [max(0, min(255, int(v))) for c in colors for v in c]  # 0x00 = no blend
    n = len(body) - 1  # 16-bit length: 84+ colors need the high byte
    return [0xBB, n >> 8, n & 255] + body


ARM = [0xBB, 0x00, 0x01, 0xB1, 0x01]  # per-bulb mode on; re-sending it while streaming blacks the strip out
ARM_WAIT = 1.5  # seconds (0.5 was too short for one H805D) after a power command before per-bulb mode goes on
ARM_PT = base64.b64encode(bytes(ARM + [0x0A])).decode()  # ARM as it goes out, with its checksum


def mix(a, b, t):
    return [x + (y - x) * t for x, y in zip(a, b)]


def scale(c, k):
    return [v * k for v in c]


def hashf(i, k):  # stable 0..1 noise per bulb and time step
    return random.Random(i * 7919 + k * 104729).random()


def clean_animation(a, n=N):
    if not isinstance(a, dict) or set(a) - {"frames", "shift", "motion", "block"}:
        raise ValueError("Animation needs frames, optional shift and motion.")
    frames = a.get("frames")
    if not isinstance(frames, list) or not 1 <= len(frames) <= 16:
        raise ValueError("Animation needs 1-16 frames.")
    shift, motion = a.get("shift", 0), a.get("motion", "forward")
    block = a.get("block", 1)
    if type(block) is not int or not 1 <= block <= n:
        raise ValueError(f"Animation block must be 1-{n} bulbs.")
    if type(shift) is not int or not -n <= shift <= n or motion not in ("forward", "center", "outward"):
        raise ValueError("Invalid animation motion or shift.")
    out = []
    for f in frames:
        if not isinstance(f, dict) or set(f) - {"pattern", "duration", "fade"}:
            raise ValueError("Invalid animation frame.")
        pattern = rgb_list(f.get("pattern"), n)
        duration, fade = f.get("duration"), f.get("fade", 0)
        if type(duration) not in (int, float) or not 1 / FPS <= duration <= 60:
            raise ValueError("Frame duration must be 1/12 to 60 seconds.")
        if type(fade) not in (int, float) or not 0 <= fade <= 1:
            raise ValueError("Fade must be 0-1 of the frame duration.")
        out.append({"pattern": pattern, "duration": duration, "fade": fade})
    return {"frames": out, "shift": shift, "motion": motion, "block": block}


def rgb_list(cs, limit):
    if (not isinstance(cs, list) or not 1 <= len(cs) <= limit or
        any(not isinstance(c, list) or len(c) != 3 or
            any(type(v) is not int or not 0 <= v <= 255 for v in c) for c in cs)):
        raise ValueError(f"Use 1-{limit} RGB colors with integer channels 0-255.")
    return cs


def custom_frame(a, t, n, sp=1):
    if a is None:
        return [SILVER] * n
    fs = a["frames"]
    # every frame lasts a whole number of sent frames, so each step shows equally long (no 2-3-2 jerk)
    ticks = [max(1, round(f["duration"] * FPS / sp)) for f in fs]
    loops, at = divmod(round(t * FPS), sum(ticks))  # snap to the nearest sent frame, so a late send still lands on its tick
    j = 0
    while j < len(fs) - 1 and at >= ticks[j]:
        at -= ticks[j]
        j += 1
    f, nxt = fs[j], fs[(j + 1) % len(fs)]
    step = int(loops) * len(fs) + j
    blend = max(0, (at / ticks[j] - 1 + f["fade"]) / f["fade"]) if f["fade"] else 0
    out = []
    for i in range(n):
        x = min(i, n - 1 - i) if a["motion"] != "forward" else i
        if a["motion"] == "outward":
            x = -x
        c = f["pattern"][((x - step * a["shift"]) // a.get("block", 1)) % len(f["pattern"])]
        d = nxt["pattern"][((x - (step + 1) * a["shift"]) // a.get("block", 1)) % len(nxt["pattern"])]
        out.append(mix(c, d, blend))
    return out


def cycle(cs, turns, ease=lambda b: b):
    """The colors in a loop: each one eases into the next. With 2 colors it is the old sine fade."""
    x = turns % 1 * len(cs)
    j = int(x) % len(cs)
    return mix(cs[j], cs[(j + 1) % len(cs)], ease((1 - math.cos(math.pi * (x - int(x)))) / 2))


def ramp(cs, f):
    """f 0..1 along the colors in order, like a gradient."""
    x = f * (len(cs) - 1)
    j = min(int(x), len(cs) - 2) if len(cs) > 1 else 0
    return mix(cs[j], cs[min(j + 1, len(cs) - 1)], x - j)


def ticked(t, rate):
    """Steps taken by time t at `rate` steps/s, each step a whole number of sent frames, so every jump lands in time (no 6-7-7 jerk)."""
    return round(t * FPS) // max(1, round(FPS / max(rate, 1e-6)))


def render(p, t, n=N):
    """One frame of n colors for settings p at time t (seconds)."""
    cs, sp, amt, e = p["colors"] or [SILVER], p["speed"], p["amount"], p["effect"]
    c0 = cs[0]
    if e == "custom":
        return custom_frame(p.get("animation"), t, n, sp)  # speed plays the animation faster or slower
    if e == "solid":
        return [c0] * n
    if e == "white":
        return [kelvin_rgb(p.get("kelvin") or 2700)] * n
    if e == "pattern":
        return [cs[i % len(cs)] for i in range(n)]
    if e == "paint":
        return (p["bulbs"] or [c0] * n)[:n]
    others = cs[1:] or cs  # sparkle and comet-head colors
    if e == "smoothwave":  # the colors in order flow down the strip, each fading into the next
        return [cycle(cs, (t * sp * 1.2 - i * amt * 0.38) / len(cs)) for i in range(n)]
    if e == "wave":  # same, but holds each color then switches fast
        return [cycle(cs, (t * sp * 3 - i * amt * 0.38) / len(cs), lambda v: v * v * (3 - 2 * v)) for i in range(n)]
    if e == "chase":
        shift, block = ticked(t, sp * 6), max(1, int(1 + amt * 6))
        return [cs[((i + shift) // block) % len(cs)] for i in range(n)]
    if e == "march":  # the colors in order, one per bulb, all stepping one bulb along at a time
        step = ticked(t, sp * 4)
        return [cs[(i - step) % len(cs)] for i in range(n)]
    if e == "breathe":
        k = 0.15 + 0.85 * (math.sin(t * sp * 1.5) + 1) / 2
        return [scale(cs[i % len(cs)], k) for i in range(n)]
    if e == "rainbow":
        return [[255 * max(0, min(1, abs(((i / n + t * sp * 0.1) % 1 * 6 + o) % 6 - 3) - 1)) for o in (0, 4, 2)]
                for i in range(n)]
    if e == "twinkle":  # base color, random bulbs flash to the sparkle color and fade
        out, step = [], t * sp * 4
        for i in range(n):
            k = int(step + seeds[i % N])
            age = step + seeds[i % N] - k  # 0..1 inside this bulb's slot
            lit = hashf(i, k) < amt * 0.5
            out.append(mix(c0, others[int(hashf(i, k + 7) * len(others)) % len(others)], (1 - age) ** 2) if lit else c0)
        return out
    if e == "comet":  # bright heads with fading tails run down the strip
        out, gap = [], max(8, int(n * (1.1 - amt)))
        head = t * sp * 20
        for i in range(n):
            d = (head - i) % gap
            out.append(mix(c0, others[int((head - i) // gap) % len(others)], max(0.0, 1 - d / (gap * 0.45))))
        return out
    if e == "fire":  # warm flicker
        out, k = [], ticked(t, sp * 10)
        for i in range(n):
            f = hashf(i, k) * 0.6 + hashf(i // 3, k + 1) * 0.4
            out.append(scale(ramp(cs, f), 1 - amt * 0.6 * (1 - f)))
        return out
    if e == "aurora":  # slow color bands drifting through all colors
        out = []
        for i in range(n):
            out.append(ramp(cs, (math.sin(i / n * 6.283 * (1 + amt * 2) + t * sp * 0.8) + 1) / 2))
        return out
    # shimmer: the colors in order drift slowly down the strip while each bulb twinkles on its own clock
    out = []
    for i in range(n):
        ph = seeds[i % N] + t * sp * rates[i % N] * 2.2
        c = cycle(cs, (t * sp * 0.4 - i * 0.25) / len(cs))
        tw = ((math.sin(ph) + 1) / 2) ** 2
        c = scale(c, 1 - amt * 0.7 * (1 - tw))
        if tw > 0.93:
            c = mix(c, SILVER, (tw - 0.93) / 0.07 * amt)
        out.append(c)
    return out


def dim(colors, b):
    """Extra dim: under 1% the light sits at its lowest step and the colors darken, to a tenth at 0%. Lit channels stay at least 1, so 0% is still on."""
    if b >= 1:
        return colors
    f = 0.1 + 0.9 * b
    return [[max(1, round(v * f)) if v else 0 for v in c] for c in colors]


def kelvin_rgb(k):
    """On-screen color of white at k kelvin, for the preview and slider. Tanner Helland's fit, eased 45% toward
    white: the raw fit is lamp-filament orange, while a warm white bulb reads as a soft cream to the eye."""
    t = k / 100
    r = 255 if t <= 66 else 329.7 * (t - 60) ** -0.1332
    g = 99.47 * math.log(t) - 161.12 if t <= 66 else 288.12 * (t - 60) ** -0.0755
    b = 255 if t >= 66 else 0 if t <= 19 else 138.52 * math.log(t - 10) - 305.04
    return [int(c + (255 - c) * 0.45) for c in (max(0, min(255, v)) for v in (r, g, b))]


def look(s):
    return {k: s.get(k) for k in KEYS}


def look_snapshot(s):
    return look(s) | ({"tile": s["tile"]} if s.get("tile") else {})


def tile_id(value):
    if isinstance(value, str) and 0 < len(value) <= 64:
        kind, _, name = value.partition(":")
        if kind in ("saved", "preset", "effect") and name:
            return value


def write_state(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.touch(mode=0o600, exist_ok=True)
    tmp.chmod(0o600)
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def save():
    global themes_revision, saved_themes
    data = {k: {"look": look_snapshot(s), "history": s["history"]} for k, s in st.items()}
    data["_lights"] = lights
    data["_themes"] = themes
    data["_schedule"] = schedule
    data["_location"] = location
    data["_govee_key"] = govee_key
    data["_outside"] = outside
    data["_paused"] = sorted(paused)
    data["_ask"] = ask_on
    data["_try_untested"] = try_untested
    data["_extra_dim"] = extra_dim
    data["_ping"] = ping_on
    data["_pinged"] = pinged
    data["_install_id"] = install_id
    data["_fav_scenes"] = fav_scenes
    data["_model_ask"] = model_ask
    data["_lan_asked"] = lan_asked
    data["_phone_access"] = {"enabled": phone_enabled, "secret": phone_secret,
                             "multiple": phone_multiple, "device": phone_device, "old": phone_old_link}
    try:
        write_state(SAVE, data)
        # Restore content without ever reviving a revoked phone link or cloud key.
        try:
            content = {k: data[k] for k in (*st, "_lights", "_themes", "_schedule",
                                             "_location", "_try_untested", "_extra_dim", "_paused")}
            write_state(SAVE.with_name(SAVE.name + ".recovery"), content)
        except OSError as e:
            print("could not save recovery copy:", type(e).__name__)
        if themes != saved_themes:
            themes_revision += 1
            saved_themes = themes.copy()
        return True
    except OSError as e:
        print("could not save:", type(e).__name__)


def load():
    global saved_themes
    bad = False
    def keep_bad():
        backup = SAVE.with_name(SAVE.name + ".bad")
        try:
            if not backup.exists():
                shutil.copy2(SAVE, backup)
                backup.chmod(0o600)
        except OSError as e:  # a read-only folder must not stop the app from starting
            print("could not back up state.json:", type(e).__name__)
    try:
        data = json.loads(SAVE.read_text())
    except OSError:
        return
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        keep_bad()
        data = {}
    if any(not isinstance(data.get(k), dict) for k in ("_lights", "_themes", "_schedule")):
        try:
            recovery = json.loads(SAVE.with_name(SAVE.name + ".recovery").read_text())
        except (OSError, ValueError, RecursionError):
            recovery = None
        if isinstance(recovery, dict) and isinstance(recovery.get("_lights"), dict):
            keep_bad()
            for k in (*recovery.get("_lights", {}), "_lights", "_themes", "_schedule",
                      "_location", "_try_untested", "_extra_dim", "_paused"):
                if k in recovery and (k not in data or k in ("_lights", "_themes", "_schedule") and not isinstance(data[k], dict)):
                    data[k] = recovery[k]
    def section(name):
        nonlocal bad
        value = data.get(name, {})
        if not isinstance(value, dict):
            bad = True
            return {}
        return value
    global location, govee_key, ask_on, lan_asked, try_untested, fav_scenes, model_ask, extra_dim, ping_on, pinged, install_id
    global phone_enabled, phone_secret, phone_multiple, phone_device, phone_old_link
    phone = section("_phone_access")
    token = phone.get("secret")
    phone_secret = token if isinstance(token, str) and re.fullmatch(r"[a-zA-Z0-9_-]{43}", token) else ""
    phone_enabled = phone.get("enabled") is True and bool(phone_secret)
    phone_multiple = phone.get("multiple") is True
    device = phone.get("device")
    phone_device = device if isinstance(device, str) and DEVICE_KEY.fullmatch(device) else ""
    old = phone.get("old")
    phone_old_link = old if isinstance(old, str) and re.fullmatch(r"[0-9a-f]{64}", old) else ""
    govee_key = data.get("_govee_key", "")
    if not isinstance(govee_key, str):
        bad, govee_key = True, ""
    for name in ("_ask", "_lan_asked", "_try_untested", "_extra_dim", "_ping"):
        if name in data and type(data[name]) is not bool:
            bad = True
    ask_on = data.get("_ask") is not False
    try_untested = data.get("_try_untested") is True  # before the lights load: it decides how many bulbs each has
    lan_asked = data.get("_lan_asked") is True
    ping_on = data.get("_ping") is not False
    pinged = data.get("_pinged") if isinstance(data.get("_pinged"), str) else ""
    if isinstance(data.get("_install_id"), str):
        install_id = data["_install_id"]
    extra_dim = data.get("_extra_dim") is True  # before the looks load: it decides if a saved brightness under 1 stays
    asks = data.get("_model_ask", {})
    if isinstance(asks, dict):
        model_ask = {k: {f: v[f] for f in ("asks", "uses", "done") if type(v.get(f)) is (bool if f == "done" else int)}
                     for k, v in list(asks.items())[:200] if isinstance(k, str) and 0 < len(k) <= 32 and isinstance(v, dict)}
    favs = data.get("_fav_scenes", [])
    if isinstance(favs, list) and all(isinstance(f, str) and 0 < len(f) <= 80 for f in favs):
        fav_scenes = favs[:200]
    else:
        bad = True
    for dev, v in section("_lights").items():
        if (not isinstance(dev, str) or not 0 < len(dev) <= 64 or not isinstance(v, dict) or
            any(not isinstance(v.get(x, ""), str) for x in ("name", "sku", "ip")) or not ok_bulbs(v.get("bulbs"))):
            bad = True
            continue
        add_light(dev, (v.get("name") or "Light")[:MAX_NAME], v.get("sku", ""), v.get("ip", ""), v.get("bulbs"))
    if data.get("_location") is not None:
        try:
            location = clean_location(*data["_location"])
        except (TypeError, ValueError):
            bad = True
    for k, v in section("_schedule").items():
        if k in schedule:
            try:
                if (not isinstance(v, dict) or type(v.get("use", True)) is not bool or
                    "timers" in v and not isinstance(v["timers"], list)):
                    raise ValueError("Invalid saved schedule")
                schedule[k] = migrate(v)
                if "timers" in v and len(schedule[k]["timers"]) != len(v["timers"]):
                    bad = True
            except (ValueError, TypeError, AttributeError):
                bad = True
    for name, p in section("_themes").items():
        try:
            if not isinstance(p, dict):
                raise ValueError("Invalid saved theme")
            themes[str(name)[:40]] = clean(p)
        except (ValueError, TypeError, OverflowError):
            bad = True
    saved_themes = themes.copy()
    for k in st:
        if k not in data or not isinstance(data[k], dict):
            bad = True
            st[k]["on"] = False
            continue
        d = data[k]
        history = d.get("history", [])
        if not isinstance(history, list):
            bad, history = True, []
        valid = []
        for h in history[-HISTORY:]:
            try:
                if not isinstance(h, dict):
                    raise ValueError("Invalid saved history")
                item = clean(dict(DEFAULT, **h)) | ({"woke": True} if h.get("woke") is True else {})
                if tile := tile_id(h.get("tile")):
                    item["tile"] = tile
                valid.append(item)
            except (ValueError, TypeError, OverflowError):
                bad = True
        try:
            raw = d.get("look", {})
            if not isinstance(raw, dict):
                raise ValueError("Invalid saved look")
            previous = clean(dict(DEFAULT, **raw))
            try:
                current = light_settings(k, previous)
            except ValueError:  # older saves may have treated a smaller strip as an 84-slot strip
                current = light_settings(k, dict(previous, effect="solid", animation=None))
                if not capability(k).get("drawing"):
                    valid.append(previous)
            st[k].update(current, tile=tile_id(raw.get("tile")) if current["effect"] == previous["effect"] else None)
        except (ValueError, TypeError, OverflowError):
            bad = True
            st[k]["on"] = False  # a corrupt look must not turn a light on at startup
        st[k]["history"] = valid[-HISTORY:]
    for k, events in section("_outside").items():
        if k not in st:
            continue
        if not isinstance(events, list):
            bad = True
            continue
        valid = []
        for event in events[-500:]:
            try:
                if not isinstance(event, dict) or type(event.get("on")) is not bool:
                    raise ValueError("Invalid power event")
                dt.datetime.fromisoformat(event["at"])
                valid.append({"at": event["at"], "on": event["on"]})
            except (KeyError, ValueError, TypeError):
                bad = True
        outside[k] = valid
    saved_paused = data.get("_paused", [])
    if not isinstance(saved_paused, list) or any(not isinstance(k, str) for k in saved_paused):
        bad = True
    else:
        paused.update(k for k in saved_paused if k in st)
    paused.update(k for k, v in st.items() if v["effect"] in ("scene", "white"))
    if bad:
        keep_bad()


def clean(p, n=N):
    """Validate settings from the UI or Claude."""
    p = {k: v for k, v in p.items() if k in KEYS}
    if "kelvin" in p and (type(p["kelvin"]) not in (int, float) or not 2000 <= p["kelvin"] <= 9000):
        raise ValueError("White goes from 2000 K (warm) to 9000 K (cool).")
    if "kelvin" in p:
        p["kelvin"] = int(p["kelvin"])
    if "effect" in p and p["effect"] not in (*EFFECTS, "scene", "white"):
        raise ValueError(f"effect must be one of {EFFECTS}")
    if p.get("scene") is not None and (not isinstance(p["scene"], str) or not 0 < len(p["scene"]) <= 200):
        raise ValueError("Invalid scene name")
    if p.get("effect") == "scene" and not p.get("scene"):
        raise ValueError("Scene name required")
    if "animation" in p and p["animation"] is not None:
        p["animation"] = clean_animation(p["animation"], n)
        if p.get("effect", "custom") == "custom":  # effects and their previews use the animation's own colors, not the old gold/white
            p["colors"] = list({tuple(c): c for f in p["animation"]["frames"] for c in f["pattern"]}.values())[:6]
    if "colors" in p:
        p["colors"] = rgb_list(p["colors"], 6)
    if p.get("bulbs") is not None:
        b = rgb_list(p["bulbs"], N)
        p["bulbs"] = [b[i % len(b)] for i in range(n)]  # a short pattern repeats along the light
    for k, hi in (("speed", 5.0), ("amount", 1.0)):  # amount over 1 drives fire and shimmer negative
        if k in p:
            p[k] = max(0.05, min(hi, float(p[k])))
    if "brightness" in p:
        b = max(0.0, min(100.0, float(p["brightness"])))
        p["brightness"] = round(b, 2) if b < 1 and extra_dim else max(1, int(b))
    if "on" in p:
        if type(p["on"]) is not bool:
            raise ValueError("Power must be true or false.")
    return p


def push(key, p, remember=True, *, persist=True, tile=None, group_tile=False):
    """Send settings to the light, then save them. If the light can't be reached the look is still saved with an error,
    and reconnect_tick sends it when the light is back (the user never has to ask twice)."""
    s = st[key]
    if tile and tile.startswith("effect:") and s["effect"] == "scene" and "colors" not in p:
        if colors := scene_colors(key, s["scene"])[:6]:
            p = p | {"colors": colors, "animation": None, "bulbs": None}
    p = light_settings(key, p)
    if p.get("effect") == "scene":
        return play_scene([key], p["scene"], remember=remember, persist=persist, settings=p, tile=tile)
    if st[key]["effect"] == "scene" and not any(k in p for k in ("effect", "colors", "bulbs", "animation")):
        try:
            power(key, p)
        except OSError as e:
            p["error"] = f"send: {e}"
        st[key].update(p)
        if persist:
            save()
        return False
    p["scene"] = None
    if st[key]["effect"] == "scene" and "effect" not in p or st[key]["effect"] == "white" and any(k in p for k in ("colors", "bulbs", "animation")) and "effect" not in p:
        p["effect"] = "solid"
    white = p.get("effect", st[key]["effect"]) == "white"  # the light's own white LEDs: one still color, no per-bulb stream
    if white:
        paused.add(key)
    else:
        paused.discard(key)
    failed = None
    try:
        cone_motion = capability(key).get("cone") and p.get("effect", st[key]["effect"]) not in ("solid", "white")
        if (white or not per_bulb(capability(key))) and not cone_motion and p.get("on", st[key]["on"]):  # a color command can wake a light that is off; it also ends per-bulb mode
            k = p.get("kelvin", st[key]["kelvin"]) if white else 0
            c = kelvin_rgb(k) if white else dim([(p.get("colors") or st[key]["colors"])[0]], p.get("brightness", st[key]["brightness"]))[0]
            send(key, "colorwc", {"color": dict(zip(("r", "g", "b"), c)), "colorTemInKelvin": k})
        power(key, p)
    except OSError as e:
        failed = f"send: {e}"
    with lock:
        s = st[key]
        before = look_snapshot(s)
        s.update(p)
        cap = capability(key)
        s["frame"] = [[int(v) for v in c] for c in render(s, frame_time(cap, time.time()), cap["bulbs"])]
        changed = any(s[k] != before[k] for k in KEYS if k not in ("on", "brightness"))
        if tile is not None or changed:
            s["tile"] = tile or None
        added = remember and (changed or s.get("tile") != before.get("tile") or group_tile)
        if added:  # only looks go in undo, not on/off taps; a look that also turned the light on (or off) undoes that too
            s["history"] = (s["history"] + [before | ({"woke": True} if before["on"] != s["on"] else {})])[-HISTORY:]
        s["error"] = failed or (None if reachable(key) else NO_ANSWER)  # a packet that left is not an answer
        sku = (lights.get(key) or {}).get("sku")
        if added and sku and sku not in MODELS:  # a new model in real use: counts toward the "how did it look?" ask
            m = model_ask.setdefault(sku, {})
            m["uses"] = m.get("uses", 0) + 1
        if persist:
            save()
    if s["on"] and not white and not failed and not resting:
        if "on" in p and not DRY:  # a power command makes the light reload its own last look; an ARM sent before that is undone
            if hasattr(batch, "rearm"):
                batch.rearm.add(key)
            else:
                threading.Timer(ARM_WAIT, arm, (key,)).start()
        else:
            arm(key)
    return added


def power(key, p):
    """Power, then brightness only if the light ends up on: a brightness command turns an off light on (H805D, Dec 8)."""
    if "on" in p:
        send(key, "turn", {"value": 1 if p["on"] else 0})
    if p.get("on", st[key]["on"]) and ("on" in p or "brightness" in p):  # turning on also restores our brightness
        send(key, "brightness", {"value": max(1, int(p.get("brightness", st[key]["brightness"])))})  # the light's lowest step; extra dim goes on in the colors


def arm(key):
    """Apply the selected per-bulb backend if this light still wants it."""
    s = st.get(key)
    if not s or not s["on"] or key in paused or resting:
        return
    try:
        if capability(key).get("cone"):
            cone(key, s)
        elif capability(key).get("drawing"):
            sku = (lights.get(key) or found.get(key) or {}).get("sku")
            drawing(key, dim(chroma_gamma(s["frame"], GAMMA.get(sku)), s["brightness"]))
        else:
            razer(key, ARM)
    except OSError as e:
        s["error"] = f"send: {e}"


def undo_look(last):
    return {k: v for k, v in last.items() if k not in ("on", "brightness", "woke")} | (
        {"on": last["on"]} if last.get("woke") else {})


def undo_settings(key, stop=False):
    s = st[key]
    if s["history"]:
        return undo_look(s["history"][-1])
    if stop:
        return {"effect": "solid", "colors": s["colors"], "animation": None, "bulbs": None}
    raise ValueError("Nothing to undo.")


def undo(key, *, persist=True, stop=False):
    with command_batch():
        settings = undo_settings(key, stop)
        tile = settings.pop("tile", "")
        push(key, settings, remember=False, persist=False, tile=tile)
        if st[key]["history"]:
            st[key]["history"].pop()
        if persist:
            save()


def stream_fps(cap):
    # Drawing commands need GAP between sends. Use a divisor so shared ticks coincide.
    return DRAWING_FPS if cap.get("drawing") else FPS


def frame_time(cap, now):
    fps = stream_fps(cap)
    return int(now * fps) / fps


def stream_frame(key, s, cap, tick):
    try:
        sku = (lights.get(key) or found.get(key) or {}).get("sku")
        previous = s.get("frame")
        frame = [[int(v) for v in c] for c in render(s, tick / FPS, cap["bulbs"])]
        colors = dim(chroma_gamma(frame, GAMMA.get(sku)), s["brightness"])
        with command_batch():
            # A new look, reconnect or command may have superseded this render.
            if (int(time.time() * FPS) != tick or st.get(key) is not s or s.get("frame") is not previous
                    or not s["on"] or key in paused or resting):
                return
            s["frame"] = frame
            if cap.get("drawing"):
                drawing(key, colors, streaming=True)
            else:
                razer(key, razer_frame(colors))
    except Exception as e:
        s["error"] = f"stream: {e}"


def streamer():
    pending = {}
    with ThreadPoolExecutor() as pool:
        while True:
            tick = int(time.time() * FPS)
            pending = {k: job for k, job in pending.items() if not job.done()}
            for key, s in list(st.items()):
                cap = capability(key)
                if key in pending or not per_bulb(cap) or not s["on"] or key in paused or resting:
                    continue
                if cap.get("drawing") and (s["effect"] in STATIC_EFFECTS or tick % (FPS // stream_fps(cap))):
                    continue
                if s["effect"] in STATIC_EFFECTS and tick % FPS and time.monotonic() - sent_at.get(key, 0) > SETTLE:
                    continue
                pending[key] = pool.submit(stream_frame, key, s, cap, tick)
            time.sleep(max(0, (tick + 1) / FPS - time.time()))


def live_preview(s, now):
    if (not s or not s["on"] or not s.get("reachable", True) or s["paused"] or not per_bulb(s["capabilities"])
            or s["effect"] in STATIC_EFFECTS or s["effect"] == "custom" and not s.get("animation")):
        return None
    cap = s["capabilities"]
    fps = stream_fps(cap)
    tick = int(now * fps) - 1
    frames = bytes(int(v) for i in range(tick, tick + 3 * fps + 2)
                   for rgb in render(s, i / fps, cap["bulbs"]) for v in rgb)
    return {"at": now * 1000, "tick": tick, "fps": fps,
            "rgb": base64.b64encode(frames).decode("ascii")}


def clean_location(lat, lon):
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):  # also rejects NaN
        raise ValueError("Latitude goes from -90 to 90 and longitude from -180 to 180.")
    return [round(lat, 2), round(lon, 2)]  # about 1 km: plenty for sunset, no need to keep more


def sunset(day, where=None):
    """Local sunset on a date (NOAA approximation, about a minute off). None until a location is set."""
    if not (where or location):
        return None
    lat, lon = where or location
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = 0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
    x = math.cos(math.radians(90.833)) / (math.cos(math.radians(lat)) * math.cos(dec)) - math.tan(math.radians(lat)) * math.tan(dec)
    ha = math.degrees(math.acos(max(-1.0, min(1.0, x))))  # clamped: near the poles the sun may not set at all
    utc_min = 720 - 4 * (lon - ha) - eq
    base = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=utc_min)
    return base.astimezone().replace(tzinfo=None)


def when(spec, day):
    """'sunset', 'sunset+30', 'sunset-15' or 'HH:MM' -> local datetime on that day (None if unset)."""
    if not spec:
        return None
    if spec.startswith("sunset"):
        s = sunset(day)
        return s and s + dt.timedelta(minutes=int(spec[6:] or 0))
    h, m = map(int, spec.split(":"))
    return dt.datetime(day.year, day.month, day.day, h, m)


def clean_time(spec, location_set=None):
    """'HH:MM', 'sunset', 'sunset+30' or 'sunset-15' (up to 120 min either way) -> normalized spec."""
    spec = str(spec).strip().lower().replace(" ", "")
    try:
        if spec.startswith("sunset"):
            m = int(spec[6:] or 0)
        else:
            h, m = map(int, spec.split(":"))
    except ValueError:
        raise ValueError('time must be "HH:MM" or "sunset", "sunset+30", "sunset-15"') from None
    if spec.startswith("sunset"):
        if not (location is not None if location_set is None else location_set):
            raise ValueError("Add your location first, so the app knows when sunset is.")
        if not -120 <= m <= 120:
            raise ValueError("Sunset can move up to 120 minutes either way.")
        return f"sunset{m:+d}" if m else "sunset"
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("time must be HH:MM")
    return f"{h:02d}:{m:02d}"


def clean_timer(t, old=None, strict=True, saved=None, location_set=None):
    """A timer from the page or Claude, patched onto old (keeps old's id). strict: a newly picked theme must exist now."""
    if not isinstance(t, dict) or set(t) - {"id", "time", "action", "days", "enabled", "theme", "fade", "once"}:
        raise ValueError("Send a timer as {time, action, days, enabled, theme, fade, once}.")
    t = dict(old or {}, **t)
    if t.get("action") not in ("on", "off"):
        raise ValueError('A timer\'s action is "on" or "off".')
    if not t.get("time"):
        raise ValueError("Pick a time.")
    if type(t.get("enabled", True)) is not bool:
        raise ValueError("enabled must be true or false.")
    if type(t.get("fade", False)) is not bool or type(t.get("once", False)) is not bool:
        raise ValueError("fade and once must be true or false.")
    theme = t.get("theme") if t["action"] == "on" else None  # an off timer has no look
    if theme is not None and (not isinstance(theme, str) or strict and theme != (old or {}).get("theme") and theme not in (themes if saved is None else saved) and theme not in BUILTIN):
        raise ValueError("Pick one of your themes or presets, or keep the last look.")
    out = {"id": str((old or {}).get("id") or os.urandom(4).hex()), "time": clean_time(t["time"], location_set), "action": t["action"],
           "days": clean_days(t.get("days")), "enabled": t.get("enabled", True)}
    return out | ({"theme": theme} if theme else {}) | ({"fade": True} if t.get("fade") else {}) | ({"once": True} if t.get("once") else {})


def change_timers(scheds, keys, add=(), edit=(), delete=(), saved=None, location_set=None):
    """Add timers, patch them by id and delete them by id on these lights, in scheds only. Raises before a bad change."""
    if not all(isinstance(x, (list, tuple)) for x in (add, edit, delete)):
        raise ValueError("add, edit and delete must be lists.")
    hit = set()
    for k in keys:
        before = scheds[k]["timers"]
        ts = scheds[k]["timers"] = [t for t in before if t["id"] not in delete]
        hit |= {t["id"] for t in before} & set(delete)
        for patch in edit:
            for j, t in enumerate(ts):
                if isinstance(patch, dict) and t["id"] == patch.get("id"):
                    ts[j] = clean_timer(patch, t, saved=saved, location_set=location_set)
                    hit.add(t["id"])
        ts += [clean_timer(t, saved=saved, location_set=location_set) for t in add]
        if len(ts) > MAX_TIMERS:
            raise ValueError(f"{lights[k]['name']} can have up to {MAX_TIMERS} timers. Delete one first.")
    if ({p.get("id") if isinstance(p, dict) else p for p in edit} | set(delete)) - hit:
        raise ValueError("That timer is gone. Reload the page.")


def migrate(v):
    """A saved schedule -> {"use", "timers"}. Old saves had one on and one off time sharing days (none = every day)."""
    timers = v.get("timers")
    if timers is None:
        try:
            days = clean_days(v.get("days"))
        except (ValueError, TypeError):
            days = None
        timers = [{"id": a, "time": v[a], "action": a, "days": days} for a in ("on", "off") if v.get(a)]
    out = []
    for t in timers[:MAX_TIMERS]:
        try:
            out.append(clean_timer(t, t, strict=False, location_set=True))  # a theme deleted since then just means the last look
        except (ValueError, TypeError):
            pass  # skip a broken timer, keep the rest
    return {"use": v.get("use") is not False, "timers": out}  # saved before the switch: on


def clean_days(days):
    """None -> every day; else a list of weekday numbers, 0 = Monday .. 6 = Sunday (Python's weekday())."""
    if days is None:
        return list(range(7))
    if not isinstance(days, list) or not all(isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6 for d in days):
        raise ValueError("days must be weekday numbers from 0 (Monday) to 6 (Sunday)")
    if not days:
        raise ValueError("Pick at least one day.")
    return sorted(set(days))


def due(timers, t, at):
    """Does timer t count on at's day? An off before every on timer that day ends the evening that began the day before."""
    day = at.date()
    ons = [o for o in (when(x["time"], day) for x in timers if x["action"] == "on") if o]
    if t["action"] == "off" and ons and at < min(ons):
        day -= dt.timedelta(days=1)
    return day.weekday() in t["days"]


def next_run(timers, now):
    """(when, timer) for the next enabled timer within a week, or None."""
    runs = [(at, t) for t in timers if t["enabled"] for d in range(8)
            if (at := when(t["time"], now.date() + dt.timedelta(days=d))) and at > now and due(timers, t, at)]
    return min(runs, key=lambda r: r[0], default=None)


fired = set()  # (light, timer id, local date), including the repeated DST hour
FADE = 15 * 60  # seconds a fading timer takes, from its time
fades = {}  # light -> {"t0", "a", "b", "last", "off", "keep"}; shortcut: lost on restart, fine for a 15 min fade


def fade_tick(now):
    """Step each fading light's brightness. Anyone else changing its brightness or power stops the fade."""
    with command_batch():
        for k, f in list(fades.items()):
            s = st.get(k)
            if not s or s["brightness"] != f["last"] or not s["on"]:
                fades.pop(k, None)
                continue
            x = min(1, (now - f["t0"]) / FADE)
            try:
                push(k, {"brightness": round(f["a"] + (f["b"] - f["a"]) * x)}, remember=False, persist=False)
                f["last"] = s["brightness"]
                if x >= 1:
                    fades.pop(k)
                    if f["off"]:
                        push(k, {"on": False}, remember=False, persist=False)
                        s["brightness"] = f["keep"]  # the next on comes back at the old brightness
                    save()
            except (OSError, ValueError) as e:
                fades.pop(k, None)
                s["error"] = f"fade: {e}"


def schedule_tick(last, now):
    with command_batch():
        fired.intersection_update({x for x in fired if x[2] >= now.date() - dt.timedelta(days=1)})
        runs = []
        day = last.date() - dt.timedelta(days=1)  # sunset offsets can spill into a neighboring date
        while day <= now.date() + dt.timedelta(days=1):
            for k, sc in schedule.items():
                if not sc["use"]:
                    continue
                for t in sc["timers"]:
                    at = t["enabled"] and when(t["time"], day)
                    occurrence = (k, t["id"], day)
                    if at and last < at <= now and due(sc["timers"], t, at) and occurrence not in fired:
                        runs.append((at, k, t, occurrence))
            day += dt.timedelta(days=1)
        for at, k, t, occurrence in sorted(runs, key=lambda r: r[0]):
            fired.add(occurrence)
            if t.get("once"):  # a one-time timer deletes itself when it runs
                schedule[k]["timers"] = [x for x in schedule[k]["timers"] if x["id"] != t["id"]]
                save()
            fades.pop(k, None)
            undecided.pop(k, None)  # a timer's look stays wanted, even if the light is away
            p = {"on": t["action"] == "on"}
            name = t.get("theme")
            tile = None
            if name and (settings := themes.get(name) or BUILTIN.get(name)):
                p = dict(settings, **p)
                tile = ("saved:" if name in themes else "preset:") + name
            goal = p.get("brightness", st[k]["brightness"])
            if t.get("fade") and p["on"] and not st[k]["on"] and goal > 1:  # wake: start at 1%, rise to the look's brightness
                p["brightness"] = 1
                fades[k] = {"t0": time.time(), "a": 1, "b": goal, "last": 1, "off": False}
            elif t.get("fade") and not p["on"] and st[k]["on"] and st[k]["brightness"] > 1:  # sleep: dim to 1%, then off
                fades[k] = {"t0": time.time(), "a": st[k]["brightness"], "b": 1, "last": st[k]["brightness"], "off": True, "keep": st[k]["brightness"]}
                continue
            try:
                if tile:
                    push(k, p, tile=tile)
                else:
                    push(k, p)
                if k in fades:
                    fades[k]["last"] = st[k]["brightness"]
            except (OSError, ValueError) as e:
                st[k]["error"] = f"schedule: {e}"


def schedule_loop():
    last = dt.datetime.now()
    while True:
        time.sleep(20)
        now = dt.datetime.now()
        schedule_tick(last, now)
        last = now


def launcher_config():
    try:
        return json.loads((update.HERE / ".launcher.json").read_text())
    except (OSError, ValueError):
        return {}  # Docker or a plain checkout: GitHub's own release URLs


PING = "https://us.i.posthog.com/i/v0/e/"
COUNTED = __name__ == "__main__"  # only the real app counts: tests import this file and would add a new fake user every run
PING_KEY = "phc_uUqzxV3xpsTFSgt3J8BQzSNw873NjX5kEWQKScPCj9qH"  # a write-only project key: it can send events, never read them


def send_event(event):
    if not COUNTED:
        return False
    body = json.dumps({"api_key": PING_KEY, "event": event, "distinct_id": install_id,
                       "properties": {"$process_person_profile": False, "$geoip_disable": True, "version": APP_VERSION}}).encode()
    try:
        request.urlopen(request.Request(PING, body, {"Content-Type": "application/json"}), timeout=10).close()
        return True
    except OSError:
        return False


def ping_tick(today):
    """Once a day per install, one anonymous event: a random id made once for this install (not tied to you or your lights), the app version, nothing else. Settings can turn it off."""
    global pinged
    if not ping_on or pinged == today or DRY:
        return
    if not send_event("govee lights daily"):
        return  # offline: try again next hour
    with lock:
        pinged = today
        save()


def use_tick(today):
    """The same anonymous event, sent the first time each day someone changes a light, so daily users are not just Macs left on."""
    global used
    if not ping_on or used == today or DRY:
        return
    used = today  # shortcut: offline means that day is not counted, and a restart can send twice (same id, counted once)
    threading.Thread(target=send_event, args=("govee lights used",), daemon=True).start()


def ping_loop():
    while True:
        ping_tick(dt.date.today().isoformat())
        time.sleep(3600)


def set_ping(enabled):
    global ping_on
    if type(enabled) is not bool:
        raise ValueError("Usage count must be on or off.")
    with lock:
        ping_on = enabled
        save()


def update_loop():
    """Finds a new release once a day, and right away when the app is opened; installing waits for the Update button."""
    while True:
        opened = update.HERE / ".check-update"
        force = opened.exists()
        opened.unlink(missing_ok=True)
        try:
            update.find(launcher_config(), force)
        except Exception:
            pass  # logged; tries again in an hour
        time.sleep(60)


def reconnect(key):
    """Re-send power, brightness and per-bulb mode (after a power cut or a router change). Run discover() first."""
    with command_batch():
        s = st[key]
        if s["effect"] == "scene" and not s["on"]:
            # Off must work even without a catalog. Scene packets can wake a light.
            s["error"] = None if reachable(key) else NO_ANSWER
            power(key, {"on": False})
        else:
            push(key, look(s), remember=False, tile=s.get("tile"))
    if st[key]["error"]:
        raise OSError(st[key]["error"])


resting = False
wire = threading.Condition()
sending = 0
sleep_id = 0
restorer = None
wake_edits = set()  # commands blocked after discovery need the latest saved look at release


def power_log(event, results):
    detail = " | ".join(results.values())
    print(dt.datetime.now().isoformat(timespec="seconds"), event, detail, flush=True)


def rest_command(k, s):
    if k in paused or s["effect"] in ("scene", "white"):
        return None
    if s["on"]:
        cap = capability(k)
        if not cap["razer"]:
            if not cap.get("drawing") or s["effect"] in ("solid", "pattern", "paint"):
                return None
        # One sample of a moving effect can happen to be uniform. Check the actual palette.
        colors = (s.get("bulbs") if s["effect"] == "paint" else None) or s["colors"]
        if s["effect"] == "solid":
            colors = colors[:1]
        if s["effect"] not in ("custom", "rainbow", "shimmer", "comet") and colors and all(c == colors[0] for c in colors):
            rgb = dim(colors[:1], s["brightness"])[0]
            return "colorwc", {"color": dict(zip("rgb", rgb)), "colorTemInKelvin": 0}
    return "turn", {"value": 0}


def rest():
    """Stop all producers before the first off. Send the whole group twice before waiting for replies."""
    global resting, sleep_id, restorer
    with wire:
        resting = True
        sleep_id += 1
        restorer = None
        cycle = sleep_id
        alive.clear()  # the Mac may wake up on another network
        wire.wait_for(lambda: sending == 0)
    pending = {}
    results = {}
    for k, s in list(st.items()):
        try:
            cmd = rest_command(k, s)
        except (KeyError, TypeError, ValueError, IndexError):
            cmd = "turn", {"value": 0}  # a broken look must not strand the other lights
        if cmd:
            pending[k] = cmd
        else:
            results[k] = "unchanged"
    for attempt in range(1, 5):
        if not pending:
            break
        targets = {}
        for k, (cmd, data) in pending.items():
            label = "off" if cmd == "turn" else f"hold {tuple(data['color'].values())}"
            try:
                with wire:
                    if cycle != sleep_id or not resting:
                        return
                transmit(k, cmd, data)
                results[k] = f"{label} attempt {attempt} unconfirmed" if not DRY else f"dry {label}"
                targets[lights[k]["ip"]] = k
            except (OSError, KeyError) as e:
                results[k] = f"{label} attempt {attempt} failed {type(e).__name__}"
        if DRY:
            break
        time.sleep(GAP)
        if attempt == 1 or not targets:
            continue
        try:
            colors = {}
            for addr, on in statuses(targets, timeout=0.5, colors=colors):
                k = targets[addr]
                cmd, data = pending[k]
                matched = not on if cmd == "turn" else on and colors.get(addr) == data["color"]
                if matched:
                    results[k] = results[k].replace("unconfirmed", "confirmed")
                    del pending[k]
        except OSError:
            pass  # no reply port or Wi-Fi: keep sending the remaining commands
    power_log("rest", results)


def resume(wait=20, cycle=None):
    """Wait for Wi-Fi, restore power/brightness, then arm all streams together."""
    global resting, restorer
    if cycle is None:
        cycle = sleep_id
    left = {d["ip"]: k for k, d in list(lights.items()) if k in st}
    answered = []
    end = time.monotonic() + wait
    while left and cycle == sleep_id and time.monotonic() < end:
        asked = time.monotonic()
        try:
            for addr, _ in statuses(list(left)):
                answered.append(left.pop(addr))
                light_answered(answered[-1], asked)
        except OSError:
            pass
        if left:
            time.sleep(0.5)
    results = {}
    with wire:
        if cycle != sleep_id:
            return
        wake_edits.clear()
        restorer = threading.current_thread()
    streams = []
    expected = {}
    try:
        for k in left.values():
            if k in st:
                if k in alive:
                    st[k]["error"] = NO_ANSWER  # a scan found it meanwhile: reconnect_tick re-sends its look
                else:
                    lose(k)
                results[k] = "no answer, retry pending"
        for k in answered:
            if cycle != sleep_id or k not in st:
                continue
            s = st[k]
            if k in paused and s["effect"] not in ("scene", "white"):
                results[k] = "paused"
                continue
            try:
                wake_edits.discard(k)
                restore(k)
                cap = capability(k)
                if s["on"] and k not in paused and (per_bulb(cap) or cap.get("cone")) and not s["error"]:
                    streams.append(k)
                results[k] = s["effect"] if s["on"] else "off"
                expected[lights[k]["ip"]] = (k, s["on"])
            except (OSError, ValueError, KeyError) as e:
                s["error"] = f"restore: {e}"
                results[k] = "failed"
        if streams and not DRY:
            time.sleep(ARM_WAIT)
    finally:
        with command_batch():
            with wire:
                if cycle == sleep_id:
                    resting = False
                    restorer = None
            if cycle == sleep_id:
                for k in streams:
                    if k not in wake_edits:
                        arm(k)
                for k in wake_edits.intersection(st):
                    try:
                        reconnect(k)
                        expected[lights[k]["ip"]] = (k, st[k]["on"])
                        results[k] = st[k]["effect"] if st[k]["on"] else "off"
                    except (OSError, ValueError, KeyError) as e:
                        st[k]["error"] = f"restore: {e}"
        confirmed = set()
        if expected and not DRY and cycle == sleep_id:
            try:
                for addr, on in statuses(expected, timeout=0.5):
                    k, wanted = expected[addr]
                    if on == wanted:
                        confirmed.add(k)
            except OSError:
                pass
        for k in answered:
            if k in results and results[k] != "paused":
                status = "power confirmed" if k in confirmed else "unconfirmed"
                results[k] += " " + ("failed" if st.get(k, {}).get("error") else status)
        power_log("resume" if cycle == sleep_id else "resume cancelled", results)


def watch_sleep():
    """macOS only: rest() when the Mac is about to sleep, resume() after it wakes. IOKit power notifications via ctypes."""
    import ctypes, ctypes.util
    iokit, cf = (ctypes.CDLL(ctypes.util.find_library(n)) for n in ("IOKit", "CoreFoundation"))
    CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint32, ctypes.c_void_p)
    iokit.IORegisterForSystemPower.restype = ctypes.c_uint
    iokit.IORegisterForSystemPower.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), CB, ctypes.POINTER(ctypes.c_uint)]
    iokit.IONotificationPortGetRunLoopSource.restype = ctypes.c_void_p
    iokit.IONotificationPortGetRunLoopSource.argtypes = [ctypes.c_void_p]
    iokit.IOAllowPowerChange.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p] * 3
    root = []

    def on_power(_ref, _service, msg, arg):
        if msg == 0xE0000280:  # kIOMessageSystemWillSleep: about 30 s to finish before the Mac sleeps
            try:
                rest()
            finally:
                iokit.IOAllowPowerChange(root[0], arg)
        elif msg == 0xE0000270:  # kIOMessageCanSystemSleep
            iokit.IOAllowPowerChange(root[0], arg)
        elif msg == 0xE0000300:  # kIOMessageSystemHasPoweredOn
            threading.Thread(target=resume, kwargs={"cycle": sleep_id}, daemon=True).start()

    callback, port, notifier = CB(on_power), ctypes.c_void_p(), ctypes.c_uint()
    root.append(iokit.IORegisterForSystemPower(None, ctypes.byref(port), callback, ctypes.byref(notifier)))
    if not root[0]:
        print("sleep watch: could not register", flush=True)
        return
    cf.CFRunLoopAddSource(cf.CFRunLoopGetCurrent(), iokit.IONotificationPortGetRunLoopSource(port), ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode"))
    cf.CFRunLoopRun()


def parse_scan(raw, sender=None):
    """One LAN scan reply -> (device id, ip, model), or None if it is not a usable Govee reply."""
    try:
        d = json.loads(raw)["msg"]["data"]
        # Some firmware leaves "ip" out of the reply (H6056, Wi-Fi 1.00.16); the packet's sender is the light.
        dev, addr, sku = str(d["device"]), str(d.get("ip") or sender or ""), str(d.get("sku") or "Govee")[:20]
        if not 0 < len(dev) <= 64 or not ipaddress.ip_address(addr).is_private:  # never stream to the internet
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return dev, addr, sku


@contextmanager
def reply_socket(timeout=None):
    """Only one listener can consume replies on UDP 4002. Release the mutex before socket I/O."""
    global receiving
    with scan_lock:
        ready = scan_lock.wait_for(lambda: not receiving, timeout)
        if ready:
            receiving = True
    if not ready:
        yield None
        return
    try:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as r:
            r.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if timeout is None and hasattr(socket, "SO_REUSEPORT"):
                r.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            r.bind(("", 4002))
            r.settimeout(0.5)
            yield r
    finally:
        with scan_lock:
            receiving = False
            scan_lock.notify_all()


def discover():
    """Ask every Govee light with LAN Control on to answer; keep saved lights' IPs current (DHCP can change them)."""
    global found
    asked = time.monotonic()
    if DRY:
        replies = [(json.dumps({"msg": {"cmd": "scan", "data": {"device": f"AA:BB:CC:DD:EE:FF:{0x1A + i:02X}:{0x2B + i:02X}",
                                                                "ip": f"192.168.0.{20 + i}", "sku": FAKE_SKUS[i % len(FAKE_SKUS)]}}}), None) for i in range(FAKE)]
    else:
        lan_gate()
        replies = []
        with reply_socket() as r, closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as m:
            msg = json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode()
            end = time.time() + 3
            failed = None
            while time.time() < end:
                try:
                    m.sendto(msg, ("239.255.255.250", 4001))
                    replies.append(r.recvfrom(4096))
                except socket.timeout:
                    pass
                except OSError as e:
                    failed = e
            if not replies and getattr(failed, "errno", None) == errno.EHOSTUNREACH:
                raise failed  # blocked, not empty: say so instead of "no lights found"
    seen = {}
    for raw, sender in replies:
        got = parse_scan(raw, sender and sender[0])
        if got:
            seen[got[0]] = {"ip": got[1], "sku": got[2]}
    found = seen
    for k in seen:
        light_answered(k, asked)
    with lock:
        moved = [k for k in lights if k in seen and lights[k]["ip"] != seen[k]["ip"]]
        for k in moved:
            lights[k]["ip"] = seen[k]["ip"]
        if moved:
            save()
    return seen


def ok_bulbs(n):
    return n is None or type(n) is int and 1 <= n <= N


def save_lights(items):
    """Setup and rename: [{"id", "name", "bulbs"?}, ...]. New ids must come from the last scan."""
    if not isinstance(items, list) or not 0 < len(items) <= 50:
        raise ValueError("Pick at least one light.")
    named = []
    for it in items:
        if not isinstance(it, dict) or not all(isinstance(it.get(k), str) for k in ("id", "name")):
            raise ValueError("send each light as {id, name}")
        dev, name = str(it.get("id", "")), " ".join(str(it.get("name", "")).split())[:MAX_NAME]
        if dev not in lights and dev not in found:
            raise ValueError("That light is no longer on the network. Tap Scan again.")
        if not name:
            raise ValueError("Give each light a name.")
        if not ok_bulbs(it.get("bulbs")):
            raise ValueError(f"Bulbs must be a whole number from 1 to {N}.")
        named.append((dev, name, it.get("bulbs")))
    new, resized = [], []
    with lock:
        for dev, name, bulbs in named:
            if dev in lights:
                lights[dev]["name"] = name
                bulbs = bulbs and min(bulbs, capability(dev).get("max", N))
                if bulbs and bulbs != capability(dev)["bulbs"] and per_bulb(capability(dev)):
                    lights[dev]["bulbs"] = bulbs
                    try:
                        st[dev].update(light_settings(dev, look(st[dev])))
                    except ValueError:  # an animation block longer than the new strip
                        st[dev].update(light_settings(dev, dict(look(st[dev]), effect="solid", animation=None)))
                    st[dev]["frame"] = [[0, 0, 0]] * bulbs
                    if capability(dev).get("drawing"):
                        resized.append(dev)
            else:
                add_light(dev, name, found[dev]["sku"], found[dev]["ip"], bulbs)
                new.append(dev)
        save()
    for dev in new:  # turn it on in per-bulb mode, so the strip shows the stream right away
        push(dev, {"on": True, "brightness": st[dev]["brightness"]})
    for dev in resized:
        push(dev, {}, remember=False)


def set_fav_scene(scene, on):
    """Star or unstar a Govee scene by name; newest favorite first."""
    if not isinstance(scene, str) or not 0 < len(scene) <= 80 or type(on) is not bool:
        raise ValueError("Pick a scene to favorite.")
    with lock:
        if scene in fav_scenes:
            fav_scenes.remove(scene)
        if on:
            fav_scenes.insert(0, scene)
            del fav_scenes[200:]
        save()


def set_model_ask(sku, action):
    """New-model popup: 'shown' counts an ask and restarts the use count; 'told' = they opened the report, never ask again."""
    if not isinstance(sku, str) or not 0 < len(sku) <= 32 or action not in ("shown", "told"):
        raise ValueError("Unknown model ask.")
    with lock:
        m = model_ask.setdefault(sku, {})
        if action == "told":
            m["done"] = True
        else:
            m["asks"], m["uses"] = m.get("asks", 0) + 1, 0
        save()


def set_extra_dim(enabled):
    """Settings switch: let brightness go under 1%. Turning it off puts lights under 1% back at 1%."""
    global extra_dim
    if type(enabled) is not bool:
        raise ValueError("Extra dim must be on or off.")
    with lock:
        extra_dim = enabled
        low = [k for k, s in st.items() if s["brightness"] < 1]
        save()
    for k in [] if enabled else low:
        push(k, {"brightness": 1}, remember=False)


def set_try_untested(enabled):
    """Settings switch: per-bulb streaming for saved lights whose model is only in the untested list."""
    global try_untested
    if type(enabled) is not bool:
        raise ValueError("Try untested models must be on or off.")
    with lock:
        if enabled == try_untested:
            return
        try_untested = enabled
        changed = [k for k, d in lights.items() if d.get("sku") in UNTESTED]
        for k in changed:  # the light gains or loses its bulbs, like a new bulb count in setup
            try:
                st[k].update(light_settings(k, look(st[k])))
            except ValueError:  # an animation block longer than the new strip
                st[k].update(light_settings(k, dict(look(st[k]), effect="solid", animation=None)))
            st[k]["frame"] = [[0, 0, 0]] * capability(k)["bulbs"]
        save()
    for k in changed:  # per-bulb mode on, or back to one solid color (a color command takes a light out of per-bulb mode)
        if st[k]["on"] and k not in paused:
            try:
                reconnect(k)
            except OSError as e:
                st[k]["error"] = f"reconnect: {e}"


def forget_light(dev):
    with lock:
        if dev not in lights:
            raise ValueError("That light was removed. Reload the page.")
        for d in (lights, st, schedule, outside, observed, command_at, sent_at, heard, unheard, retry, undecided):
            d.pop(dev, None)
        paused.discard(dev)
        save()


def govee_result(raw):
    if not isinstance(raw, dict):
        raise ValueError("Govee sent an unreadable response. Try refreshing again.")
    code = raw.get("code")
    if code in (401, 403):
        raise ValueError("Govee rejected the API key. Check it in the Govee Home app and try again.")
    if code == 429:
        raise ValueError("Govee's request limit was reached. Wait a minute, then refresh.")
    if code != 200:
        raise ValueError("Govee could not read this device. Try refreshing again later.")
    return raw


def govee_read(key, endpoint, device=None):
    # An explicit allowlist keeps this client read-only, including its POST queries.
    if endpoint not in ("user/devices", "device/scenes", "device/diy-scenes"):
        raise ValueError("Only Govee read queries are allowed.")
    if DRY:
        if not SAMPLE:
            raise ValueError("Dry mode does not contact Govee. Use saved samples to test imports.")
        raw = json.loads((HERE / "samples/govee.json").read_text())
        return govee_result(raw[endpoint.split("/")[-1]])
    body = None if device is None else json.dumps({"requestId": str(time.time_ns()),
             "payload": {"sku": device["sku"], "device": device["device"]}}).encode()
    req = request.Request("https://openapi.api.govee.com/router/api/v1/" + endpoint, data=body,
                          headers={"Govee-API-Key": key, "Content-Type": "application/json"})
    # Do not forward the secret to redirect destinations, even if Govee redirects.
    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    try:
        with request.build_opener(NoRedirect).open(req, timeout=8) as response:
            return govee_result(json.loads(response.read(2_000_001)))
    except error.HTTPError as e:
        govee_result({"code": e.code})
    except (OSError, ValueError) as e:
        if isinstance(e, ValueError) and str(e).startswith("Govee"):
            raise
        raise ValueError("Cannot reach Govee. Check this computer's internet connection and refresh again.") from None


def parse_devices(raw):
    data = govee_result(raw).get("data")
    if not isinstance(data, list) or any(not isinstance(d, dict) or not isinstance(d.get("device"), str)
          or not isinstance(d.get("sku"), str) or not isinstance(d.get("capabilities", []), list) for d in data):
        raise ValueError("Govee sent an unreadable device list. Try refreshing again.")
    return [d for d in data if d.get("type", "devices.types.light") == "devices.types.light"]


def parse_scenes(capabilities):
    scenes = []
    if not isinstance(capabilities, list):
        raise ValueError("Govee sent an unreadable scene list. Try refreshing again.")
    for cap in capabilities:
        if not isinstance(cap, dict) or cap.get("instance") not in ("lightScene", "diyScene", "snapshot"):
            continue
        params = cap.get("parameters") or {}
        options = params.get("options") if isinstance(params, dict) else None
        if options is None:
            continue
        if not isinstance(options, list):
            raise ValueError("Govee sent an unreadable scene list. Try refreshing again.")
        for option in options:
            if isinstance(option, dict) and isinstance(option.get("name"), str) and "value" in option:
                row = {"name": option["name"][:120], "instance": cap["instance"], "value": option["value"]}
                if row not in scenes:
                    scenes.append(row)
    return scenes


def import_devices(key):
    global govee_key, govee_devices, govee_read_at
    if not isinstance(key, str) or not key.strip() or len(key) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in key.strip()):
        raise ValueError("Paste the API key from Govee Home → Profile → Settings → Apply for API key.")
    with govee_lock:
        if time.monotonic() - govee_read_at < 60:
            raise ValueError("Wait a minute before refreshing Govee again.")
        govee_read_at = time.monotonic()
        devices_before = govee_devices
    devices = parse_devices(govee_read(key.strip(), "user/devices"))
    with govee_lock:
        if govee_devices is not devices_before:
            raise ValueError("Govee account changed. Refresh again.")
        with lock:
            previous = govee_key
            govee_key = key.strip()
            if not save():
                govee_key = previous
                raise ValueError("Cannot save the API key. Check that state.json is writable and try again.")
        govee_devices = devices
        govee_cache.clear()
    return {"ok": True, "count": len(devices)}


def imported_scenes(dev):
    with govee_lock:
        if not govee_key:
            return {"scenes": [], "note": "Connect your Govee account to read scene names."}
        if dev not in lights:
            raise ValueError("Pick one saved light to read its Govee scenes.")
        cached = govee_cache.get(dev)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        device = next((d for d in govee_devices if d["device"].upper() == dev.upper()), None)
        if device is None:
            return {"scenes": [], "note": "Open Settings and tap Refresh Govee to load this light's scenes."}
        key, devices = govee_key, govee_devices
    scenes, notes = parse_scenes(device.get("capabilities", [])), []
    for endpoint in ("device/scenes", "device/diy-scenes"):
        if govee_devices is not devices:
            break
        try:
            raw = govee_read(key, endpoint, device)
            payload = raw.get("payload")
            more = parse_scenes(payload.get("capabilities") if isinstance(payload, dict) else None)
            scenes.extend(row for row in more if row not in scenes)
        except ValueError as e:
            notes.append(str(e))
    result = {"scenes": scenes, "note": " ".join(dict.fromkeys(notes))}
    with govee_lock:
        if govee_devices is not devices:
            raise ValueError("Govee account changed. Refresh again.")
        govee_cache[dev] = (time.monotonic(), result)
        return result


def parse_status(raw):
    try:
        msg = json.loads(raw)["msg"]
        value = msg["data"]["onOff"]
        return bool(value) if msg["cmd"] == "devStatus" and type(value) is int and value in (0, 1) else None
    except (ValueError, KeyError, TypeError):
        return None


def repeated_changes(events):
    """One warning per power/time cluster, across distinct local dates (within three minutes)."""
    warnings = []
    samples = [(dt.datetime.fromisoformat(e["at"]), e["on"]) for e in events]
    samples = [(at.date(), at.hour * 60 + at.minute, power) for at, power in samples]
    buckets = {}
    for day, minute, power in samples:
        buckets.setdefault((power, minute), set()).add(day)
    counts = {(power, minute): len(set().union(*(buckets.get((power, (minute + offset) % 1440), set())
                                               for offset in range(-3, 4)))) for power, minute in buckets}
    covered = set()
    for day, minute, power in samples:
        if counts[power, minute] >= 2 and (power, minute) not in covered:
            warnings.append({"on": power, "minute": minute, "days": counts[power, minute]})
            covered.update((power, (minute + offset) % 1440) for offset in range(-6, 7))
    return warnings


def observe_power(dev, power, now, stamp):
    with lock:
        if resting or dev not in st:
            return
        previous = observed.get(dev)
        observed[dev] = (power, stamp)
        sent = command_at.get(dev, -1000)
        if st[dev]["on"] == power:
            heard[dev] = stamp
            unheard.pop(dev, None)
        elif sent > heard.get(dev, -1000):  # our last power command was never seen on the light: it was lost, not overruled
            if stamp - sent < 20:
                return
            last, n = unheard.get(dev, (None, 0))
            if last != sent:
                unheard[dev] = (sent, n := n + 1)
            if n <= LOST_TRIES:
                st[dev]["error"] = "missed a command"  # reconnect_tick re-sends the look
                return
            unheard.pop(dev)  # it keeps refusing: believe the light
            st[dev]["error"] = None
            retry.pop(dev, None)
            paused.add(dev)
            st[dev]["on"] = power
            save()
            return
        if previous is None or stamp - previous[1] > 30:
            if st[dev]["on"] != power:
                paused.add(dev)
                st[dev]["on"] = power
                save()
            return  # first reading or a long gap gives no reliable change time
        if stamp - command_at.get(dev, -1000) < 20:
            return
        if power == previous[0]:
            if st[dev]["on"] != power:
                paused.add(dev)
                st[dev]["on"] = power
                save()
            return
        if previous[1] <= command_at.get(dev, -1000):
            return
        events = outside.setdefault(dev, [])
        cutoff = (now - dt.timedelta(days=35)).isoformat()
        events[:] = [e for e in events if e["at"] >= cutoff][-499:]
        events.append({"at": now.isoformat(timespec="seconds"), "on": power})
        paused.add(dev)
        st[dev]["on"] = power
        st[dev]["frame"] = [[0, 0, 0]] * capability(dev)["bulbs"]
        save()


def statuses(addrs, timeout=2, colors=None):
    """Ask each address for devStatus; yield (ip, on) as replies come in, for up to 2 seconds."""
    if DRY:
        return
    lan_gate()
    left = set(addrs)
    with reply_socket(timeout) as r:
        if r is None:
            raise TimeoutError("port 4002 busy")  # nothing was asked, so silence means nothing
        for addr in left:
            try:
                r.sendto(b'{"msg":{"cmd":"devStatus","data":{}}}', (addr, 4003))
            except OSError:
                pass  # one dead address must not hide the other lights' answers
        end = time.monotonic() + timeout
        while left and time.monotonic() < end:
            try:
                raw, addr = r.recvfrom(4096)
                power = parse_status(raw)
                if addr[0] in left and power is not None:
                    left.discard(addr[0])
                    if colors is not None:
                        colors[addr[0]] = json.loads(raw)["msg"]["data"].get("color")
                    yield addr[0], power
            except socket.timeout:
                pass


def ask_lights(keys, tries=1):
    """Ask lights for their status, `tries` times, until each has answered with the power we expect."""
    left = set(keys)
    for attempt in range(tries):
        if attempt:
            time.sleep(2 * GAP)
        asked = time.monotonic()
        targets = {lights[k]["ip"]: k for k in left if k in lights}
        for addr, on in statuses(targets, 2 if tries == 1 else 1):
            k = targets[addr]
            light_answered(k, asked, on)
            observe_power(k, on, dt.datetime.now(), time.monotonic())
            if k not in undecided:
                left.discard(k)
        if not left:
            break


def status_tick(quick=False):
    """One round: all lights, or (quick) those with a change to confirm. Silence, then no reply to a scan either, means lost."""
    began = time.monotonic()
    keys = [k for k in list(undecided if quick else lights) if k in st]
    if not keys:
        return
    try:
        ask_lights(keys, 3 if quick else 1)
        asked = True
    except OSError:
        asked = False  # missing samples cannot establish a timed power change

    def silent(k):
        at = alive.get(k)
        return at is not None and at < began and (time.monotonic() - at > 30 or asked and bool(k in undecided or st[k]["error"]))

    if any(silent(k) for k in keys if k in st):
        try:
            discover()  # some lights answer scans only, and a router can move one
        except OSError:
            pass
    for k in keys:
        if k in st and not resting and (silent(k) or k not in alive and not st[k]["error"]):
            lose(k)


def status_loop():
    quick = False
    while True:
        if not DRY and not resting:  # rest() changed the lights on purpose; reading them now would undo it
            status_tick(quick)
        quick = check.wait(5)
        check.clear()
        if quick:
            time.sleep(2 * GAP)


def reconnect_tick(now):
    """Find lights with an error again and re-send their look: at 5, 15 and 30 s, then every minute."""
    if resting:
        return
    outside_change = {k for k, s in list(st.items()) if k in paused and s["effect"] not in ("scene", "white")}
    for k, s in list(st.items()):
        if k in outside_change and k in alive and s["error"]:
            s["error"] = None  # it answered; the user resumes an outside change by hand
        if not s["error"] or k in outside_change and s["error"] != NO_ANSWER:
            retry.pop(k, None)
        elif k not in retry:
            retry[k] = (0, now + BACKOFF[0])
    due = [k for k, (_, at) in list(retry.items()) if at <= now]
    if not due:
        return
    try:
        seen = {} if all(k in alive for k in due) else discover()
    except OSError:
        seen = {}
    for k in due:
        try:
            if k not in seen and k not in alive:
                raise OSError("not found")
            if k in outside_change:
                continue
            if st[k]["effect"] == "scene" and st[k]["on"]:
                scene_catalog(lights[k]["sku"])  # refresh outside the lock, never during startup
            reconnect(k)  # clears the error
            retry.pop(k, None)
        except (OSError, KeyError, ValueError):  # forgotten light or unavailable scene
            n = retry.get(k, (0,))[0] + 1
            retry[k] = (n, now + (BACKOFF[n] if n < len(BACKOFF) else 120))


def flash(dev, step=0.35):
    """Blink a found or saved light 3 times (about 2 s) so the user can see which one it is, then put it back."""
    if dev not in lights and dev not in found:
        raise ValueError("That light is no longer on the network. Tap Scan again.")
    if dev in lights and not reachable(dev):
        raise ValueError("That light didn't answer. Check it has power, then try again.")
    with lock:
        if dev in flashing:
            return False  # already blinking: a second tap does nothing
        flashing.add(dev)
    try:
        if dev in lights:
            was_on = st[dev]["on"]
        else:  # not saved yet, so only the light knows if it is on
            addr = found[dev]["ip"]
            was_on = True if DRY else dict(statuses([addr])).get(addr)
            if was_on is None:
                raise ValueError("That light didn't answer. Check it has power, then try again.")
        for i in range(6):  # off, on, off, on, off, on (or the reverse), ending as it started
            send(dev, "turn", {"value": int(was_on == (i % 2 == 1))})
            time.sleep(step)
        if was_on and dev in lights and dev not in paused:
            arm(dev)  # restore this model's per-bulb backend after power on
        return True
    finally:
        flashing.discard(dev)


def clip(p, most=240, n=72, fade=18, bulbs=24):
    """Small preview that loops with no jump, rendered by the same code that drives the lights (12 fps, 24 bulbs for tiles, the light's own count for the strip).
    A repeating effect gets exactly one repeat (up to 20 s); a random one (fire, twinkle) fades its last 1.5 s into its start."""
    p = dict(DEFAULT, **p)
    fr = [[[int(v) for v in c] for c in render(p, f / 12, bulbs)] for f in range(most + 12)]
    same = lambda a, b: all(abs(x - y) <= 2 for ca, cb in zip(a, b) for x, y in zip(ca, cb))
    for size in range(1, most + 1):
        if all(same(fr[size + k], fr[k]) for k in range(len(fr) - size)):  # the whole render repeats, not only its start
            return fr[:size]
    # o[i] runs from fr[n+i] into fr[i], so o[n-1] = fr[n-1] leads straight into o[0] ~ fr[n]
    return [[[round(x + (y - x) * min(i / fade, 1)) for x, y in zip(ca, cb)] for ca, cb in zip(fr[n + i], fr[i])] if i < fade else fr[i]
            for i in range(n)]


def previews():
    return {"groups": [["Presets", [[n, p, clip(p)] for n, p in PRESETS]]],
            "effects": {e: clip({"effect": e}) for e in EFFECTS if e not in ("paint", "custom")}}


def theme_list(*, cached=False):
    with lock:
        items = list(themes.items())
    return [[n, p, theme_clip(json.dumps(p)) if cached else clip(p)] for n, p in items]


@lru_cache(maxsize=MAX_THEMES)
def theme_clip(settings):
    return clip(json.loads(settings))


LOOK = ("effect", "colors", "speed", "amount", "bulbs", "animation", "scene", "kelvin")


def twin(name, p, pool):
    """Another saved theme with the same look (brightness aside): both tiles would light up as playing."""
    return next((n for n, t in pool.items() if n != name and all(t.get(k) == p.get(k) for k in LOOK)), None)


def save_theme(name, p, *, persist=True):
    name = " ".join(str(name).split())[:40]
    if not name:
        raise ValueError("Give the theme a name.")
    with lock:
        settings = clean(dict(p))
        settings.pop("on", None)
        if same := twin(name, settings, themes):
            raise ValueError(f"This look is already saved as “{same}”.")
        if name not in themes and len(themes) >= MAX_THEMES:
            raise ValueError(f"You can keep up to {MAX_THEMES} themes. Delete one first.")
        previous = themes.get(name)
        themes[name] = settings
        if persist and not save():
            if previous is None:
                themes.pop(name)
            else:
                themes[name] = previous
            raise ValueError("Could not save the theme. Check the saved-state file is writable.")


def disconnect_govee():
    global govee_key, govee_devices
    with govee_lock:
        with lock:
            previous = govee_key
            govee_key = ""
            if not save():
                govee_key = previous
                raise ValueError("Cannot remove the key. Check the saved-state file is writable and try again.")
        govee_devices = []
        govee_cache.clear()


def ask_keys(selected):
    if selected == "all":
        return list(lights)
    return [selected] if isinstance(selected, str) and selected in lights else []


CHAT_TTL, CHAT_TURNS = 1200, 6
ASK = """Govee controller. JSON only: {"say":"short reply or one clarification question","actions":[]}, max 16 actions. Unclear: ask, no actions. say only what the actions really change. Only requested changes; no code. No lights: questions, themes and location still work; explain when a light is needed. target=light id|selected|all (default selected); never guess a missing selection. Schedule asks about all/every timers, or timers named by theme or time that exist on other lights, target every light that has them, and say which lights changed.
Actions:
{"type":"set","settings":{}} optional fields: on bool, brightness 1-100 (0-1 = extra dim, below the light's lowest step; only when context extra_dim is true, else turn it on first with extra_dim), effect, colors 1-6 RGB integer triples 0-255, speed .05-5, amount .05-1, bulbs light's slot count RGBs (a shorter list repeats along the light) or null, animation or null. Effects: wave, smoothwave (slow), shimmer, twinkle, comet, fire, aurora, solid, pattern, chase (color blocks moving along; amount sets bulbs per color: under .17 = 1, .3 = 2, .5 = 4), march (colors in order, one per bulb, stepping along), breathe, rainbow, paint, custom. effect white + kelvin 2000-9000 (2700 warm, 4000 neutral, 6500 cool) = the light's real white LEDs, still, any light; use it for warm/cool/true white. razer=false supports only power, brightness, one solid color, white and timers.
custom animation={"frames":[{"pattern":[RGB,...],"duration":seconds,"fade":0..1}],"shift":integer,"motion":"forward|center|outward","block":integer}. 1-16 frames, 1..bulbs colors/pattern repeated, duration 1/12..60s, fade at end toward next shifted frame; shift -bulbs..bulbs each frame; block 1..bulbs per color. Loop; speed multiplies playback, so send speed 1 with a new custom animation. Prefer short custom patterns for new effects. Slow police: red/blue pattern, block half bulbs, shift half bulbs, duration 2. center moves inward.
{"type":"paint","indices":[0,1],"color":[r,g,b]} zero based: user-visible bulb 1 is index 0. Use paint for one bulb; leave all other bulbs/lights unchanged. Use supplied light ids/names and per-light capabilities; never assume two lights or group neighboring bulbs.
{"type":"save_theme","name":"name","settings":{}} creates from DEFAULT + settings without a light; omit settings to save target's resulting look (one look required). Never save a look a theme already has (brightness aside): apply_theme that one. {"type":"apply_theme","name":"theme or preset"} restores saved settings including brightness; presets keep brightness. {"type":"rename_theme","name":"old","new":"new"}, {"type":"delete_theme","name":"name"}.
{"type":"schedule","schedule":{"add":[{"time":"HH:MM|sunset|sunset-20","action":"on|off","days":[5,6],"theme":"name","enabled":true}],"edit":[{"id":"id","enabled":false}],"delete":["id"],"use":true}} optional keys; edit=id+changes. Mon=0..Sun=6, default daily; sunset offset +/-120min, requires location to run. theme/preset on timers only; omit=last look. fade:true = on rises from 1% over 15 min, off dims over 15 min then turns off (sunrise/sleep). once:true = runs one time at its next matching time, then deletes itself; for "in 30 min" or "tonight at 11" add a once timer using context now (local weekday HH:MM). Max 10 timers/light. use=master switch: no timer runs while false; set true whenever the user wants timers on or running, else keep. Never changes lights now. Midnight off ends the preceding on-night; use same days as on.
{"type":"location","lat":number,"lon":number} only user-provided coordinates; ask if unknown. {"type":"rename_light","name":"name"}, {"type":"undo"}, {"type":"flash"}, {"type":"reconnect"}, {"type":"forget_light"}, {"type":"scan"}, {"type":"save_lights","lights":[{"id":"discovered id","name":"name"}]}. Setup/network/account actions must be alone; scan then let user choose discovered lights.
{"type":"govee_refresh"}, {"type":"govee_disconnect"}, {"type":"govee_scenes"}, {"type":"ask_use","use":false}, {"type":"extra_dim","use":true} (Settings switch; off puts lights under 1% back at 1%), {"type":"clear_chat"}. Enter account keys in page; browser location/QR/preview/help are page controls. Keep brightness for other edits unless asked. Names max 30 light/40 theme. Chat expires after """ + str(CHAT_TTL // 60) + """ quiet min.
Options: when the user asks for options, ideas, previews, choices or "a few" looks, reply with 2-4 "options":[{"name":"2-3 words","settings":{}}] and no actions; each a full distinct look (effect, colors, speed, amount; custom animation allowed; no on/brightness); say one short line. They preview and try them on the light themselves."""
chat = {"at": 0.0, "turns": []}  # short memory for follow-ups; forgotten after 20 quiet minutes so each ask stays cheap
SETTINGS = {"type": "object", "additionalProperties": False, "properties": {
                "on": {"type": "boolean"},
                "brightness": {"type": "number", "minimum": 0, "maximum": 100},
                "speed": {"type": "number", "minimum": .05, "maximum": 5},
                "amount": {"type": "number", "minimum": .05, "maximum": 1},
                "effect": {"type": "string", "enum": [*EFFECTS, "white"]},
                "kelvin": {"type": "integer", "minimum": 2000, "maximum": 9000},
                "colors": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"$ref": "#/$defs/rgb"}},
                "bulbs": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/pattern"}]},
                "animation": {"anyOf": [{"type": "null"}, {"type": "object", "required": ["frames"], "additionalProperties": False, "properties": {
                    "shift": {"type": "integer", "minimum": -N, "maximum": N},
                    "motion": {"type": "string", "enum": ["forward", "center", "outward"]},
                    "block": {"type": "integer", "minimum": 1, "maximum": N},
                    "frames": {"type": "array", "minItems": 1, "maxItems": 16, "items": {
                        "type": "object", "required": ["pattern", "duration"], "additionalProperties": False, "properties": {
                            "pattern": {"$ref": "#/$defs/pattern"},
                            "duration": {"type": "number", "minimum": 1 / FPS, "maximum": 60},
                            "fade": {"type": "number", "minimum": 0, "maximum": 1}}}},
                }}]},
            }}
ASK_SCHEMA = json.dumps({
    "type": "object", "required": ["say", "actions"], "additionalProperties": False,
    "$defs": {
        "rgb": {"type": "array", "minItems": 3, "maxItems": 3,
                "items": {"type": "integer", "minimum": 0, "maximum": 255}},
        "pattern": {"type": "array", "minItems": 1, "maxItems": N, "items": {"$ref": "#/$defs/rgb"}},
    },
    "properties": {
        "say": {"type": "string"},
        "options": {"type": "array", "maxItems": 4, "items": {"type": "object", "required": ["name", "settings"], "additionalProperties": False,
                    "properties": {"name": {"type": "string", "maxLength": 40}, "settings": SETTINGS}}},
        "actions": {"type": "array", "maxItems": 16, "items": {"type": "object", "required": ["type"], "properties": {
            "type": {"type": "string", "enum": ["set", "paint", "save_theme", "apply_theme", "rename_theme",
                "delete_theme", "schedule", "location", "rename_light", "undo", "flash", "reconnect", "forget_light",
                "scan", "save_lights", "govee_refresh", "govee_disconnect", "govee_scenes", "ask_use", "extra_dim", "clear_chat"]},
            "target": {"type": "string"},
            "color": {"$ref": "#/$defs/rgb"},
            "indices": {"type": "array", "minItems": 1, "maxItems": N,
                        "items": {"type": "integer", "minimum": 0, "maximum": N - 1}},
            "settings": SETTINGS,
        }}},
    },
}, separators=(",", ":"))


def chat_view():
    if time.time() - chat["at"] > CHAT_TTL:
        chat["turns"] = []
    return {"ask_undo": chat.get("undo_id") if chat["turns"] else None, "turns": chat["turns"], "expires_in": max(0, int(chat["at"] + CHAT_TTL - time.time()))}


def ask_prompt(keys, text):
    bulbs = any(w in text.lower() for w in ("bulb", "paint", "pixel"))
    def small(p):  # a leftover animation on a non-custom effect is unused; showing it made Claude misread the look
        return {k: v for k, v in p.items() if k != "tile" and (k != "bulbs" or bulbs) and (k != "animation" or p.get("effect") == "custom") and v is not None}
    def playing(key, p):
        if p["effect"] == "scene":
            return small(p | {"colors": scene_colors(key, p["scene"]), "bulbs": None})
        return small(p)
    with lock:
        data = {"selected": keys, "lights": {k: {"name": lights[k]["name"], "look": playing(k, look(v)),
                "capabilities": capability(k), "schedule": schedule[k]} for k, v in st.items()}, "presets": BUILTIN, "extra_dim": extra_dim,
                "themes": {k: small(v) for k, v in themes.items()},
                "history": {k: [playing(k, h) for h in st[k]["history"][-3:]] for k in keys},
                "location_set": location is not None, "now": dt.datetime.now().strftime("%a %H:%M"), "found": [{"id": k, "sku": d["sku"]} for k, d in found.items() if k not in lights],
                "chat": chat_view()["turns"], "request": text[:500]}
        return json.dumps(data, separators=(",", ":"))


class AskStopped(Exception):
    pass


def kill_tree(p):  # claude runs helpers of its own; end them too, or they keep its output open
    try:
        os.killpg(p.pid, signal.SIGKILL) if os.name == "posix" else p.kill()
    except OSError:
        pass


def stop_ask(aid):
    with ask_guard:
        if len(ask_stopped) > 50:
            ask_stopped.clear()
        ask_stopped.add(aid)  # also stops an ask whose request is still on its way
        if ask_proc and ask_proc[0] == aid:
            kill_tree(ask_proc[1])


def ask_claude(keys, text, aid=None):
    global ask_proc
    if not ask_lock.acquire(blocking=False):
        raise ValueError("Claude is still working on the last ask. Wait a second.")
    try:
        prompt = ask_prompt(keys, text)
        with ask_guard:
            if aid in ask_stopped:
                raise AskStopped
            p = subprocess.Popen(["claude", "-p", "--model", "haiku", "--tools", "", "--strict-mcp-config",
                                  "--no-session-persistence", "--effort", "low", "--output-format", "json", "--json-schema", ASK_SCHEMA, "--system-prompt", ASK,
                                  "--disable-slash-commands", "--setting-sources", "",
                                  "--exclude-dynamic-system-prompt-sections"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=HERE, start_new_session=True)
            ask_proc = (aid, p)
        try:
            stdout, _ = p.communicate(prompt, timeout=60)
        except subprocess.TimeoutExpired:
            kill_tree(p); p.communicate()
            raise
        finally:
            with ask_guard:
                ask_proc = None
        if aid in ask_stopped:
            raise AskStopped
        if len(stdout) > MAX_BODY:
            raise ValueError("Claude's answer was too large. Try a simpler request.")
        if p.returncode:
            raise ValueError("Claude could not answer. Check Claude Code is signed in and has usage available.")
        try:
            result = json.loads(stdout)
        except ValueError:
            raise ValueError("Claude returned invalid JSON. Try again.")
        if not isinstance(result, dict) or result.get("is_error") or not isinstance(result.get("structured_output"), dict):
            raise ValueError("Claude could not produce a valid answer. Try again.")
        return result["structured_output"]
    except FileNotFoundError:
        raise ValueError("The claude command was not found on this computer.")
    except subprocess.TimeoutExpired:
        raise ValueError("Claude took too long to answer. Try again.")
    except (OSError, UnicodeError):
        raise ValueError("Could not run Claude Code. Check it opens on this computer.")
    finally:
        ask_lock.release()


def ask_options(raw):
    """Option cards Claude suggested: [name, settings, preview frames]. A bad option is dropped, not the reply."""
    out = []
    for o in raw if isinstance(raw, list) else []:
        try:
            p = {k: v for k, v in clean(dict(o["settings"])).items() if k not in ("on", "brightness")}
            if p.get("effect") in (None, "scene"):
                continue
            out.append([" ".join(str(o["name"]).split())[:40] or "Option", p, clip(p)])
        except (ValueError, TypeError, KeyError):
            continue
    return out[:4]


def apply_answer(answer, keys):
    actions = answer.get("actions") if isinstance(answer, dict) else None
    # Network actions take govee_lock before lock; keep them outside the batch lock.
    if (isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict) and
        actions[0].get("type") in ("flash", "reconnect", "forget_light", "scan", "save_lights", "govee_refresh", "govee_disconnect", "govee_scenes", "ask_use", "extra_dim", "clear_chat")):
        return _apply_answer(answer, keys)
    with command_batch():
        result = _apply_answer(answer, keys)
    changed = answer.pop("changed_lights", [])
    if missing := settled(changed):
        names = " and ".join(missing)
        if len(missing) == len(changed):
            raise ValueError(f"{names} stopped answering, so the lights did not change.")
        result = (f"{result[0]} {names} stopped answering and did not change.", result[1])
    return result


def _apply_answer(answer, keys):
    global location, ask_on
    # Validate the whole batch against copies before any device or saved-state change.
    if not isinstance(answer, dict) or set(answer) - {"say", "actions"} or not isinstance(answer.get("say"), str):
        raise ValueError("Claude returned an invalid answer.")
    actions = answer.get("actions")
    if not isinstance(actions, list) or len(actions) > 16:
        raise ValueError("Claude must return up to 16 actions.")
    looks, saved = {k: look(v) for k, v in st.items()}, dict(themes)
    histories = {k: list(v["history"]) for k, v in st.items()}
    before_histories = {k: list(h) for k, h in histories.items()}
    scheds = {k: dict(v, timers=list(v["timers"])) for k, v in schedule.items()}
    changed_schedules = set()
    location_set = location is not None
    plan, missed = [], set()
    for a in actions:
        if not isinstance(a, dict):
            raise ValueError("Invalid action.")
        kind = a.get("type")
        fields = {"set": {"settings"}, "paint": {"indices", "color"}, "schedule": {"schedule"},
                  "save_theme": {"name", "settings"}, "apply_theme": {"name"},
                  "rename_theme": {"name", "new"}, "delete_theme": {"name"},
                  "rename_light": {"name"}, "undo": set(), "location": {"lat", "lon"},
                  "flash": set(), "reconnect": set(), "forget_light": set(), "scan": set(),
                  "save_lights": {"lights"}, "govee_refresh": set(), "govee_disconnect": set(),
                  "govee_scenes": set(), "ask_use": {"use"}, "extra_dim": {"use"}, "clear_chat": set()}
        if kind not in fields or set(a) - (fields[kind] | {"type", "target"}):
            raise ValueError("Unknown action or field.")
        target = a.get("target", "selected")
        if not isinstance(target, str):
            raise ValueError("Invalid light target.")
        targets = list(st) if target == "all" else list(keys) if target == "selected" else [target]
        needs_light = kind in ("set", "apply_theme", "paint", "schedule", "rename_light", "undo", "reconnect", "forget_light", "govee_scenes") or kind == "save_theme" and "settings" not in a
        if needs_light and (not targets or any(k not in st for k in targets)):
            raise ValueError("Add a light in Manage lights first." if not st else "Pick a saved light, then try again. The selected light may have been forgotten.")
        if kind in ("set", "apply_theme", "paint", "undo"):
            missed.update(k for k in targets if not reachable(k))
            targets = hold(targets)
        value = None
        if kind in ("flash", "reconnect", "forget_light", "scan", "save_lights", "govee_refresh", "govee_disconnect", "govee_scenes", "ask_use", "extra_dim", "clear_chat"):
            # Network/setup operations cannot be simulated as part of an atomic look batch.
            if len(actions) != 1:
                raise ValueError("Ask for setup, network or chat changes separately.")
            if kind == "flash":
                if not targets or any(k not in st and k not in found for k in targets):
                    raise ValueError("Pick a saved or discovered light to flash. Scan if needed.")
                for k in targets:
                    flash(k)
            elif kind == "reconnect":  # handed to reconnect_tick: connection news shows in the page's alert, never in the chat
                for k in targets:
                    st[k]["error"] = st[k]["error"] or "asked to reconnect"
                    retry[k] = (0, 0)
            elif kind == "forget_light":
                for k in targets:
                    forget_light(k)
            elif kind == "scan":
                discover()
                return f"Found {len(found)} lights. Choose lights in Manage lights to add them.", False
            elif kind == "save_lights":
                save_lights(a.get("lights"))
            elif kind == "govee_refresh":
                import_devices(govee_key)
            elif kind == "govee_disconnect":
                disconnect_govee()
            elif kind == "govee_scenes":
                if len(targets) != 1:
                    raise ValueError("Pick one light to read its Govee scenes.")
                return json.dumps(imported_scenes(targets[0]))[:300], False
            elif kind == "extra_dim":
                set_extra_dim(a.get("use"))
            elif kind == "ask_use":
                if type(a.get("use")) is not bool:
                    raise ValueError("Ask use must be true or false.")
                with lock:
                    ask_on = a["use"]
                    save()
            else:
                chat.update(at=0, turns=[])
            return answer["say"][:300], False
        if kind == "location":
            value = clean_location(a.get("lat"), a.get("lon"))
            location_set = True
        elif kind in ("set", "apply_theme") or kind == "save_theme" and "settings" in a:
            value = a.get("settings") if kind != "apply_theme" else saved.get(a.get("name"), BUILTIN.get(a.get("name")))
            if not isinstance(value, dict) or set(value) - set(KEYS):
                raise ValueError("Invalid settings.")
            value = dict(value)
            if kind == "apply_theme":
                if a.get("name") not in saved:
                    value.pop("brightness", None)
                value["on"] = True
            for field, low, high in (("speed", .05, 5), ("amount", .05, 1), ("brightness", 0 if extra_dim else 1, 100)):
                if field in value and (type(value[field]) not in (int, float) or not low <= value[field] <= high):
                    raise ValueError("Invalid " + field)
            if "on" in value and type(value["on"]) is not bool:
                raise ValueError("Power must be true or false.")
            for field, limit in (("colors", 6), ("bulbs", N)):
                if field in value and not (field == "bulbs" and value[field] is None):
                    rgb_list(value[field], limit)
            value = clean(value)
            if kind == "save_theme":
                value = dict(DEFAULT, **value)
                if value["effect"] == "custom" and value["animation"] is None:
                    raise ValueError("Custom effect needs an animation.")
            for k in targets if kind != "save_theme" else []:
                if set(value) - {"on", "brightness"} and dict(looks[k], **value) != looks[k]:
                    histories[k] = (histories[k] + [looks[k]])[-HISTORY:]
                looks[k] = dict(looks[k], **light_settings(k, value))
                if looks[k]["effect"] == "custom" and looks[k].get("animation") is None:
                    raise ValueError("Custom effect needs an animation.")
        elif kind == "paint":
            indices = a.get("indices")
            rgb_list([a.get("color")], 1)
            if not isinstance(indices, list) or not 1 <= len(indices) <= N or any(type(i) is not int or not 0 <= i < N for i in indices):
                raise ValueError("Invalid bulb indices.")
            value = {}
            for k in targets:
                if not per_bulb(capability(k)) or any(i >= capability(k)["bulbs"] for i in indices):
                    raise ValueError("Per-bulb paint needs a supported light and valid bulb indices.")
                b = [[int(v) for v in c] for c in render(looks[k], time.time(), capability(k)["bulbs"])]
                for i in indices:
                    b[i] = a["color"]
                value[k] = {"effect": "paint", "bulbs": b}
                histories[k] = (histories[k] + [looks[k]])[-HISTORY:]
                looks[k] = dict(looks[k], **value[k])
        elif kind == "schedule":
            value = a.get("schedule")
            if not isinstance(value, dict) or set(value) - {"add", "edit", "delete", "use"}:
                raise ValueError("Invalid schedule.")
            if "use" in value and type(value["use"]) is not bool:
                raise ValueError("Schedule use must be true or false.")
            change_timers(scheds, targets, value.get("add", []), value.get("edit", []), value.get("delete", []), saved=saved, location_set=location_set)
            for k in targets:
                scheds[k]["use"] = value.get("use", scheds[k]["use"])
                changed_schedules.add(k)
        elif kind == "undo":
            if any(not histories[k] for k in targets):
                raise ValueError("Nothing to undo.")
            for k in targets:
                previous = histories[k].pop()
                light_settings(k, previous)
                looks[k] = dict(looks[k], **{field: v for field, v in previous.items() if field not in ("on", "brightness")})
        if kind in ("save_theme", "rename_theme", "delete_theme", "rename_light"):
            name = a.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > (30 if kind == "rename_light" else 40):
                raise ValueError("Invalid name.")
            name = " ".join(name.split())
            settings = value
            value = name
            if kind == "save_theme":
                if "settings" not in a and any(looks[k] != looks[targets[0]] for k in targets):
                    raise ValueError("Pick one light to save its look.")
                new = {k: v for k, v in (settings if "settings" in a else looks[targets[0]]).items() if k != "on"}
                if same := twin(name, new, saved):  # point to the one we have instead of a second tile with the same look
                    answer.setdefault("twins", []).append(same)
                    continue
                saved[name] = new
                value = (name, saved[name])
            elif kind in ("rename_theme", "delete_theme"):
                if name not in saved:
                    raise ValueError("That theme does not exist.")
                if kind == "rename_theme":
                    new = a.get("new")
                    if not isinstance(new, str) or not new.strip() or len(new) > 40:
                        raise ValueError("Invalid theme name.")
                    new = " ".join(new.split())
                    if new != name and new in saved:
                        raise ValueError("That theme name already exists.")
                    saved[new] = saved.pop(name)
                    for k, sc in scheds.items():
                        if any(t.get("theme") == name for t in sc["timers"]):
                            sc["timers"] = [dict(t, theme=new) if t.get("theme") == name else t for t in sc["timers"]]
                            changed_schedules.add(k)
                    value = (name, new)
                else:
                    del saved[name]
            elif len(targets) != 1:
                raise ValueError("Pick one light to rename.")
            if len(saved) > MAX_THEMES:
                raise ValueError("Delete a theme first.")
        plan.append((kind, targets, value))
    changed = False
    try:
        for kind, targets, value in plan:
            if kind in ("set", "apply_theme", "paint", "undo"):
                for k in targets:
                    if kind == "undo":
                        undo(k, persist=False)
                    else:
                        changed = push(k, dict(value[k] if kind == "paint" else value), persist=False) or changed
            elif kind == "save_theme":
                save_theme(*value, persist=False)
            elif kind == "rename_theme":  # keeps its place in My themes
                renamed = [(value[1] if k == value[0] else k, v) for k, v in themes.items()]
                themes.clear(); themes.update(renamed)
            elif kind == "delete_theme":
                del themes[value]
            elif kind == "rename_light":
                lights[targets[0]]["name"] = value
            elif kind == "location":
                location = value
        schedule.update({k: scheds[k] for k in changed_schedules})
    finally:
        if plan:
            save()
    answer["changed_lights"] = list(dict.fromkeys(k for kind, targets, _ in plan if kind in ("set", "apply_theme", "paint", "undo") for k in targets))
    note = f" Can’t reach {' and '.join(lights[k]['name'] for k in missed)}." if missed else ""
    note += "".join(f" “{n}” already has this look, so I didn’t save a copy." for n in dict.fromkeys(answer.get("twins", [])))
    if changed:
        # Keep references in memory only. A later edit or Undo replaces the top entry.
        answer["undo_entries"] = {k: st[k]["history"][-1] for k, old in before_histories.items()
                                  if st[k]["history"] and all(st[k]["history"][-1] is not h for h in old)}
    return answer["say"][:300 - len(note)] + note, bool(answer.get("undo_entries"))


PREVIEWS = None
PHONE = f"http://localhost:{PORT}"
PHONE_IP = PHONE
VERSION = dt.datetime.fromtimestamp((HERE / "server.py").stat().st_mtime, dt.timezone.utc).strftime("%Y-%m-%d")

def phone_address(ip):
    name = socket.gethostname().split(".")[0] + ".local"
    try:
        socket.gethostbyname(name)
    except OSError:
        return f"http://{ip}:{PORT}"
    return f"http://{name}:{PORT}"


def refresh_phone_address():
    global PHONE, PHONE_IP
    try:  # A UDP connect selects the route without sending a packet.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect(("8.8.8.8", 80))
            ip = route.getsockname()[0]
    except OSError:
        return
    address = f"http://{ip}:{PORT}"
    if address != PHONE_IP:
        PHONE, PHONE_IP = phone_address(ip), address


def set_phone_access(body):
    global phone_enabled, phone_secret, phone_multiple, phone_device, phone_old_link
    with lock:
        previous = phone_enabled, phone_secret, phone_multiple, phone_device, phone_old_link
        if body.get("rotate") is True:
            if not phone_enabled:
                raise ValueError("Turn on phone access first.")
            phone_old_link = sha256(invite_secret(phone_secret).encode("ascii")).hexdigest()
            phone_secret = secrets.token_urlsafe(32)
            phone_device = ""
        elif type(body.get("multiple")) is bool:
            phone_multiple = body["multiple"]
        elif type(body.get("enabled")) is bool:
            phone_enabled = body["enabled"]
            if phone_enabled and not phone_secret:
                phone_secret = secrets.token_urlsafe(32)
        else:
            raise ValueError("Choose a phone access setting.")
        if not save():
            phone_enabled, phone_secret, phone_multiple, phone_device, phone_old_link = previous
            raise ValueError("Couldn’t save phone access. Try again.")
        if body.get("rotate") is True or not phone_enabled:
            phone_seen.clear()
            phone_failures.clear()
        elif not phone_multiple:
            for device in set(phone_seen) - {phone_device}:
                phone_seen.pop(device)
        if phone_tunnel:
            # Access is already revoked. Give open phones time to see why before SSH closes.
            phone_tunnel.configure(phone_enabled, 4 if not phone_enabled else 0)


def recent(attempts, seconds):
    now = time.monotonic()
    while attempts and attempts[0] <= now - seconds:
        attempts.popleft()
    return now


def phone_cookie(token, device):
    signature = digest(token.encode("ascii"), ("Lights phone " + device).encode("ascii"), "sha256").hex()
    return f"{device}.{signature}"


def invite_secret(token):
    mac = digest(token.encode("ascii"), b"Lights phone link", "sha256")
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")


def device_from_cookie(headers, token):
    if len(headers.get_all("Cookie", [])) != 1:
        return ""
    cookie = SimpleCookie()
    try:
        cookie.load(headers["Cookie"])
    except CookieError:
        return ""
    if PHONE_COOKIE not in cookie:
        return ""
    value = cookie[PHONE_COOKIE].value
    device, _, signature = value.partition(".")
    if DEVICE_KEY.fullmatch(device) and len(signature) == 64 and value.isascii():
        if compare_digest(value, phone_cookie(token, device)):
            return device
    return ""


def pair_phone(device, token):
    global phone_device
    device = device or secrets.token_urlsafe(16)
    if not phone_device:
        phone_device = device
        if not save():
            phone_device = ""
            return ""
    return phone_cookie(token, device)


PHONE_REASONS = ("off", "in-use", "replaced", "broken", "unlinked", "wait")


def phone_status_page(reason):
    return (HERE / "phone-status.html").read_bytes().replace(b"__PHONE_STATUS__", reason.encode("ascii"))


def phone_shell():
    return stamped_shell((HERE / "index.html").stat().st_mtime_ns)


@lru_cache(maxsize=1)
def stamped_shell(_mtime):
    page = (HERE / "index.html").read_bytes()
    revision = sha256(page).hexdigest()
    return revision, page.replace(b'<html lang="en">', f'<html lang="en" data-shell="{revision}">'.encode(), 1)


@lru_cache(maxsize=8)
def encoded_asset(data, compress):
    if compress:
        data = gzip.compress(data, compresslevel=1, mtime=0)
    return data, '"' + sha256(data).hexdigest() + '"'


class Server(ThreadingHTTPServer):
    server_bind = TCPServer.server_bind  # skips HTTPServer's reverse-DNS lookup, which can stall startup ~30 s
    public = False


class PhoneServer(Server):
    public = True


def light_view(key, frame=True, device=None, *, remote=False):
    s = st[key].copy()
    history = s.pop("history")[:]
    view = s if frame else {k: v for k, v in s.items() if k != "frame"}
    up = reachable(key)
    view["error"] = s["error"] = s["error"] or (None if up else NO_ANSWER)
    if history:
        last = view["undo_look"] = undo_look(history[-1])
        if last["effect"] == "scene":
            last["scene_colors"] = scene_colors(key, last["scene"])
    if s["effect"] == "scene":
        view["scene_colors"] = scene_colors(key, s["scene"])
        if frame:
            view["frame"] = scene_frame(key, view["scene_colors"])
    elif frame and s["effect"] == "white":
        view["frame"] = render(s, 0, capability(key)["bulbs"])
        view["before_white"] = next((h["effect"] for h in reversed(history) if h.get("effect") not in ("white", "scene")), "solid")
    device = lights[key] if device is None else device
    if remote:
        device = {k: v for k, v in device.items() if k != "ip"}
        view.pop("said", None)
        if view["error"]:
            view["error"] = "Light unavailable"
    return view | {"reachable": up, "unconfirmed": key in undecided, "away": not up and lan_open() and off_network(lights[key]["ip"]),
                   "undo": len(history), "short": short(key), "paused": key in paused,
                   "reconnecting": bool(s["error"]) and retry.get(key, (0,))[0] < len(BACKOFF)} | device | {
                       "capabilities": capability(key), "untested": device.get("sku") in UNTESTED, "known": device.get("sku") in MODELS}


# The page includes the selected light even on account and setup requests.
POST_FIELDS = {
    "phone-access": "rotate multiple enabled", "govee/refresh": "key", "govee/disconnect": "",
    "update/check": "", "update/install": "", "fav-scene": "scene on", "ping": "enabled",
    "extra-dim": "enabled", "model_ask": "sku action", "untested": "enabled", "govee/scenes": "",
    "clip": "bulbs settings", "effect-previews": "colors speed amount", "network": "",
    "network/settings": "", "scan": "", "lights": "lights", "light/flash": "id", "light/forget": "id",
    "location": "lat lon auto", "theme": "name settings replace", "theme/rename": "name new",
    "theme/delete": "name", "chat/clear": "", "ask/use": "use", "ask/stop": "id", "ask": "text id",
    "play-scene": "scene", "set": "settings theme tile toggle again", "undo": "settings stop ask_undo",
    "schedule": "add edit delete", "schedule/use": "use", "reconnect": "",
}


def post_body(path, raw):
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError("send a JSON object")
    fields = POST_FIELDS.get(path.removeprefix("/api/"), "")
    if set(body) - {"light", "preview_light"} - set(fields.split()):
        raise ValueError("Unexpected field in request.")
    if body.get("light") is None:
        body.pop("light", None)  # Ask works without a selection
    for field in ("toggle", "again", "stop", "use", "auto", "replace", "rotate", "multiple", "enabled", "on"):
        if field in body and type(body[field]) is not bool:
            raise ValueError(f"{field} must be true or false.")
    for field in ("name", "new", "id", "text", "light", "scene", "preview_light"):
        if field in body and not isinstance(body[field], str):
            raise ValueError(f"{field} must be text.")
    settings = body.get("settings", {})
    if not isinstance(settings, dict) or set(settings) - set(KEYS):
        raise ValueError("Send a JSON object with valid look settings.")
    for field in ("speed", "amount", "brightness"):
        value = settings.get(field, body.get(field, 0))
        if type(value) not in (float, int) or not math.isfinite(value):
            raise ValueError(f"{field} must be a number.")
    if path == "/api/set" and not settings and not body.get("toggle"):
        raise ValueError("Choose a setting to change.")
    if path in ("/api/ask/use", "/api/schedule/use") and "use" not in body:
        raise ValueError("Choose whether to enable this feature.")
    if path.startswith("/api/theme") and not body.get("name", "").strip():
        raise ValueError("Give the theme a name.")
    if path == "/api/ask" and not body.get("text", "").strip():
        raise ValueError("Enter a question.")
    return body


class H(BaseHTTPRequestHandler):
    timeout = 30  # a client that never sends its body must not hold a thread forever
    def reply(self, code, body, ctype="application/json", *, cache="no-store", headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        if code != 304:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if code == 200 and self.path.split("?")[0] == "/api/state":
            self.send_header("X-Lights-Shell", phone_shell()[0])  # every open page reloads when index.html changes
        if self.public:
            if self.close_connection:
                self.send_header("Connection", "close")
            self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.send_header("X-Lights-Response", "1")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'")
        if getattr(self, "phone_session", ""):
            self.send_header("Set-Cookie", f"{PHONE_COOKIE}={self.phone_session}; Path=/; Max-Age=34560000; Secure; HttpOnly; SameSite=Lax")
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):  # Phone gave up during a network change.
            self.close_connection = True

    def accepts_gzip(self):
        weights = {}
        for entry in ",".join(self.headers.get_all("Accept-Encoding", [])).lower().split(","):
            coding, _, quality = entry.partition(";")
            try:
                weights[coding.strip()] = float(quality.strip().removeprefix("q=")) if quality else 1
            except ValueError:
                continue
        return weights.get("gzip", weights.get("*", 0)) > 0

    def phone_asset(self, body, ctype="application/json", *, validate=True):
        compress = self.accepts_gzip()
        data, tag = encoded_asset(body, compress)
        headers = [("Vary", "Accept-Encoding")]
        if validate:
            headers.append(("ETag", tag))
            tags = self.headers.get("If-None-Match", "").split(",")
            if any(t.strip().removeprefix("W/") in (tag, "*") for t in tags):
                return self.reply(304, b"", cache="private, no-cache", headers=headers)
        if compress:
            headers.append(("Content-Encoding", "gzip"))
        return self.reply(200, data, ctype, cache="private, no-cache" if validate else "no-store", headers=headers)

    def phone_json(self, body):
        data = json.dumps(body).encode()
        if self.accepts_gzip():
            return self.reply(200, gzip.compress(data, compresslevel=1, mtime=0), headers=(("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")))
        return self.reply(200, data, headers=(("Vary", "Accept-Encoding"),))

    def live_json(self, body, selected):
        preview = live_preview(body["lights"].get(selected), time.time())
        if preview:
            body["preview"] = {"light": selected} | preview
        return self.phone_json(body) if self.public else self.reply(200, body)

    @property
    def public(self):
        return getattr(getattr(self, "server", None), "public", False)

    def parse_request(self):
        self.phone_bootstrap, self.phone_session = False, ""
        if not super().parse_request():
            return False
        if not self.public:
            return True
        # Reuse the TLS/SSH connection for polls. Only bodyless GETs may stay open.
        lengths = self.headers.get_all("Content-Length", [])
        if self.command != "GET":
            self.close_connection = True
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) > 1
                or self.command == "GET" and lengths not in ([], ["0"])):
            self.close_connection = True
            self.reply(403, {"error": "Invalid request framing."})
            return False
        if not self.authorize_phone():
            return False
        if self.command not in ("GET", "POST"):
            self.reply(404, {"error": "not found"})
            return False
        return True

    def authorize_phone(self):
        status = self.check_phone()
        if status == "ok":
            return True
        self.close_connection = True
        route = self.path.split("?")[0]
        if status == "icon":
            name = ICONS[self.path]
            self.reply(200, (HERE / name).read_bytes(), "image/svg+xml" if name.endswith(".svg") else "image/png")
        elif status == "prefetch":
            # No page: Safari must not keep this answer for the real tap, which then pairs.
            self.reply(503, b"", "text/plain")
        elif self.command == "GET" and (route in ("/", "/index.html") or route.startswith("/phone/")):
            reason = status if status in PHONE_REASONS else "broken"
            self.reply(403, phone_status_page(reason), "text/html; charset=utf-8")
        else:
            self.reply(403, {"error": "Open the current link from Lights."})
        return False

    def check_phone(self):
        with lock:
            origin = phone_tunnel and phone_tunnel.url
            if not origin or not phone_secret:
                return "denied"
            host = origin.removeprefix("https://")
            if self.headers.get_all("Host") not in ([host], [host + ":443"]):
                return "denied"
            if self.command == "GET" and self.path in ICONS:
                return "icon"  # iOS fetches the Home Screen icon without the pairing cookie (older versions always), so it showed an "L"
            if not phone_enabled:
                return "off"
            if self.command == "POST" and self.headers.get_all("Origin") not in (None, [origin]):
                return "denied"
            device = device_from_cookie(self.headers, phone_secret)
            paired = bool(device and (phone_multiple or compare_digest(device, phone_device)))
            now = recent(phone_failures, 10)
            prefix = "/phone/"
            if self.command == "GET" and self.path.startswith(prefix):
                purpose = self.headers.get("Sec-Purpose", self.headers.get("Purpose", ""))
                if "prefetch" in purpose.lower():
                    return "prefetch"
                if not paired and len(phone_failures) >= 12:
                    return "wait"
                candidate = self.path[len(prefix):].encode("latin-1")
                if compare_digest(candidate, invite_secret(phone_secret).encode("ascii")):
                    if phone_device and not (phone_multiple or paired):
                        return "in-use"
                    self.phone_session = pair_phone(device, phone_secret)
                    if self.phone_session:
                        self.phone_bootstrap = True
                        paired = True
                else:  # an old link must fail even with a newer cookie
                    if len(phone_failures) < 12:
                        phone_failures.append(now)
                    old = sha256(candidate).hexdigest()
                    return "replaced" if phone_old_link and compare_digest(old, phone_old_link) else "broken"
            if not paired:
                if device:
                    return "in-use"
                # A Lights cookie that no longer checks out was signed by a link that has since been replaced.
                return "replaced" if PHONE_COOKIE + "=" in self.headers.get("Cookie", "") else "unlinked"
            if self.command == "GET" and self.path.split("?")[0] == "/api/state":
                if len(phone_seen) >= 100 and device not in phone_seen:
                    phone_seen.pop(min(phone_seen, key=phone_seen.get))
                phone_seen[device] = now
            self.phone_token, self.phone_device = phone_secret, device
            return "ok"

    def allowed(self):
        if self.public:
            return bool(getattr(self, "phone_token", ""))
        try:
            a = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if not (a.is_private or a.is_loopback):  # home Wi-Fi and this computer only
            return False
        # DNS rebinding: a website can point its own domain at this computer; only answer local names and IPs
        host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]").lower().rstrip(".")
        try:
            return ipaddress.ip_address(host).is_private or ipaddress.ip_address(host).is_loopback
        except ValueError:
            return not host or "." not in host or host.endswith((".local", ".lan", ".home", ".home.arpa", ".internal"))

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {"error": "home Wi-Fi only"})
        if getattr(self, "phone_bootstrap", False):
            return self.phone_asset(phone_shell()[1], "text/html; charset=utf-8", validate=False)
        if self.path.split("?")[0] == "/api/govee-scenes":
            try:
                dev = parse_qs(urlparse(self.path).query).get("light", [""])[0]
                return self.reply(200, scenes_for_light(dev))
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
        if self.path == "/api/govee":
            return self.reply(200, {"connected": bool(govee_key), "devices": [
                {"id": d["device"], "name": str(d.get("deviceName") or "")[:MAX_NAME]} for d in govee_devices]})
        if self.path == "/api/schedule":
            now = dt.datetime.now()
            ss = sunset(now.date())
            week_ago = (now - dt.timedelta(days=7)).isoformat()  # a Govee Home timer deleted a week ago stops warning
            out = {}
            for k, sc in schedule.items():
                n = next_run(sc["timers"], now)
                out[k] = dict(sc, next=n and {"at": n[0].isoformat(timespec="minutes"), "id": n[1]["id"]})
            return self.reply(200, out | {"sunset": ss.strftime("%H:%M") if ss else "", "location": bool(location) if self.public else location,
                "outside": {k: {"events": outside.get(k, []), "warnings": repeated_changes([e for e in outside.get(k, []) if e["at"] >= week_ago])} for k in lights}})
        if self.path == "/api/chat":
            return self.reply(200, chat_view())
        if self.path == "/api/themes":
            return self.phone_json(theme_list(cached=True)) if self.public else self.reply(200, theme_list())
        if self.path.split("?")[0] == "/api/state":
            show = parse_qs(urlparse(self.path).query).get("light", ["all"])[0]
            saved = list(lights.items())
            allowed = lan_allowed()
            views = {k: light_view(k, show in ("all", k), d, remote=self.public) for k, d in saved if k in st}
            return self.live_json({"lights": views,
                                    "found": [{"id": k, "sku": d["sku"], "short": short(k),
                                               "variable": capability(k).get("variable", False), "max": capability(k).get("max", N)}
                                              for k, d in found.items() if k not in lights],
                                    "n": N, "phone": None if self.public else PHONE, "phone_ip": None if self.public else PHONE_IP, "phone_access": self.phone_access(), "themes_revision": themes_revision, "version": VERSION, "claude": CLAUDE, "ask": ask_on, "untested": try_untested, "extra_dim": extra_dim, "ping": ping_on, "fav_scenes": fav_scenes, "model_ask": model_ask, "model_uses": MODEL_USES, "update": update.settings(APP_VERSION),
                                    "lan": {"asked": lan_open(), "allowed": allowed, "fallback": allowed is False and fallback_app()}},
                                  next((k for k in views if reachable(k)), "") if show == "all" else show)
        if self.path == "/api/previews":
            if self.public:
                return self.phone_asset(PREVIEWS)
            return self.reply(200, PREVIEWS)
        if self.path == "/api/phone-status":
            return self.reply(200, {"ok": True})
        if self.path == "/phone-offline":
            return self.reply(200, phone_status_page("offline"), "text/html; charset=utf-8")
        if self.path == "/phone-worker.js":
            return self.reply(200, (HERE / "phone-worker.js").read_bytes(), "text/javascript; charset=utf-8")
        if self.path.split("?")[0] in ("/", "/index.html"):
            if self.public:
                return self.phone_asset(phone_shell()[1], "text/html; charset=utf-8")
            return self.reply(200, phone_shell()[1], "text/html; charset=utf-8")  # stamped, so an open page sees a new install
        asset = self.path.split("?")[0]
        if asset in ("/vendor/color-controls.js", "/vendor/qrcode.min.js"):
            if self.public:
                return self.phone_asset((HERE / asset[1:]).read_bytes(), "text/javascript; charset=utf-8")
            return self.reply(200, (HERE / asset[1:]).read_bytes(), "text/javascript; charset=utf-8")
        if self.path == "/manifest.json":
            return self.reply(200, (HERE / "manifest.json").read_bytes(), "application/manifest+json")
        if self.path in ICONS:
            name = ICONS[self.path]
            return self.reply(200, (HERE / name).read_bytes(), "image/svg+xml" if name.endswith(".svg") else "image/png")
        self.reply(404, {"error": "not found"})

    def phone_access(self):
        if self.public:
            return {"enabled": True, "remote": True}
        with lock:
            origin = phone_tunnel and phone_tunnel.url
            active_since = time.monotonic() - 60
            return {"enabled": phone_enabled,
                    "link": f"{origin}/phone/{invite_secret(phone_secret)}" if phone_enabled and origin else None,
                    "multiple": phone_multiple,
                    "devices": sum(t > active_since for t in phone_seen.values()),
                    "error": phone_tunnel.error if phone_tunnel else ""}

    def do_POST(self):
        global govee_key, govee_devices, ask_on, lan_asked
        if not self.allowed():
            return self.reply(403, {"error": "home Wi-Fi only"})
        # JSON-only blocks other websites from posting here through the user's browser (no CORS preflight answer)
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return self.reply(415, {"error": "send JSON"})
        try:
            size = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return self.reply(400, {"error": "bad length"})
        if not 0 <= size <= MAX_BODY:
            return self.reply(413, {"error": "too big"})
        try:
            raw = self.rfile.read(size)
            if self.public:
                with lock:
                    valid = (phone_enabled and compare_digest(self.phone_token, phone_secret)
                             and (phone_multiple or compare_digest(self.phone_device, phone_device)))
                if not valid:
                    return self.reply(403, {"error": "Open the current link from Lights."})
            body = post_body(self.path, raw)
            if self.path in ("/api/set", "/api/play-scene", "/api/ask", "/api/undo"):
                use_tick(dt.date.today().isoformat())
            if self.path == "/api/phone-access":
                if self.public:
                    return self.reply(403, {"error": "Manage phone access on your home network."})
                set_phone_access(body)
                return self.reply(200, self.phone_access())
            if self.path == "/api/govee/refresh":
                return self.reply(200, import_devices(body.get("key", govee_key)))
            if self.path == "/api/govee/disconnect":
                disconnect_govee()
                return self.reply(200, {"ok": True})
            if self.path == "/api/update/check":
                try:
                    return self.reply(200, {"available": update.find(launcher_config(), force=True)})
                except Exception:
                    raise ValueError("Couldn't check for updates. Check your internet connection and try again.")
            if self.path == "/api/update/install":
                u = update.settings(APP_VERSION)
                if not u["can_install"]:
                    raise ValueError("This copy of Lights can't update itself. Get the new version from GitHub.")
                if not u["available"]:
                    raise ValueError("There's no update to install.")
                if (u["progress"] or {}).get("stage") not in ("downloading", "installing"):
                    update.write_json(".update-progress", {"stage": "downloading", "progress": 0, "bytes": 0})
                    (update.HERE / ".install-update").touch()  # launch.py runs the installer and restarts this server
                return self.reply(200, {"ok": True})
            if self.path == "/api/fav-scene":
                set_fav_scene(body.get("scene"), body.get("on"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/ping":
                set_ping(body.get("enabled"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/extra-dim":
                set_extra_dim(body.get("enabled"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/model_ask":
                set_model_ask(body.get("sku"), body.get("action"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/untested":
                set_try_untested(body.get("enabled"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/govee/scenes":
                return self.reply(200, imported_scenes(body.get("light")))
            if self.path == "/api/clip":  # one look's preview, e.g. an option card after its speed changes
                bulbs = body.get("bulbs", 24)
                if type(bulbs) is not int or not 1 <= bulbs <= N:
                    raise ValueError("Invalid bulb count.")
                return self.reply(200, {"frames": clip({k: v for k, v in clean(dict(body.get("settings") or {})).items() if k not in ("on", "brightness")}, bulbs=bulbs)})
            if self.path == "/api/effect-previews":  # effect clips in the colors the user picked
                p = clean({k: v for k, v in body.items() if k in ("colors", "speed", "amount")})
                clips = {e: clip(dict(p, effect=e)) for e in EFFECTS if e not in ("paint", "custom")}
                return self.phone_json(clips) if self.public else self.reply(200, clips)
            if self.path == "/api/network":  # the user read why and tapped Continue, so macOS may ask now
                if not lan_asked:
                    lan_asked = True
                    with lock:
                        save()
                    threading.Thread(target=wake, daemon=True).start()  # its scan is the first LAN packet: the prompt
                return self.reply(200, {"ok": True})
            if self.path == "/api/network/settings":
                if self.public:
                    return self.reply(403, {"error": "Open Network settings on the computer running Lights."})
                if sys.platform == "darwin":
                    subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork"], check=False)
                return self.reply(200, {"ok": True})
            if self.path == "/api/scan":
                discover()
                return self.reply(200, {"ok": True, "found": len(found)})
            if self.path == "/api/lights":
                save_lights(body.get("lights"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/light/flash":
                return self.reply(200, {"ok": True, "flashed": flash(str(body.get("id", "")))})
            if self.path == "/api/light/forget":
                forget_light(str(body.get("id", "")))
                return self.reply(200, {"ok": True})
            if self.path == "/api/location":
                global location
                if body.get("auto"):  # browser could not tell us: use this network's internet address instead
                    try:
                        with request.urlopen("https://ipwho.is/", timeout=8) as r:
                            g = json.load(r)
                        body = {"lat": g["latitude"], "lon": g["longitude"]}
                    except Exception:
                        return self.reply(502, {"error": "Could not find your location. Type it in instead."})
                location = clean_location(body.get("lat"), body.get("lon"))
                with lock:
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/theme":
                with lock:
                    if body.get("replace") and body.get("name") not in themes:
                        raise ValueError("That theme no longer exists. Save it as a new theme instead.")
                    selected = body.get("light")
                    if selected and selected != "all" and selected not in st:
                        raise ValueError("Pick a saved light.")
                    answering = [k for k in st if reachable(k)] or list(st)  # "All" is what the page shows: the lights that answer
                    light = selected if selected in st else next(iter(answering), None)
                    if not body.get("settings") and not light:
                        raise ValueError("Set up a light first.")
                    if selected == "all" and not body.get("settings") and any(look(st[k]) != look(st[light]) for k in answering):
                        raise ValueError("The lights have different looks. Pick one light to save its theme.")
                    save_theme(body.get("name", ""), body.get("settings") or look(st[light]))
                return self.reply(200, {"ok": True})
            if self.path == "/api/theme/rename":  # same checks as Claude's rename; timers follow the new name
                apply_answer({"say": "", "actions": [{"type": "rename_theme", "name": body.get("name"), "new": body.get("new")}]}, [])
                return self.reply(200, {"ok": True})
            if self.path == "/api/theme/delete":
                with lock:
                    themes.pop(body["name"], None)
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/chat/clear":
                chat["turns"] = []
                return self.reply(200, {"ok": True})
            if self.path == "/api/ask/use":
                ask_on = body.get("use") is True
                with lock:
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/ask/stop":
                stop_ask(str(body.get("id", "")))
                return self.reply(200, {"ok": True})
            if self.path == "/api/ask":
                if not ask_on:
                    raise ValueError("Ask Claude is off. Turn it on in Settings.")
                keys = ask_keys(body.get("light"))
                if keys and not any(map(reachable, keys)):
                    raise ValueError("Can’t reach your lights. Ask again when they’re back.")
                text, aid = str(body.get("text", "")), str(body.get("id") or "") or None
                if self.public:
                    with lock:
                        now = recent(phone_asks, 60)
                        if len(phone_asks) >= 6:
                            return self.reply(429, {"error": "Too many asks. Try again in a minute."})
                        phone_asks.append(now)
                try:
                    answer = ask_claude(keys, text, aid)
                    options = ask_options(answer.pop("options", None) if isinstance(answer, dict) else None)
                    with ask_guard:  # a Stop that lands now still wins: nothing is applied
                        if aid in ask_stopped:
                            raise AskStopped
                    say, changed = apply_answer(answer, keys)
                except AskStopped:
                    return self.reply(200, {"stopped": True})
                finally:
                    with ask_guard:
                        ask_stopped.discard(aid)
                for k in keys:
                    if k in st:
                        st[k]["said"] = say
                with lock:
                    if not any(a.get("type") == "clear_chat" for a in answer["actions"]):
                        # options ride along so Claude knows "the second one" next turn; the page only reads the first three
                        chat["turns"] = (chat["turns"] + [[text[:500], say, changed] + ([[[n, o] for n, o, _ in options]] if options else [])])[-CHAT_TURNS:]
                        chat["at"] = time.time()
                        chat["undo_id"] = secrets.token_hex(16) if changed else None
                        chat["undo_entries"] = answer.pop("undo_entries", {})
                    current_chat = chat_view()
                made = sorted({{"save_theme": "themes", "rename_theme": "themes", "schedule": "schedule"}.get(a.get("type")) for a in answer["actions"]} - {None})
                return self.reply(200, {"say": say, "changed": changed, "options": options, "made": made, "ring": answer.get("twins", [])} | current_chat)
            keys = list(lights) if body.get("light") == "all" else [body.get("light")]
            if not keys or any(k not in st for k in keys):
                return self.reply(400, {"error": "That light was removed. Reload the page." if lights else "Set up a light first."})
            preview_light = body.get("preview_light")
            if not isinstance(preview_light, str):
                preview_light = keys[0]
            if self.path == "/api/play-scene":
                for sku in {lights[k]["sku"] for k in keys}:
                    scene_catalog(sku)
                with command_batch():
                    keys = hold(keys)
                    play_scene(keys, body.get("scene"))
                with lock:
                    views = {k: light_view(k, remote=self.public) for k in keys if k in st}
                return self.reply(200, {"ok": True, "lights": views})
            if self.path == "/api/set":
                settings = dict(body.get("settings", {}))
                theme = body.get("theme")
                tile = tile_id(body.get("tile"))
                if "tile" in body and tile is None:
                    raise ValueError("Invalid look tile.")
                with command_batch() as errors:
                    if body.get("toggle") is True:
                        if body.get("light") == "all" or settings or theme is not None:
                            raise ValueError("Toggle one light without other changes.")
                        k = keys[0]
                        if k not in st:
                            raise ValueError("That light was removed. Reload the page.")
                        settings = {"on": not st[k]["on"]}
                    keys = hold(keys)
                    changes = {k: light_settings(k, settings) for k in keys}
                    if theme is not None:
                        if not isinstance(theme, str) or theme not in themes:
                            raise ValueError("That theme no longer exists. Pick a saved theme again.")
                        fields = set(settings) - {"on"}
                        if not fields or fields - {"speed", "amount", "brightness"}:
                            raise ValueError("Only speed, amount and brightness can be auto-saved.")
                        updated = clean(dict(themes[theme], **{f: settings[f] for f in fields}))
                    # The first option explicitly sends again=false. Even a matching look may wake an off light.
                    first_trial = body.get("again") is False
                    for k, p in changes.items():
                        push(k, p, body.get("again") is not True, persist=theme is None,
                             tile=tile if tile else st[k].get("tile") if theme else None,
                             group_tile=first_trial or (tile is not None and len(keys) > 1))
                    if theme is not None:
                        save_theme(theme, updated)
                    response = {"ok": True, "lights": {k: light_view(k, remote=self.public) for k in keys}}
                    if theme is not None:
                        response.update(theme=theme, saved=themes[theme])
                for key, error in errors.items():
                    response["lights"][key].update(error="Light unavailable" if self.public else error, reconnecting=True)
                return self.live_json(response, preview_light)
            if self.path == "/api/undo":
                stop = body.get("stop") is True
                with command_batch():
                    if "ask_undo" in body:
                        entries = chat.get("undo_entries", {})
                        if (not body["ask_undo"] or body["ask_undo"] != chat_view()["ask_undo"] or not entries
                                or any(k not in st or not st[k]["history"] or st[k]["history"][-1] is not entry
                                       for k, entry in entries.items())):
                            raise ValueError("That look has changed. Check the lights before undoing.")
                        keys = list(entries)
                    keys = hold(keys)
                    if "ask_undo" in body:
                        chat["undo_id"] = None
                    for k in keys:
                        light_settings(k, undo_settings(k, stop))
                    for k in keys:
                        undo(k, stop=stop)
                with lock:
                    views = {k: light_view(k, remote=self.public) for k in keys}
                return self.live_json({"ok": True, "lights": views}, preview_light)
            if self.path == "/api/schedule":  # {"light", "add": [timer], "edit": [{"id", ...changes}], "delete": [id]}
                with lock:
                    scheds = {k: dict(schedule[k], timers=list(schedule[k]["timers"])) for k in keys}
                    change_timers(scheds, keys, body.get("add", []), body.get("edit", []), body.get("delete", []))
                    schedule.update(scheds)
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/schedule/use":
                with lock:
                    for k in keys:
                        schedule[k]["use"] = body.get("use") is True
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/reconnect":
                seen = discover()
                names = {k: lights[k]["name"] for k in keys}
                lost = [names[k] for k in keys if k not in seen]
                failed, problems = [], []
                for k in keys:
                    if k in seen:
                        try:
                            reconnect(k)
                        except OSError:
                            failed.append(names[k])
                        except ValueError as e:
                            problems.append(f"{names[k]}: {e}")
                if lost and all(off_network(lights[k]["ip"]) for k in keys if k not in seen):
                    problems.append("This computer isn’t on your lights’ Wi-Fi.")
                elif lost:
                    problems.append(f"Could not find {' and '.join(lost)}. Check each light has power and LAN Control is on in the Govee Home app.")
                if failed:
                    problems.append(f"Could not reach {' and '.join(failed)}. Check this computer is on the same Wi-Fi, then tap Reconnect.")
                if problems:
                    raise ValueError(" ".join(problems))
                return self.reply(200, {"ok": True})
            self.reply(404, {"error": "unknown endpoint"})
        except subprocess.TimeoutExpired:
            self.reply(504, {"error": "Claude took too long. Try again."})
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:  # never leave the phone hanging without an answer
            code = getattr(e, "errno", None)
            if self.public:
                print("Phone request failed:", type(e).__name__)
            else:
                print("Request failed:", type(e).__name__)
            self.reply(500, {"error": LAN_BLOCKED if sys.platform == "darwin" and code == errno.EHOSTUNREACH
                else "Another app is using Govee's LAN port 4002. Close it, then tap Scan again." if code == errno.EADDRINUSE
                else "Can't reach your lights. Check this computer is on the same Wi-Fi, then tap Reconnect." if isinstance(e, OSError)
                else "Something went wrong. Try again, or tap Report a problem at the bottom of the page."})

    def log_message(self, *a):
        pass


class PhoneHandler(H):
    protocol_version = "HTTP/1.1"
    timeout = 8

    def handle_expect_100(self):
        self.close_connection = True
        self.reply(403, {"error": "Send the request without Expect."})
        return False


def supervise(job, interval=0):
    """Restart a long-lived worker after a failed tick or an early return."""
    while True:
        try:
            if interval:
                time.sleep(interval)
            job()
        except Exception as e:
            print(job.__name__, type(e).__name__, "retrying", flush=True)
        if not interval:
            time.sleep(1)


def main():
    global PREVIEWS, phone_tunnel
    PREVIEWS = json.dumps(previews()).encode()
    load()
    if lan_open():
        wake()
    refresh_phone_address()
    if os.name == "nt":  # scheduled tasks start below normal priority; frames then land late and uneven
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x8000)  # ABOVE_NORMAL
    print(f"Govee app: http://localhost:{PORT}" + ("   DRY RUN, lights untouched" if DRY else "") + "   Ctrl+C to stop.")
    jobs = [(streamer,), (schedule_loop,), (ping_loop,), (status_loop,), (update_loop,),
            (refresh_phone_address, 5), (discover, 120), (lambda: reconnect_tick(time.monotonic()), 1),
            (lambda: fade_tick(time.time()), 2)]
    if sys.platform == "darwin":
        jobs.append((watch_sleep,))
    for job in jobs:
        threading.Thread(target=supervise, args=job, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # launchd and systemd stop the app with SIGTERM
    try:
        httpd = Server(("0.0.0.0", PORT), H)
        try:
            # macOS lets another app bind 127.0.0.1 on our port on top of 0.0.0.0 and take every localhost request; holding it ourselves blocks that.
            threading.Thread(target=Server(("127.0.0.1", PORT), H).serve_forever, daemon=True).start()
        except OSError:
            pass  # Linux refuses the second bind and already blocks intruders
        if not DRY:  # A copied state must never take over the owner's relay.
            phone_server = PhoneServer(("127.0.0.1", 0), PhoneHandler)
            phone_tunnel = Tunnel(SAVE.resolve().with_suffix(".phone-tunnel"), phone_server.server_address[1])
            threading.Thread(target=phone_server.serve_forever, daemon=True).start()
            phone_tunnel.configure(phone_enabled)
        if (update.HERE / ".launcher.json").exists():
            # An older launch.py still in memory installs main by itself unless this file exists; launch.py ignores it now.
            (update.HERE / ".auto-update-off").touch()
        httpd.serve_forever()
    finally:
        if phone_tunnel:
            phone_tunnel.close()
        rest()


if __name__ == "__main__":
    main()
