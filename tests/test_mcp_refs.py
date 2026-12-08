"""Element ref behaviour that needs no device."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from phone_harness.refs import ElementStore, StaleRef, UnknownRef  # noqa: E402


def node(type_, text="", desc="", clickable=False, bounds=(0, 0, 100, 40),
         bundle="", ident=""):
    x1, y1, x2, y2 = bounds
    return {
        "class": type_, "text": text, "desc": desc, "id": ident,
        "clickable": clickable, "scrollable": False,
        "x": (x1 + x2) // 2, "y": (y1 + y2) // 2, "w": x2 - x1, "h": y2 - y1,
        "bundleName": bundle,
    }


class FakeBackend:
    """A backend whose tree is a list of dumps, one per call."""

    name = "fake"

    def __init__(self, *layouts):
        # One layout per dump; a bare node is a one-element layout.
        self.layouts = [[l] if isinstance(l, dict) else list(l) for l in layouts]
        self.last = None
        self.dumps = 0

    def send(self, op, **kw):
        assert op == "tree", op
        self.dumps += 1
        if self.layouts:
            self.last = self.layouts.pop(0)
        return self.last


class Clock:
    """Monotonic time that only moves when the test says so."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Snapshot(unittest.TestCase):
    def test_refs_are_handed_out_in_document_order(self):
        store = ElementStore(FakeBackend(
            [node("Text", bundle="app.a", text="标题"),
             node("Button", text="开始", clickable=True)]))
        rows = store.snapshot()
        self.assertEqual([r.ref for r in rows], ["E1", "E2"])
        self.assertEqual(rows[0].label, "标题")
        self.assertEqual(store.foreground(), "app.a")

    def test_plain_containers_are_filtered_out(self):
        store = ElementStore(FakeBackend(
            [node("Column"), node("Text", text="可见")]))
        self.assertEqual([r.ref for r in store.snapshot()], ["E1"])

    def test_filter_matches_text_and_description(self):
        store = ElementStore(FakeBackend(
            [node("Button", text="开始学习", clickable=True),
             node("Button", desc="设置", clickable=True)]))
        rows = store.snapshot(text_filter="学习")
        self.assertEqual([r.label for r in rows], ["开始学习"])
        rows = store.snapshot(text_filter="设置")
        self.assertEqual([r.label for r in rows], ["设置"])

    def test_the_list_is_capped(self):
        store = ElementStore(FakeBackend([node("Button", text=str(i), clickable=True)
                                          for i in range(200)]))
        self.assertEqual(len(store.snapshot()), 80)


class Resolve(unittest.TestCase):
    def test_a_fresh_ref_answers_without_redumping(self):
        backend = FakeBackend([node("Button", text="开始", clickable=True,
                                    bounds=(0, 0, 100, 40))])
        store = ElementStore(backend, now=Clock())
        store.snapshot()
        el = store.resolve("E1")
        self.assertEqual((el.x, el.y), (50, 20))
        self.assertEqual(backend.dumps, 1)

    def test_a_stale_ref_follows_a_unique_match_to_its_new_position(self):
        clock = Clock()
        backend = FakeBackend(
            node("Button", text="开始", clickable=True, bounds=(0, 0, 100, 40)),
            node("Button", text="开始", clickable=True, bounds=(0, 300, 100, 340)))
        store = ElementStore(backend, now=clock)
        store.snapshot()
        clock.t += 5
        el = store.resolve("E1")
        self.assertEqual((el.x, el.y), (50, 320))
        self.assertEqual(backend.dumps, 2)

    def test_an_unknown_ref_names_what_is_live(self):
        store = ElementStore(FakeBackend([node("Button", text="x", clickable=True)]))
        store.snapshot()
        with self.assertRaises(UnknownRef) as cm:
            store.resolve("E9")
        self.assertIn("E1", str(cm.exception))

    def test_ambiguity_fails_and_offers_live_candidates(self):
        clock = Clock()
        backend = FakeBackend(
            [node("Button", text="确定", clickable=True, bounds=(0, 0, 100, 40))],
            [node("Button", text="确定", clickable=True, bounds=(0, 1000, 100, 1040)),
             node("Button", text="确定", clickable=True, bounds=(0, 1050, 100, 1090)),
             node("Button", text="确定", clickable=True, bounds=(0, 1100, 100, 1140))])
        store = ElementStore(backend, now=clock)
        store.snapshot()
        clock.t += 5
        with self.assertRaises(StaleRef) as cm:
            store.resolve("E1")
        # Nothing was guessed: the store now holds the new snapshot, and the
        # candidates are live refs, nearest first.
        self.assertEqual([c["ref"] for c in cm.exception.candidates],
                         ["E1", "E2", "E3"])
        self.assertEqual(store.resolve(cm.exception.candidates[0]["ref"]).y, 1020)


class ForegroundChange(unittest.TestCase):
    def test_every_ref_dies_when_the_app_changes(self):
        clock = Clock()
        backend = FakeBackend(
            node("Button", text="开始", clickable=True, bundle="app.a"),
            node("Button", text="开始", clickable=True, bundle="app.b"))
        store = ElementStore(backend, now=clock)
        store.snapshot()
        clock.t += 5
        with self.assertRaises(StaleRef) as cm:
            store.resolve("E1")
        self.assertIn("foreground app changed", str(cm.exception))
        self.assertEqual(cm.exception.candidates, [])
        self.assertEqual(store.foreground(), "app.b")

    def test_invalidate_drops_refs_without_reading_the_device(self):
        backend = FakeBackend(node("Button", text="x", clickable=True))
        store = ElementStore(backend, now=Clock())
        store.snapshot()
        store.invalidate()
        with self.assertRaises(UnknownRef):
            store.resolve("E1")
        self.assertEqual(backend.dumps, 1)


if __name__ == "__main__":
    unittest.main()
