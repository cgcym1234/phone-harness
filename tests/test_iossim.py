"""iOS Simulator backend behaviour that needs no simulator: parsing and actions."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from phone_harness.iossim import IOSSim  # noqa: E402


SOURCE = """<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT>
  <XCUIElementTypeApplication type="XCUIElementTypeApplication" name="词趣星球"
      label="词趣星球" enabled="true" x="0" y="0" width="402" height="874"
      bundleId="dev.ych.vocabApp">
    <XCUIElementTypeWindow x="0" y="0" width="402" height="874">
      <XCUIElementTypeStaticText type="XCUIElementTypeStaticText"
          label="新单词&#10;未完成 3 个" enabled="true"
          x="16" y="280" width="370" height="68"/>
      <XCUIElementTypeStaticText type="XCUIElementTypeStaticText"
          label="开始学习" enabled="true"
          x="40" y="700" width="322" height="48"/>
      <XCUIElementTypeOther type="XCUIElementTypeOther"
          x="0" y="0" width="0" height="0"/>
    </XCUIElementTypeWindow>
  </XCUIElementTypeApplication>
</AppiumAUT>
"""


class Fake(IOSSim):
    """An IOSSim with Appium replaced by a list of requests."""

    def __init__(self, apps=None):
        super().__init__(udid="SIM")
        self.calls = []
        self._scale = 3.0
        self._bounds = {"x": 0, "y": 0, "w": 1206, "h": 2622, "id": "SIM"}
        self.apps = apps or {}

    def _sid(self):
        return "SESSION"

    def _http(self, method, path, body=None, timeout=120):
        self.calls.append((method, path, body))
        if path.endswith("/window/rect"):
            return {"x": 0, "y": 0, "width": 402, "height": 874}
        if path.endswith("/source"):
            return SOURCE
        return None

    def _apps_map(self):
        return self.apps


class Tree(unittest.TestCase):
    def test_boxes_are_scaled_from_points_and_use_centres(self):
        rows = Fake()._screen_text()
        first = rows[1]                       # index 0 is the application label
        self.assertEqual(first["text"], "新单词\n未完成 3 个")
        self.assertEqual(first["source"], "tree")
        self.assertEqual(first["confidence"], 1.0)
        # (16 + 370/2) * 3 = 603, (280 + 68/2) * 3 = 942
        self.assertEqual((first["x"], first["y"]), (603, 942))
        self.assertEqual((first["w"], first["h"]), (1110, 204))

    def test_zero_size_nodes_are_left_out(self):
        self.assertEqual(len(Fake()._tree()), 3)

    def test_app_current_uses_the_nested_application_node(self):
        self.assertEqual(Fake()._apps_current(), "dev.ych.vocabApp")


class Input(unittest.TestCase):
    def test_tap_converts_pixels_to_points(self):
        sim = Fake()
        sim._input_tap(600, 900)
        body = sim.calls[-1][2]
        steps = body["actions"][0]["actions"]
        self.assertEqual((steps[0]["x"], steps[0]["y"]), (200, 300))
        self.assertEqual(steps[1]["type"], "pointerDown")

    def test_drag_interpolates_and_lifts(self):
        sim = Fake()
        sim._input_drag(0, 0, 300, 900, duration=0.3, steps=3)
        steps = sim.calls[-1][2]["actions"][0]["actions"]
        self.assertEqual(steps[-1]["type"], "pointerUp")
        moves = [s for s in steps if s["type"] == "pointerMove"]
        self.assertEqual(len(moves), 4)       # start + 3 steps
        self.assertEqual((moves[-1]["x"], moves[-1]["y"]), (100, 300))

    def test_command_key_is_a_modifier(self):
        sim = Fake()
        sim._input_keys("cmd+a")
        values = [s["value"] for s in sim.calls[-1][2]["actions"][0]["actions"]]
        self.assertEqual(values[0], "\ue009")
        self.assertIn("a", values)


class Apps(unittest.TestCase):
    def test_launch_resolves_a_display_name_and_activates(self):
        sim = Fake(apps={
            "dev.ych.vocabApp": {"CFBundleDisplayName": "词趣星球",
                                 "CFBundleName": "vocab_app"},
            "com.apple.Preferences": {"CFBundleDisplayName": "设置"},
        })
        self.assertEqual(sim.send("apps.launch", name="词趣星球"),
                         "dev.ych.vocabApp")
        method, path, body = sim.calls[-1]
        self.assertEqual(method, "POST")
        self.assertTrue(path.endswith("/activate_app"))
        self.assertEqual(body, {"bundleId": "dev.ych.vocabApp"})

    def test_launch_accepts_a_bundle_id_as_is(self):
        sim = Fake(apps={"dev.ych.vocabApp": {"CFBundleName": "x"}})
        self.assertEqual(sim.send("apps.launch", name="dev.ych.vocabApp"),
                         "dev.ych.vocabApp")

    def test_list_hides_system_apps_by_default(self):
        sim = Fake(apps={"dev.a": {}, "com.apple.Preferences": {}})
        self.assertEqual(sim.send("apps.list"), ["dev.a"])


if __name__ == "__main__":
    unittest.main()
