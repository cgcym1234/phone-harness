"""Element refs: a bridge between one tree dump and the next.

A model driving a phone over MCP should never do arithmetic on coordinates,
and it should not re-read the whole tree before every tap either. mobile-mcp
popularised the middle path — list elements once, click by ref — but leaves
unspecified what a ref means after the screen changes, and on a phone it
always does.

A ref here is a claim about an element's identity — class, text, description,
accessibility id — never about where the element sits. Resolving a ref after
its snapshot went stale re-reads the tree and looks for exactly one element
with that identity:

    unique match   the ref silently follows the element to its new position
    none, or many  nothing is tapped. The error carries the freshest snapshot
                   and the candidates nearest the old position, each with a
                   new ref, so the next round trip re-targets instead of
                   guessing.

Bounds stay out of the identity on purpose: the common stale case is the same
element a few pixels lower after content scrolled, and identity should
survive that. Duplicates by text are the ambiguous case, and ambiguity fails.

One exception to identity matching: if the foreground app changed, the claim
is meaningless — every ref dies at once and the error says so.

Refs live in the MCP layer, not in a backend: a CLI script holds its own
state in variables, so it never needs them.
"""

import hashlib
import time

_MAX_ELEMENTS = 80
_FRESH_SECONDS = 2.0


def _fingerprint(node):
    """Identity of a tree node: everything a re-match can rely on, nothing a
    scroll can move."""
    parts = [node.get("class") or "", node.get("text") or "",
             node.get("desc") or "", node.get("id") or ""]
    return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()


class Element:
    """One listable node, with the ref the model addresses it by."""

    def __init__(self, ref, node):
        self.ref = ref
        self.type = node.get("class") or ""
        self.text = node.get("text") or ""
        self.desc = node.get("desc") or ""
        self.id = node.get("id") or ""
        self.clickable = bool(node.get("clickable"))
        self.scrollable = bool(node.get("scrollable"))
        self.x, self.y = node["x"], node["y"]
        self.w, self.h = node["w"], node["h"]
        self.fingerprint = _fingerprint(node)

    @property
    def label(self):
        return self.text or self.desc or self.id

    def as_row(self):
        return {
            "ref": self.ref, "text": self.label, "type": self.type,
            "clickable": self.clickable, "scrollable": self.scrollable,
            "center": [self.x, self.y], "size": [self.w, self.h],
        }

    def _retarget(self, node):
        self.x, self.y = node["x"], node["y"]
        self.w, self.h = node["w"], node["h"]


class RefError(RuntimeError):
    pass


class UnknownRef(RefError):
    def __init__(self, ref, known):
        self.candidates = []
        super().__init__(
            f"unknown ref {ref!r}. Call ohos_list_elements; refs on screen now: "
            + (", ".join(known[:6]) if known else "none"))


class StaleRef(RefError):
    """The snapshot behind a ref is old, and identity could not re-match it.

    `candidates` is a fresh list of rows, nearest first; the store has already
    rebound to it, so those refs are live."""

    def __init__(self, ref, reason, candidates):
        self.candidates = candidates
        lines = [f"ref {ref!r} is stale: {reason}."]
        if candidates:
            lines.append("Nearest elements now (refs are live):")
            lines += [f"  {c['ref']} {c['text']!r} at {c['center']}"
                      for c in candidates]
        else:
            lines.append("Call ohos_list_elements to see what is on screen now.")
        super().__init__(" ".join(lines))


class ElementStore:
    """Owns the refs for one connected backend.

    snapshot() re-dumps the tree and hands out fresh refs. resolve() answers
    a ref with coordinates, re-reading the tree only when the snapshot went
    stale — and then only tapping on an unambiguous identity match.
    """

    def __init__(self, backend, now=time.monotonic):
        self._backend = backend
        self._now = now
        self._refs = {}
        self._bundle = None          # foreground app when the snapshot was taken
        self._stamp = None           # monotonic time of that snapshot

    # --- reading ---------------------------------------------------------

    def snapshot(self, text_filter=None, include_invisible=False):
        nodes = self._backend.send("tree")
        self._stamp = self._now()
        self._bundle = self._foreground(nodes)
        self._refs = {}
        rows = []
        for node in nodes:
            if not include_invisible and not self._listable(node):
                continue
            if text_filter and text_filter.lower() not in \
                    (node.get("text") or "").lower() and \
                    text_filter.lower() not in (node.get("desc") or "").lower():
                continue
            if len(self._refs) >= _MAX_ELEMENTS:
                break
            el = Element(f"E{len(self._refs) + 1}", node)
            self._refs[el.ref] = el
            rows.append(el)
        return rows

    @staticmethod
    def _listable(node):
        return bool(node.get("clickable") or node.get("scrollable")
                    or node.get("text") or node.get("desc"))

    @staticmethod
    def _foreground(nodes):
        return next((n["bundleName"] for n in nodes if n.get("bundleName")), None)

    def foreground(self):
        return self._bundle

    # --- resolving -------------------------------------------------------

    def resolve(self, ref):
        el = self._refs.get(ref)
        if el is None:
            raise UnknownRef(ref, list(self._refs))
        if self._stamp is not None and self._now() - self._stamp <= _FRESH_SECONDS:
            return el

        nodes = self._backend.send("tree")
        bundle = self._foreground(nodes)
        if bundle != self._bundle:
            self._bundle, self._stamp = bundle, self._now()
            raise StaleRef(ref, "the foreground app changed", [])
        self._stamp = self._now()

        hits = [n for n in nodes if _fingerprint(n) == el.fingerprint]
        if len(hits) == 1:
            el._retarget(hits[0])
            return el

        reason = ("several elements share that identity" if len(hits) > 1
                  else "no element with that identity is on screen")
        rows = self.snapshot()       # fresh refs for everything, incl. candidates
        candidates = [r.as_row() for r in self._nearest(el, rows)]
        raise StaleRef(ref, reason, candidates)

    @staticmethod
    def _nearest(el, rows, limit=3):
        def distance(row):
            return (row.x - el.x) ** 2 + (row.y - el.y) ** 2

        same = [r for r in rows if r.label == el.label]
        return sorted(same, key=distance)[:limit]

    # --- invalidation ----------------------------------------------------

    def invalidate(self):
        """Drop every ref. For actions that change the screen wholesale
        (launching an app, pressing Home) where identity matching across the
        change is meaningless."""
        self._refs = {}
        self._stamp = None
