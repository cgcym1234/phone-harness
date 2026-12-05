"""HarmonyOS backend behaviour that needs no device: commands and parsing."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from phone_harness.ohos import Ohos  # noqa: E402


LAYOUT = {
    "attributes": {
        "type": "root", "bounds": "[0,0][1280,2832]", "visible": "true",
        "bundleName": "com.ych.vocab_app", "abilityName": "EntryAbility",
        "clickable": "false", "text": "",
    },
    "children": [
        {"attributes": {"type": "Text", "text": "Learn",
                        "bounds": "[56,794][1224,864]", "visible": "true",
                        "clickable": "false", "scrollable": "false"}},
        {"attributes": {"type": "Button", "text": "", "description": "设置",
                        "bounds": "[0,2600][320,2832]", "visible": "true",
                        "clickable": "true", "scrollable": "false"}},
        {"attributes": {"type": "Text", "text": "hidden",
                        "bounds": "[0,0][10,10]", "visible": "false"}},
    ],
}


class Recorded(Ohos):
    """An Ohos whose hdc is a list."""

    def __init__(self, layout=None, targets=("127.0.0.1:5555",)):
        super().__init__()
        self.sent = []
        self.layout = layout or LAYOUT
        self.targets = list(targets)

    def _hdc_binary(self):
        return "/fake/hdc"

    def _connected(self):
        return list(self.targets)

    def _screen_bounds(self):
        return {"x": 0, "y": 0, "w": 1280, "h": 2832, "id": "fake"}

    def _screen_require(self):
        return self._screen_bounds()

    def _dump_layout(self):
        return self.layout

    def _hdc(self, *args, binary=False, timeout=60, check=True):
        if tuple(args[:2]) == ("list", "targets"):
            return "\n".join(f"{t}\tTCP\tConnected" for t in self.targets)
        raise AssertionError(args)

    def _sh(self, cmd, timeout=60):
        self.sent.append(cmd)
        if cmd.startswith("bm dump -a"):
            return "com.android.settings\ncom.ych.vocab_app"
        if cmd.startswith("bm dump -n"):
            return '{"abilities":[{"name":"EntryAbility","srcEntrance":"./x.ets"}]}'
        if cmd.startswith("aa start"):
            return "start ability successfully."
        return "No Error"


class Tree(unittest.TestCase):
    def test_boxes_come_from_the_tree_with_exact_centres(self):
        rows = Recorded()._screen_text()
        self.assertEqual([r["text"] for r in rows], ["Learn", "设置"])
        self.assertEqual([r["source"] for r in rows], ["tree", "tree"])
        self.assertEqual((rows[0]["x"], rows[0]["y"]), (640, 829))
        self.assertEqual((rows[1]["w"], rows[1]["h"]), (320, 232))

    def test_invisible_nodes_are_left_out(self):
        texts = [n["text"] for n in Recorded()._tree()]
        self.assertNotIn("hidden", texts)

    def test_the_foreground_app_is_the_layout_root_bundle(self):
        self.assertEqual(Recorded()._apps_current(), "com.ych.vocab_app")


class Input(unittest.TestCase):
    def test_a_tap_is_one_uiinput_click(self):
        phone = Recorded()
        phone._input_tap(400.7, 468.2)
        self.assertEqual(phone.sent, ["uitest uiInput click 400 468"])

    def test_a_press_is_a_long_click(self):
        phone = Recorded()
        phone._input_press(10, 20, duration=1.2)
        self.assertEqual(phone.sent, ["uitest uiInput longClick 10 20"])

    def test_scroll_moves_the_finger_against_the_content(self):
        phone = Recorded()
        phone._input_scroll(640, 1400, dy=-600)
        self.assertEqual(phone.sent[-1], "uitest uiInput swipe 640 1700 640 1100 200")

    def test_text_splits_newlines_and_backspaces(self):
        phone = Recorded()
        phone._input_text("hi 你好\nnext\b!")
        self.assertEqual(phone.sent[0], "uitest uiInput text 'hi 你好'")
        self.assertEqual(phone.sent[1], "uitest uiInput keyEvent 2054")
        self.assertIn("next", phone.sent[2])
        self.assertEqual(phone.sent[3], "uitest uiInput keyEvent 2055")
        self.assertIn("!", phone.sent[4])

    def test_named_keys_and_a_refusal_for_chords(self):
        phone = Recorded()
        phone._input_keys("home")
        self.assertEqual(phone.sent, ["uitest uiInput keyEvent Home"])
        with self.assertRaises(Exception):
            phone._input_keys("cmd+1")


class Apps(unittest.TestCase):
    def test_a_fuzzy_name_becomes_bundle_and_main_ability(self):
        phone = Recorded()
        self.assertEqual(phone._apps_launch("vocab"), "com.ych.vocab_app")
        self.assertEqual(phone.sent[-1],
                         "aa start -b com.ych.vocab_app -a EntryAbility")

    def test_an_unknown_name_says_to_pass_a_bundle(self):
        with self.assertRaises(RuntimeError) as cm:
            Recorded()._apps_launch("nope")
        self.assertIn("bundle name", str(cm.exception))


class Session(unittest.TestCase):
    def test_no_targets_is_no_device(self):
        self.assertEqual(Recorded(targets=())._session_state(), "no-device")

    def test_a_listed_target_is_ready(self):
        self.assertEqual(Recorded()._session_state(), "ready")


if __name__ == "__main__":
    unittest.main()
