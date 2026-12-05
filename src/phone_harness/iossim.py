"""iOS Simulator backend: the op vocabulary over Appium + XCUITest.

The simulator is not the phone. iPhone Mirroring shows a video stream with no
accessibility tree, so `ios.py` has to recognise glyphs and inject events into
a Mac window. A booted simulator exposes its real accessibility tree, and
XCUITest can drive it without Screen Recording or Accessibility permission.
That is a different transport, so it is a different backend rather than a
switch inside `IPhone`.

    screen.capture  Appium /screenshot, device pixels
    screen.text     Appium /source, the XCUITest tree (source="tree"); a
                    Flutter page exposes its semantics here, so the strings
                    are exact. Vision OCR stays as the pixel fallback.
    input.*         W3C pointer/key actions in points; the backend converts
                    to and from pixels so callers keep one coordinate space.
    apps.launch     `xcrun simctl` resolves a bundle id, then `activate_app`.
    apps.current    `simctl spawn launchctl list`; the source tree's root
                    bundleId is the fallback.
    session.state   booted simulator + reachable Appium server.

Appium is the one dependency that is not part of the OS. It is started on
demand from the binary named by `iossim.appium`, and the XCUITest driver is
required once: `appium driver install xcuitest`.

What a simulator has no concept of appears as absence, not emulation:

  no `nav.back`      iOS has no system Back button, same as the phone.
  no `nav.recents`   no app switcher button in the simulator.
  no `device.wake`   a simulator is always awake; its owner boots it.
"""
import atexit
import base64
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import config
from .transport import Backend

try:                                  # Vision OCR is a macOS-only convenience
    from . import ocr as _vision
    _VISION = True
except Exception:
    _VISION = False

_APPIUM_CANDIDATES = (
    "~/.local/share/appium/node_modules/.bin/appium",
    "~/.npm-global/bin/appium",
)

# W3C key values for the keys that are not a single character.
_KEYS = {
    "return": "\n", "enter": "\n", "tab": "\t", "space": " ",
    "delete": "\u0008", "backspace": "\u0008",
    "escape": "\u001b", "esc": "\u001b",
    "up": "\ue013", "down": "\ue015", "left": "\ue012", "right": "\ue014",
    "home": "\ue011", "end": "\ue010",
}
_MODIFIERS = {
    "cmd": "\ue009", "command": "\ue009",
    "shift": "\ue008", "alt": "\ue00a", "option": "\ue00a",
    "ctrl": "\ue00c", "control": "\ue00c",
}
_ANCHOR_BUNDLE = "com.apple.Preferences"   # always installed, harmless anchor


class IOSSim(Backend):
    name = "ios-simulator"

    def __init__(self, udid=None):
        self.udid = (udid or os.environ.get("PHONE_HARNESS_UDID")
                     or str(config.get("iossim.udid") or "") or None)
        self._session = None
        self._server = None
        self._bounds = None
        self._scale = None
        self._device_name = None

    # --- Appium plumbing -------------------------------------------------

    def _url(self):
        base = str(config.get("iossim.appium_url") or "http://127.0.0.1:4723")
        return base.rstrip("/")

    def _appium_binary(self):
        named = os.environ.get("PHONE_HARNESS_APPIUM") or str(
            config.get("iossim.appium") or "")
        candidates = [named] if named else []
        candidates.append(shutil.which("appium"))
        candidates.extend(os.path.expanduser(p) for p in _APPIUM_CANDIDATES)
        for path in candidates:
            if path and os.path.isfile(path) and os.access(path, os.X_OK):
                return path
        raise RuntimeError(
            "Appium isn't available. Install it with: "
            "npm install --prefix ~/.local/share/appium appium && "
            "~/.local/share/appium/node_modules/.bin/appium driver install "
            "xcuitest — or set PHONE_HARNESS_APPIUM to the binary, then retry.")

    def _server_ready(self):
        try:
            with urllib.request.urlopen(self._url() + "/status", timeout=1.0) as r:
                return json.loads(r.read().decode("utf-8") or "{}")
        except Exception:
            return None

    def _ensure_server(self):
        if self._server_ready() is not None:
            return
        binary = self._appium_binary()
        port = urllib.parse.urlparse(self._url()).port or 4723
        self._server = subprocess.Popen(
            [binary, "--port", str(port), "--log-level", "warn"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        atexit.register(self._stop_server)
        deadline = time.time() + 20.0
        while time.time() < deadline:
            if self._server_ready() is not None:
                return
            if self._server.poll() is not None:
                raise RuntimeError(
                    "Appium exited while starting. Run `appium` by hand to see "
                    "the error, then retry.")
            time.sleep(0.5)
        raise RuntimeError(
            "Appium did not become ready within 20s. Start it with `appium` and "
            "retry, or set iossim.appium_url.")

    def _stop_server(self):
        if self._server is not None and self._server.poll() is None:
            try:
                self._server.terminate()
            except Exception:
                pass

    def _http(self, method, path, body=None, timeout=120):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self._url() + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                payload = json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except Exception:
                raise RuntimeError(f"Appium HTTP {e.code}: {raw[:300]}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"Appium isn't reachable at {self._url()}. Start it with "
                f"`appium`, or set iossim.appium_url: {e.reason}") from e
        value = payload.get("value") if isinstance(payload, dict) else payload
        if isinstance(value, dict) and value.get("error"):
            raise RuntimeError(f"Appium: {value.get('message') or value['error']}")
        return value

    def _sid(self):
        if self._session:
            return self._session
        self._ensure_server()
        udid = self._device()[0]
        bundle = (os.environ.get("PHONE_HARNESS_BUNDLE")
                  or str(config.get("iossim.bundle") or "")
                  or self._running_bundle() or _ANCHOR_BUNDLE)
        caps = {
            "platformName": "iOS",
            "appium:automationName": "XCUITest",
            "appium:udid": udid,
            "appium:bundleId": bundle,
            "appium:noReset": True,
            "appium:newCommandTimeout": 600,
            "appium:wdaLaunchTimeout": 180000,
        }
        value = self._http("POST", "/session",
                           {"capabilities": {"alwaysMatch": caps}},
                           timeout=240)
        self._session = value["sessionId"]
        atexit.register(self._end_session)
        return self._session

    def _end_session(self):
        if not self._session:
            return
        try:
            self._http("DELETE", f"/session/{self._session}", timeout=15)
        except Exception:
            pass
        self._session = None

    # --- simctl ----------------------------------------------------------

    def _simctl(self, *args, timeout=60, check=True):
        cmd = ["xcrun", "simctl"] + list(args)
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except FileNotFoundError as e:
            raise RuntimeError(
                "xcrun isn't available. Install Xcode and run `xcode-select "
                "--install`, then retry.") from e
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"simctl {' '.join(args)} timed out after {timeout}s")
        out = r.stdout.decode("utf-8", errors="replace")
        if check and r.returncode != 0:
            err = r.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(err or f"simctl {' '.join(args)} failed")
        return out

    def _booted(self):
        """[(udid, name)] currently booted, in simctl's order."""
        out = self._simctl("list", "devices", "booted", "--json", check=False)
        start = out.find("{")
        if start < 0:
            return []
        try:
            data = json.loads(out[start:])
        except Exception:
            return []
        found = []
        for devices in (data.get("devices") or {}).values():
            for d in devices or []:
                if d.get("state") == "Booted":
                    found.append((d.get("udid"), d.get("name") or "iOS Simulator"))
        return found

    def _device(self):
        booted = self._booted()
        if not booted:
            raise RuntimeError(
                "No iOS Simulator is booted. Open Simulator (or run `xcrun "
                "simctl boot <udid>`), then retry.")
        if self.udid:
            for udid, name in booted:
                if udid == self.udid:
                    self._device_name = name
                    return udid, name
            raise RuntimeError(
                f"Simulator {self.udid} is not booted. Boot it, or clear "
                "iossim.udid / PHONE_HARNESS_UDID.")
        self.udid, self._device_name = booted[0]
        return booted[0]

    def _running_bundle(self):
        try:
            udid = self._device()[0]
            out = self._simctl("spawn", udid, "launchctl", "list", check=False)
        except Exception:
            return None
        m = re.search(r"UIKitApplication:([^\s\[]+)", out)
        return m.group(1) if m else None

    def _apps_map(self):
        """`simctl listapps` prints the old ASCII property-list syntax, which
        plistlib cannot read; plutil converts it to JSON."""
        udid = self._device()[0]
        out = self._simctl("listapps", udid)
        start = out.find("{")
        if start < 0:
            return {}
        fd, path = tempfile.mkstemp(prefix="phone-iossim-apps-", suffix=".plist")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(out[start:])
            r = subprocess.run(["plutil", "-convert", "json", "-o", "-", path],
                               capture_output=True, timeout=30)
            if r.returncode == 0:
                return json.loads(r.stdout.decode("utf-8") or "{}")
            with open(path, "rb") as f:
                return plistlib.load(f)
        except Exception:
            return {}
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _resolve_bundle(self, name):
        apps = self._apps_map()
        if name in apps:
            return name
        low = name.strip().lower()
        for bundle, meta in apps.items():
            if low in ((meta.get("CFBundleDisplayName") or "").lower(),
                       (meta.get("CFBundleName") or "").lower()):
                return bundle
        for bundle, meta in apps.items():
            label = " ".join(str(meta.get(k) or "") for k in
                             ("CFBundleDisplayName", "CFBundleName")).lower()
            if low and low in label:
                return bundle
        if "." in name:
            return name
        raise RuntimeError(
            f"No installed app matches {name!r}. Pass the bundle id, or check "
            "`xcrun simctl listapps` for the name.")

    # --- screen ----------------------------------------------------------

    def _rect(self):
        return self._http("GET", f"/session/{self._sid()}/window/rect")

    def _screenshot_bytes(self):
        raw = self._http("GET", f"/session/{self._sid()}/screenshot")
        return base64.b64decode(raw)

    def _scale_for(self, pixel_width):
        rect = self._rect()
        points = float(rect.get("width") or 0)
        if points:
            self._scale = pixel_width / points
        return self._scale or 1.0

    def _screen_bounds(self):
        if self._bounds:
            return self._bounds
        _, bounds = self._screen_capture()
        return bounds

    def _screen_require(self):
        self._sid()
        return self._screen_bounds()

    def _screen_capture(self, path=None):
        self._sid()
        data = self._screenshot_bytes()
        if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError("Appium returned no PNG screenshot")
        w, h = struct.unpack(">II", data[16:24])
        self._scale_for(w)
        if path is None:
            fd, path = tempfile.mkstemp(prefix="phone-iossim-", suffix=".png")
            os.close(fd)
        with open(path, "wb") as f:
            f.write(data)
        self._bounds = {"x": 0, "y": 0, "w": w, "h": h,
                        "id": self._device()[0]}
        return str(path), self._bounds

    def _source(self):
        return self._http("GET", f"/session/{self._sid()}/source", timeout=60)

    def _nodes(self):
        """[{text, desc, id, class, clickable, x, y, w, h}] from the tree.

        Appium reports points; the vocabulary is pixels, so every box is
        multiplied by the screenshot/rect scale. x and y are centres, like
        the other backends.
        """
        xml = self._source()
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as e:
            raise RuntimeError(f"Appium returned an unreadable tree: {e}") from e
        scale = self._scale or self._scale_for(self._bounds["w"] if self._bounds else 0)
        out, seen = [], set()

        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        for el in root.iter():
            a = el.attrib
            text = (a.get("label") or a.get("name") or "").strip()
            if not text:
                continue
            w, h = num(a.get("width")), num(a.get("height"))
            if w <= 0 or h <= 0:
                continue
            x = (num(a.get("x")) + w / 2) * scale
            y = (num(a.get("y")) + h / 2) * scale
            key = (text, round(x), round(y), round(w * scale), round(h * scale))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "text": text,
                "desc": (a.get("value") or "").strip(),
                "id": a.get("name") or "",
                "class": a.get("type") or "",
                "clickable": a.get("enabled") == "true",
                "scrollable": False,
                "x": int(x), "y": int(y),
                "w": int(w * scale), "h": int(h * scale),
                "bundleName": a.get("bundleId") or "",
            })
        return out

    def _screen_text(self, min_confidence=0.3):
        rows = [{"text": n["text"] or n["desc"], "confidence": 1.0,
                 "source": "tree", "x": n["x"], "y": n["y"],
                 "w": n["w"], "h": n["h"]}
                for n in self._nodes() if (n["text"] or n["desc"])]
        if rows:
            return rows
        return self._pixel_text(min_confidence)

    def _pixel_text(self, min_confidence=0.3):
        if not _VISION:
            raise RuntimeError(
                "pixel OCR needs macOS Vision; the Appium tree is empty here.")
        path, bounds = self._screen_capture()
        try:
            rows = _vision.recognize(path, bounds)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return [{**r, "source": "pixels"} for r in rows
                if r["confidence"] >= min_confidence]

    def _screen_text_pixels(self, min_confidence=0.3):
        return self._pixel_text(min_confidence)

    # --- input -----------------------------------------------------------

    def _points(self, x, y):
        if self._scale is None:
            self._screen_capture()
        s = self._scale or 1.0
        return round(x / s), round(y / s)

    def _actions(self, actions):
        self._http("POST", f"/session/{self._sid()}/actions",
                   {"actions": actions}, timeout=60)

    @staticmethod
    def _pointer(steps):
        return {"type": "pointer", "id": "finger",
                "parameters": {"pointerType": "touch"},
                "actions": steps}

    def _input_tap(self, x, y):
        px, py = self._points(x, y)
        self._actions([self._pointer([
            {"type": "pointerMove", "duration": 0, "origin": "viewport",
             "x": px, "y": py},
            {"type": "pointerDown", "button": 0},
            {"type": "pause", "duration": 0},
            {"type": "pointerUp", "button": 0},
        ])])

    def _input_press(self, x, y, duration=0.8):
        px, py = self._points(x, y)
        self._actions([self._pointer([
            {"type": "pointerMove", "duration": 0, "origin": "viewport",
             "x": px, "y": py},
            {"type": "pointerDown", "button": 0},
            {"type": "pause", "duration": int(duration * 1000)},
            {"type": "pointerUp", "button": 0},
        ])])

    def _input_drag(self, x1, y1, x2, y2, duration=0.35, steps=14):
        sx, sy = self._points(x1, y1)
        ex, ey = self._points(x2, y2)
        steps = max(1, int(steps))
        slice_ms = max(1, int(duration * 1000 / steps))
        acts = [
            {"type": "pointerMove", "duration": 0, "origin": "viewport",
             "x": sx, "y": sy},
            {"type": "pointerDown", "button": 0},
            {"type": "pause", "duration": 0},
        ]
        for i in range(1, steps + 1):
            acts.append({"type": "pointerMove", "duration": slice_ms,
                         "origin": "viewport",
                         "x": round(sx + (ex - sx) * i / steps),
                         "y": round(sy + (ey - sy) * i / steps)})
        acts.append({"type": "pointerUp", "button": 0})
        self._actions([self._pointer(acts)])

    def _input_scroll(self, x, y, dy, dx=0, steps=6):
        """A finger drag standing in for a wheel, in content space: +dy
        reveals what is above, so the finger travels +dy pixels down."""
        b = self._screen_bounds() or {}
        w, h = b.get("w", 0), b.get("h", 0)
        x1, y1, x2, y2 = x - dx / 2, y - dy / 2, x + dx / 2, y + dy / 2
        if w and h:
            keep = lambda v, size: min(max(v, size * 0.06), size * 0.94)
            x1, x2, y1, y2 = keep(x1, w), keep(x2, w), keep(y1, h), keep(y2, h)
        self._input_drag(x1, y1, x2, y2, duration=0.35, steps=steps)

    def _input_keys(self, combo):
        parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
        if not parts:
            return
        mods, key = parts[:-1], parts[-1]
        value = _KEYS.get(key, key)
        if len(value) != 1:
            raise RuntimeError(f"iOS Simulator has no key named {key!r}")
        acts = []
        for m in mods:
            if m not in _MODIFIERS:
                raise RuntimeError(f"iOS Simulator has no modifier {m!r}")
            acts.append({"type": "keyDown", "value": _MODIFIERS[m]})
        acts.append({"type": "keyDown", "value": value})
        acts.append({"type": "keyUp", "value": value})
        for m in reversed(mods):
            acts.append({"type": "keyUp", "value": _MODIFIERS[m]})
        self._actions([{"type": "key", "id": "keyboard", "actions": acts}])

    def _input_text(self, s, delay=0.03, keystrokes=False):
        self._sid()
        try:
            self._http("POST", f"/session/{self._sid()}/execute/sync",
                       {"script": "mobile: type", "args": [{"text": s}]},
                       timeout=60)
        except RuntimeError:
            # No focused field, or an older driver: fall back to key events.
            acts = [{"type": "keyDown", "value": ch} for ch in s]
            acts += [{"type": "keyUp", "value": ch} for ch in reversed(s)]
            self._actions([{"type": "key", "id": "keyboard", "actions": acts}])

    # --- navigation ------------------------------------------------------

    def _nav_home(self):
        self._http("POST", f"/session/{self._sid()}/appium/device/press_button",
                   {"name": "home"}, timeout=30)
        time.sleep(0.8)

    # No _nav_back: iOS has no system Back button.
    # No _nav_recents: a simulator has no app switcher button.

    def _apps_launch(self, name):
        bundle = self._resolve_bundle(name)
        self._http("POST", f"/session/{self._sid()}/appium/device/activate_app",
                   {"bundleId": bundle}, timeout=60)
        return bundle

    def _apps_current(self):
        """The tree's root is the app Appium is attached to. `launchctl list`
        also names background apps (Family showed up before the foreground
        one), so it is only the fallback."""
        try:
            root = ET.fromstring(self._source())
            for el in root.iter():
                bundle = el.attrib.get("bundleId")
                if bundle:
                    return bundle
        except Exception:
            pass
        return self._running_bundle()

    def _apps_list(self, include_system=False):
        apps = self._apps_map()
        if include_system:
            return sorted(apps)
        return sorted(b for b in apps if not b.startswith("com.apple."))

    def _url_open(self, url):
        self._simctl("openurl", self._device()[0], url)
        return "com.apple.mobilesafari"

    # --- session ---------------------------------------------------------

    def _session_state(self):
        try:
            if not self._booted():
                return "no-device"
        except RuntimeError:
            return "no-xcode"
        if self._server_ready() is None:
            return "no-appium"
        return "ready"

    def _session_detail(self):
        state = self._session_state()
        if state == "no-device":
            return "no booted iOS Simulator"
        if state == "no-appium":
            return f"Appium is not running at {self._url()}"
        if state == "no-xcode":
            return "xcrun is not available"
        try:
            udid, name = self._device()
            return f"{name} ({udid}), Appium at {self._url()}"
        except RuntimeError as e:
            return str(e)

    def _session_require(self):
        state = self._session_state()
        if state == "no-xcode":
            raise RuntimeError(
                "xcrun isn't available. Install Xcode, then retry.")
        if state == "no-device":
            raise RuntimeError(
                "No iOS Simulator is booted. Open Simulator.app or run "
                "`xcrun simctl boot <udid>`, then retry.")
        if state == "no-appium":
            self._ensure_server()
        self._sid()
        return self._screen_bounds()

    def _session_refocus(self):
        try:
            udid, _ = self._device()
            subprocess.Popen(["open", "-a", "Simulator", "--args",
                              "-CurrentDeviceUDID", udid],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except Exception:
            pass

    # --- interruption ----------------------------------------------------

    def _focus_probe(self):
        return (True,)

    def _focus_diff(self, before, after):
        return {"raised": False, "stole_focus": False}

    # --- tree / raw ------------------------------------------------------

    def _tree(self):
        return self._nodes()

    def _raw(self, cmd, binary=False, timeout=60):
        return self._simctl("spawn", self._device()[0], "/bin/sh", "-c", cmd,
                            timeout=timeout)
