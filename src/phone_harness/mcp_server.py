"""phone-harness as an MCP server: the ohos backend over element refs.

An MCP client should not re-read the whole tree before every tap and should
never do arithmetic on coordinates. So the tools here follow mobile-mcp's
shape: `ohos_list_elements` reads the accessibility tree once and hands back
refs, and every addressing tool takes a ref — or raw coordinates when the
model is reading a screenshot instead of the tree.

The ref machinery lives in refs.py; this module only maps tools onto backend
ops and keeps the JSON contract tidy. Every tool answers JSON with an `ok`
field rather than raising, because an error string the model can read (uitest
is held by another client, hdc is missing, a ref went stale) is more useful
to an agent than a protocol error.

Five tools, deliberately: list, tap, long-press, screenshot, launch, and the
Home/Back/Power key. Everything else the device can do is one op away in a
follow-up tool, not a reason to widen this surface before the loop is proven.
"""

import argparse
import json
import sys

from .refs import ElementStore


def _result(**kw):
    kw.setdefault("ok", True)
    return json.dumps(kw, ensure_ascii=False)


def _error(exc):
    return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


def build_server(platform="ohos"):
    from mcp.server.fastmcp import FastMCP

    from . import transport

    backend = transport.connect(platform)
    store = ElementStore(backend)

    mcp = FastMCP(
        "phone-harness",
        instructions=(
            "Drive a connected device through element refs. "
            "Call ohos_list_elements first, act on refs, and only fall back "
            "to coordinates or screenshots when the tree is sparse."
        ),
    )

    @mcp.tool()
    def ohos_list_elements(filter: str = None, include_invisible: bool = False) -> str:
        """Read the accessibility tree and hand back tappable elements with
        refs (E1, E2, ...). Each row: ref, text, type, clickable, center,
        size. Refs stay valid while the screen does not change wholesale;
        acting on a stale ref fails with the nearest live candidates."""
        try:
            rows = store.snapshot(text_filter=filter,
                                  include_invisible=include_invisible)
            return _result(foreground=store.foreground(),
                           elements=[r.as_row() for r in rows])
        except RuntimeError as e:
            return _error(e)

    @mcp.tool()
    def ohos_click(ref: str = None, x: int = None, y: int = None,
                   offset_x: int = 0, offset_y: int = 0) -> str:
        """Tap an element by ref (preferred) or at raw screen coordinates in
        pixels. offset_x/offset_y shift the tap inside the element's centre."""
        try:
            el = store.resolve(ref) if ref else None
            tx = (el.x if el else x) + offset_x
            ty = (el.y if el else y) + offset_y
            if tx is None or ty is None:
                return _error(ValueError("pass ref, or both x and y"))
            backend.send("input.tap", x=tx, y=ty)
            out = {"clicked": [tx, ty]}
            if el:
                out["ref"], out["text"] = el.ref, el.label
            return _result(**out)
        except RuntimeError as e:
            return _error(e)

    @mcp.tool()
    def ohos_long_press(ref: str = None, x: int = None, y: int = None,
                        duration: float = 0.8) -> str:
        """Long-press an element by ref or at raw coordinates."""
        try:
            el = store.resolve(ref) if ref else None
            tx, ty = (el.x if el else x), (el.y if el else y)
            if tx is None or ty is None:
                return _error(ValueError("pass ref, or both x and y"))
            backend.send("input.press", x=tx, y=ty, duration=duration)
            return _result(pressed=[tx, ty])
        except RuntimeError as e:
            return _error(e)

    @mcp.tool()
    def ohos_take_screenshot():
        """Capture the screen as a JPEG image. The tree is cheaper; use this
        when ohos_list_elements came back thin (a WebView, a video frame)."""
        try:
            path, bounds = backend.send("screen.capture")
            from mcp.server.fastmcp import Image
            return Image(path=str(path))       # FastMCP wraps it as content
        except RuntimeError as e:
            return _error(e)

    @mcp.tool()
    def ohos_launch_app(name: str) -> str:
        """Launch an app by bundle name (com.ych.vocab_app) or an unambiguous
        fragment of one. Every element ref dies: list again afterwards."""
        try:
            bundle = backend.send("apps.launch", name=name)
            store.invalidate()
            return _result(bundle=bundle)
        except RuntimeError as e:
            return _error(e)

    @mcp.tool()
    def ohos_press_button(button: str) -> str:
        """Press a hardware key: Home, Back or Power. Element refs die."""
        try:
            key = button.strip().lower()
            if key not in ("home", "back", "power"):
                return _error(ValueError("button must be Home, Back or Power"))
            backend.send("input.keys", combo=key)
            store.invalidate()
            return _result(pressed=key)
        except RuntimeError as e:
            return _error(e)

    return mcp


def cli(argv=None):
    parser = argparse.ArgumentParser(
        prog="phone-harness mcp",
        description="Expose the device backend as MCP tools over stdio.")
    parser.add_argument("--platform", default="ohos", choices=("ohos",),
                        help="device backend (default: ohos)")
    args = parser.parse_args(argv)
    server = build_server(args.platform)
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(cli())
