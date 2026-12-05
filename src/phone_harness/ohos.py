"""HarmonyOS backend: the op vocabulary over hdc.

Eyes and hands are hdc's own test surface, not a private protocol:

    screen.capture  snapshot_display -f <path>.jpeg, pulled with `hdc file recv`
    screen.text     `uitest dumpLayout`, whose tree carries exact strings and
                    bounds (source="tree"), the same role uiautomator plays on
                    Android. Flutter apps expose their semantics here, so a
                    self-drawn page is readable without OCR.
    input.*         `uitest uiInput click/longClick/swipe/text/keyEvent`
    apps.launch     `aa start -b <bundle> -a <ability>`
    apps.current    the root node of a layout dump carries bundleName /
                    abilityName, so the foreground app needs no second command.

What the platform does not expose appears as absence, not emulation:

  no `nav.recents`   uiInput only injects Back, Home and Power.
  no `device.wake`   a phone on the desk is unlocked by its owner.
  no chords          `input.keys` takes one key, like adb.

`uitest` talks to the system accessibility service (AAMS), so a second client
such as DevEco Testing's UIViewer holding it makes dumpLayout fail. That error
is surfaced as text rather than retried: the user has to close the other tool.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from . import config
from .transport import Backend, Unsupported

try:                                  # Vision OCR is a macOS-only convenience
    from . import ocr as _vision
    _VISION = True
except Exception:
    _VISION = False

_DEFAULT_HDC_PATHS = (
    "/Applications/DevEco-Studio.app/Contents/sdk/default/openharmony/toolchains/hdc",
    "~/command-line-tools/sdk/default/openharmony/toolchains/hdc",
    "~/command-line-tools/sdk/default/openharmony/toolchains/hdc.exe",
)

# OpenHarmony key codes uiInput accepts as numbers; named keys are accepted
# directly (Back, Home, Power).
_KEYS = {
    "enter": 2054, "return": 2054, "tab": 2049, "space": 2050,
    "delete": 2055, "backspace": 2055, "del": 2055,
    "escape": 2070, "esc": 2070,
}
_NAMED_KEYS = {"back": "Back", "home": "Home", "power": "Power"}

_REMOTE_SHOT = "/data/local/tmp/phone-harness.jpeg"
_REMOTE_LAYOUT = "/data/local/tmp/phone-harness-layout.json"

_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


class Ohos(Backend):
    name = "harmonyos"

    def __init__(self, serial=None):
        self.serial = serial or os.environ.get("PHONE_HARNESS_SERIAL") or None
        self._hdc_path = None

    # --- hdc plumbing ----------------------------------------------------

    def _hdc_binary(self):
        if self._hdc_path:
            return self._hdc_path
        candidate = os.environ.get("PHONE_HARNESS_HDC") or str(config.get("ohos.hdc") or "hdc")
        found = shutil.which(candidate)
        if not found:
            for path in _DEFAULT_HDC_PATHS:
                expanded = os.path.expanduser(path)
                if os.path.isfile(expanded):
                    found = expanded
                    break
        if not found:
            raise RuntimeError(
                "hdc isn't available. Install the HarmonyOS Command Line Tools "
                "(or DevEco Studio), put hdc on PATH, or set PHONE_HARNESS_HDC "
                "to the binary, then retry.")
        self._hdc_path = found
        return found

    def _hdc(self, *args, binary=False, timeout=60, check=True):
        cmd = [self._hdc_binary()]
        if self.serial:
            cmd += ["-t", self.serial]
        cmd += list(args)
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except FileNotFoundError as e:
            raise RuntimeError(f"hdc could not be started: {e}") from e
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"hdc {' '.join(args)} timed out after {timeout}s")
        out = r.stdout if binary else r.stdout.decode("utf-8", errors="replace")
        if check:
            text = "" if binary else out.strip()
            err = r.stderr.decode("utf-8", errors="replace").strip()
            if r.returncode != 0 or text.lower().startswith("error:") or "[fail]" in text.lower():
                raise RuntimeError(text or err or f"hdc {' '.join(args)} failed")
        return out

    def _sh(self, cmd, timeout=60):
        return self._hdc("shell", cmd, timeout=timeout)

    # --- device discovery ------------------------------------------------

    def _connected(self):
        """Serials hdc reports as Connected, newest first."""
        try:
            out = self._hdc("list", "targets", "-v", check=False)
        except RuntimeError:
            return []
        ids = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2].lower() == "connected":
                ids.append(parts[0])
            elif len(parts) == 1 and parts[0] not in ("", "[Empty]"):
                ids.append(parts[0])          # older hdc: a bare serial per line
        return ids

    def _resolve(self):
        ids = self._connected()
        if self.serial:
            return self.serial if self.serial in ids else None
        return ids[0] if ids else None

    # --- screen ----------------------------------------------------------

    def _screen_bounds(self):
        if self._resolve() is None:
            return None
        out = ""
        try:
            out = self._sh("hidumper -s RenderService -a screen")
        except RuntimeError:
            pass
        m = re.search(r"render resolution=(\d+)x(\d+)", out)
        if not m:
            m = re.search(r"activeMode:\s*(\d+)x(\d+)", out)
        if m:
            return {"x": 0, "y": 0, "w": int(m.group(1)), "h": int(m.group(2)),
                    "id": self._resolve() or self.serial}
        nodes = self._nodes()
        if nodes:
            root = nodes[0]
            return {"x": 0, "y": 0, "w": root["w"], "h": root["h"],
                    "id": self._resolve() or self.serial}
        return None

    def _screen_require(self):
        b = self._screen_bounds()
        return b if b is not None else self._session_require()

    def _screen_capture(self, path=None):
        bounds = self._screen_require()
        self._sh(f"snapshot_display -f {_REMOTE_SHOT}", timeout=30)
        if path is None:
            fd, path = tempfile.mkstemp(prefix="phone-ohos-", suffix=".jpeg")
            os.close(fd)
        self._hdc("file", "recv", _REMOTE_SHOT, str(path), timeout=30)
        if not os.path.exists(path) or os.path.getsize(path) < 1000:
            raise RuntimeError("snapshot_display produced no image; is the screen on?")
        return str(path), bounds

    def _dump_layout(self):
        try:
            self._sh(f"uitest dumpLayout -p {_REMOTE_LAYOUT}", timeout=30)
        except RuntimeError as e:
            raise RuntimeError(
                "uitest dumpLayout failed. Another accessibility client may hold "
                f"the service (close DevEco Testing / UIViewer), then retry: {e}")
        fd, local = tempfile.mkstemp(prefix="phone-ohos-layout-", suffix=".json")
        os.close(fd)
        try:
            self._hdc("file", "recv", _REMOTE_LAYOUT, local, timeout=30)
            with open(local, encoding="utf-8") as f:
                return json.load(f)
        finally:
            try:
                os.unlink(local)
            except OSError:
                pass

    def _nodes(self):
        """[{text, desc, id, class, clickable, x, y, w, h}] from dumpLayout."""
        root = self._dump_layout()
        out = []

        def walk(node):
            if not isinstance(node, dict):
                return
            a = node.get("attributes") or {}
            if str(a.get("visible", "true")).lower() != "false":
                m = _BOUNDS.match(str(a.get("bounds") or ""))
                if m:
                    x1, y1, x2, y2 = map(int, m.groups())
                    out.append({
                        "text": a.get("text") or "",
                        "desc": a.get("description") or "",
                        "id": a.get("accessibilityId") or a.get("id") or "",
                        "class": a.get("type") or "",
                        "clickable": str(a.get("clickable")).lower() == "true",
                        "scrollable": str(a.get("scrollable")).lower() == "true",
                        "x": (x1 + x2) // 2, "y": (y1 + y2) // 2,
                        "w": x2 - x1, "h": y2 - y1,
                        "bundleName": a.get("bundleName") or "",
                        "abilityName": a.get("abilityName") or "",
                    })
            for child in node.get("children") or []:
                walk(child)

        walk(root)
        return out

    def _screen_text(self, min_confidence=0.3):
        out = []
        for n in self._nodes():
            s = n["text"] or n["desc"]
            if s:
                out.append({"text": s, "confidence": 1.0, "source": "tree",
                            "x": n["x"], "y": n["y"], "w": n["w"], "h": n["h"]})
        return out

    def _pixel_text(self, min_confidence=0.3):
        if not _VISION:
            raise Unsupported(
                "pixel OCR needs macOS Vision; on this OS read the tree, or "
                "install an OCR engine and set PHONE_HARNESS_PLATFORM=ohos")
        path, bounds = self._screen_capture()
        try:
            rows = _vision.recognize(path, {"x": 0, "y": 0,
                                            "w": bounds["w"], "h": bounds["h"]})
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

    def _input_tap(self, x, y):
        self._sh(f"uitest uiInput click {int(x)} {int(y)}")

    def _input_press(self, x, y, duration=0.8):
        self._sh(f"uitest uiInput longClick {int(x)} {int(y)}")

    def _input_drag(self, x1, y1, x2, y2, duration=0.35, steps=14):
        distance = max(abs(x2 - x1), abs(y2 - y1))
        velocity = int(max(200, min(40000, distance / max(duration, 0.05))))
        self._sh(f"uitest uiInput swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {velocity}")

    def _input_scroll(self, x, y, dy, dx=0, steps=6):
        """A finger drag standing in for a wheel, in content space: +dy reveals
        what is above, so the finger travels +dy pixels down.

        `swipe` lifts while moving, so a fast velocity would fling. 600 is
        uiInput's default and coasts far enough to skip rows, so this goes
        slower: one swipe, velocity 200, which lands a screen at a time.
        """
        b = self._screen_bounds() or {}
        w, h = b.get("w", 0), b.get("h", 0)
        x1, y1, x2, y2 = x - dx / 2, y - dy / 2, x + dx / 2, y + dy / 2
        if w and h:
            keep = lambda v, size: min(max(v, size * 0.06), size * 0.94)
            x1, x2, y1, y2 = keep(x1, w), keep(x2, w), keep(y1, h), keep(y2, h)
        self._sh(f"uitest uiInput swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} 200")

    def _key_name(self, key):
        if key in _NAMED_KEYS:
            return _NAMED_KEYS[key]
        if key in _KEYS:
            return str(_KEYS[key])
        raise Unsupported(f"harmonyos has no key named {key!r}")

    def _input_keys(self, combo):
        parts = [p.strip().lower() for p in combo.split("+")]
        if len(parts) > 1:
            raise Unsupported(f"harmonyos cannot press chords ({combo!r}); "
                              "uiInput keyEvent takes one key")
        self._sh(f"uitest uiInput keyEvent {self._key_name(parts[0])}")

    def _input_text(self, s, delay=0.03, keystrokes=False):
        for i, line in enumerate(s.split("\n")):
            if i:
                self._sh(f"uitest uiInput keyEvent {_KEYS['enter']}")
            for j, chunk in enumerate(line.split("\b")):
                if j:
                    self._sh(f"uitest uiInput keyEvent {_KEYS['backspace']}")
                if chunk:
                    self._sh("uitest uiInput text " + shlex.quote(chunk))

    # --- navigation ------------------------------------------------------

    def _nav_home(self):
        self._sh(f"uitest uiInput keyEvent {_NAMED_KEYS['home']}")
        time.sleep(0.5)

    def _nav_back(self):
        self._sh(f"uitest uiInput keyEvent {_NAMED_KEYS['back']}")
        time.sleep(0.3)

    # No _nav_recents: uiInput injects Back, Home and Power only.

    # --- apps ------------------------------------------------------------

    def _apps_launch(self, name):
        bundles = self._apps_list(include_system=True)
        want = re.sub(r"[^a-z0-9]+", "", name.lower())
        bundle = name if name in bundles else next(
            (b for b in bundles if want and want == re.sub(r"[^a-z0-9]+", "", b.lower())),
            None)
        if bundle is None:
            hits = [b for b in bundles if want and want in b.lower().replace(".", "")]
            bundle = sorted(hits, key=len)[0] if hits else None
        if bundle is None:
            raise RuntimeError(
                f"no installed app matches {name!r}; pass the bundle name "
                f"(for example com.ych.vocab_app)")
        ability = self._main_ability(bundle)
        out = self._sh(f"aa start -b {bundle} -a {ability}")
        if "success" not in out.lower():
            raise RuntimeError(f"aa start failed for {bundle}/{ability}: {out.strip()}")
        return bundle

    def _main_ability(self, bundle):
        """The first ability a bundle declares, from `bm dump -n`."""
        out = self._sh(f"bm dump -n {bundle}")
        start = out.find('"abilities"')
        if start >= 0:
            m = re.search(r'"name"\s*:\s*"([^"]+)"', out[start:])
            if m:
                return m.group(1)
        return "EntryAbility"

    def _apps_current(self):
        for node in self._nodes():
            if node["bundleName"]:
                return node["bundleName"]
        return None

    def _apps_list(self, include_system=False):
        try:
            out = self._sh("bm dump -a")
        except RuntimeError:
            return []
        return sorted(line.strip() for line in out.splitlines()
                      if line.strip() and not line.startswith("["))

    # --- session ---------------------------------------------------------

    def _session_state(self):
        """'ready' | 'offline' | 'no-device' | 'no-hdc'."""
        if self._resolve() is not None:
            return "ready"
        try:
            ids = self._connected()
            if ids:
                return "offline"
            out = self._hdc("list", "targets", check=False)
            if "empty" in out.lower() or not out.strip():
                return "no-device"
            return "no-device"
        except RuntimeError as e:
            if "isn't available" in str(e):
                return "no-hdc"
            raise

    def _session_detail(self):
        try:
            return self._hdc("list", "targets", "-v", check=False).strip()
        except Exception as e:
            return str(e)

    def _session_require(self):
        state = self._session_state()
        if state == "ready":
            b = self._screen_bounds()
            if b is not None:
                return b
            raise RuntimeError("a HarmonyOS device is attached but its screen "
                               "size could not be read; is it still booting?")
        if state == "no-hdc":
            raise RuntimeError(
                "hdc isn't available. Install HarmonyOS Command Line Tools (or "
                "DevEco Studio), put hdc on PATH, or set PHONE_HARNESS_HDC to "
                "the binary, then retry.")
        if state == "offline":
            raise RuntimeError(
                "hdc sees the HarmonyOS device but it is offline. Reconnect the "
                "USB cable (or restart the emulator), then retry.")
        raise RuntimeError(
            "No HarmonyOS device is reachable. Turn on Developer options > USB "
            "debugging (or start an emulator), connect it, confirm `hdc list "
            "targets` shows it, then retry.")

    def _session_refocus(self):
        return None                  # hdc needs nothing in front

    def _focus_probe(self):
        return (True,)

    def _focus_diff(self, before, after):
        return {"raised": False, "stole_focus": False}

    # --- tree / raw ------------------------------------------------------

    def _tree(self):
        return self._nodes()

    def _raw(self, cmd, binary=False, timeout=60):
        self._screen_require()
        return self._hdc("shell", cmd, binary=binary, timeout=timeout)
