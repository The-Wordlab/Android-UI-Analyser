"""Element selectors — match by resource-id / text / content-desc (and route-step helpers).

Public entry points used by the engine and re-exported from :mod:`engine` for
``from android_ui_analyser.engine import match_selector`` compatibility.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple

from .memory import REDACT_TOKENS, RouteStep, _id_tail
from .schema import Element, ElementId

_SELECTOR_FIELDS = ("rid", "text", "desc")
_MAX_CANDIDATES = 8  # candidate elements echoed back in an ambiguous/not-found error
_NEAREST_FLOOR = 0.3  # similarity below which a "did you mean" suggestion is noise


def normalize_selector_prefix(field: str, value: str | None) -> str | None:
    """Accept either a bare selector value or the published ``kind:value`` spelling.

    Agents frequently paste ``rid:continueButton`` from an observation after choosing a
    ``--rid``/``rid`` field. Treating that as the literal id ``rid:continueButton`` makes
    an otherwise exact selector miss. Strip only a matching, redundant prefix; a text label
    such as ``id: 42`` remains untouched when it is used with a text selector.
    """

    if value is None:
        return None
    accepted = {
        "id": {"id", "rid"},
        "rid": {"id", "rid"},
        "text": {"text"},
        "desc": {"desc"},
    }.get(field.casefold())
    if accepted is None:
        return value
    normalized = value
    while True:
        prefix, separator, remainder = normalized.partition(":")
        if not separator or not remainder or prefix.casefold() not in accepted:
            return normalized
        normalized = remainder


def is_back_resource_id(resource_id: str | None) -> bool:
    """True when the resource-id's final camel/snake token is exactly ``back``."""
    tail = (resource_id or "").rsplit("/", 1)[-1]
    words = [
        word.casefold()
        for word in re.split(
            r"[^A-Za-z0-9]+",
            re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", tail),
        )
        if word
    ]
    return bool(words and words[-1] == "back")


def selector_label(selector: dict[str, Any]) -> str:
    """``rid:homeTabBROWSE`` — how a selector is echoed back in errors."""
    for field in _SELECTOR_FIELDS:
        value = selector.get(field)
        if value:
            return f"{field}:{value}"
    return "<empty>"


def element_digest(el: Element) -> str:
    """One-line candidate description carrying everything needed to pick the right id."""
    parts = [f"id={el.handle or el.id}"]
    if el.text:
        parts.append(f"text={el.text!r}")
    if el.content_desc and el.content_desc != el.text:
        parts.append(f"desc={el.content_desc!r}")
    if el.resource_id:
        parts.append(f"rid={_id_tail(el.resource_id)!r}")
    parts.append(f"type={el.type}")
    return " ".join(parts)


def _rid_tier(resource_id: str | None, needle: str) -> int | None:
    """Match rank for a resource-id (0 = best), or ``None`` for no match.

    Both forms of the id must work: the fully-qualified ``pkg:id/name`` a dump reports and
    the bare ``name`` an agent reads off the app's source.
    """
    if not resource_id:
        return None
    tail = _id_tail(resource_id) or ""
    if resource_id == needle:
        return 0
    if tail == needle:
        return 1
    if tail.lower() == needle.lower():
        return 2
    if needle.lower() in resource_id.lower():
        return 3
    return None


def _text_tier(el: Element, needle: str, *, desc_only: bool = False) -> int | None:
    """Match rank for a label (0 = exact), or ``None``. Exact always beats substring."""
    hays = [el.content_desc] if desc_only else [el.text, el.content_desc]
    values = [h.strip() for h in hays if h]
    if any(v == needle for v in values):
        return 0
    if any(v.lower() == needle.lower() for v in values):
        return 1
    if any(needle.lower() in v.lower() for v in values):
        return 2
    return None


def match_selector(
    elements: Sequence[Element],
    *,
    rid: str | None = None,
    text: str | None = None,
    desc: str | None = None,
) -> list[Element]:
    """Every element matching the selector, at its single best tier.

    Tiering is what makes ``--text Browse`` usable on a screen that also has a
    "Browse more apps" row: an exact hit never gets drowned in substring hits.
    """
    rid = normalize_selector_prefix("rid", rid)
    text = normalize_selector_prefix("text", text)
    desc = normalize_selector_prefix("desc", desc)
    tiers: dict[ElementId, list[Element]] = {}
    for el in elements:
        if rid:
            tier = _rid_tier(el.resource_id, rid)
        elif text:
            tier = _text_tier(el, text)
        else:
            tier = _text_tier(el, desc or "", desc_only=True)
        if tier is not None:
            tiers.setdefault(tier, []).append(el)
    return tiers[min(tiers)] if tiers else []


# --------------------------------------------------------------- the node that acts

# How far up the tree to look for the control a label belongs to. Three levels reaches the
# label -> row -> card shapes real design systems build, and stops well short of turning a
# whole screen into "the control".
_MAX_ACTING_HOPS = 3


class ActingNode(NamedTuple):
    """The node that will receive an interaction, and how it relates to the one named.

    ``relation`` is one of ``self`` (the named node acts), ``ancestor``, ``descendant``,
    ``sibling-subtree`` (the control is a relative under a shared ancestor — the tile case),
    ``ambiguous`` (several candidates; deliberately unresolved) or ``none`` (nothing nearby
    can act). Only ``self`` means the named node is the whole story.
    """

    element: Element
    relation: str
    named: Element
    candidates: tuple[ElementId, ...] = ()

    @property
    def redirected(self) -> bool:
        return self.relation in {"ancestor", "descendant", "sibling-subtree"}


def _published(el: Element) -> ElementId:
    """The id this element is published under — its stable identity, never the frame ordinal."""
    return el.published_id


def can_act(el: Element) -> bool:
    """Does this node carry an interaction, regardless of whether it is currently enabled?

    ``enabled`` is deliberately not part of this test. A *disabled* clickable node is still
    the acting node, and saying so — with its real ``enabled: false`` — is the answer the
    caller wanted. Conflating the two is how a working control got filed as broken.
    """
    return bool(el.clickable or el.long_clickable or el.checkable or el.pointer_blocked)


def _children_by_parent(elements: Sequence[Element]) -> dict[ElementId, list[Element]]:
    out: dict[ElementId, list[Element]] = {}
    for el in elements:
        if el.parent is not None:
            out.setdefault(el.parent, []).append(el)
    return out


def _subtree(root_id: ElementId, kids: dict[ElementId, list[Element]]) -> list[Element]:
    out: list[Element] = []
    stack = list(kids.get(root_id, ()))
    while stack:
        el = stack.pop()
        out.append(el)
        stack.extend(kids.get(el.id, ()))
    return out


def _one_obvious(cands: Sequence[Element]) -> Element | None:
    """The one obvious candidate, or None when the choice would be a guess.

    Preference follows the vocabulary a semantic test would use: a resource-id (which is
    where a Compose ``testTag`` surfaces when ``testTagsAsResourceId`` is set), then a
    content-description. Anything still tied is left unresolved on purpose — picking the
    first of several equals is the class of quiet guess this whole change exists to remove.
    """
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    for keyed in ([c for c in cands if c.resource_id], [c for c in cands if c.content_desc]):
        if len(keyed) == 1:
            return keyed[0]

    # Same standing: the smallest box is the most specific control, but only if it is
    # strictly smaller than every other, so "smallest" is never a coin toss either.
    def area(el: Element) -> int:
        x1, y1, x2, y2 = el.bounds
        return max(0, x2 - x1) * max(0, y2 - y1)

    ranked = sorted(cands, key=area)
    if len(ranked) > 1 and area(ranked[0]) < area(ranked[1]):
        return ranked[0]
    return None


def acting_node(elements: Sequence[Element], named: Element) -> ActingNode:
    """Resolve *named* to the node that actually carries the interaction.

    Observed: a lane filed `FAIL_CRITICAL` against a product because a bottom-sheet tile
    reported ``clickable:false, enabled:true``. The control was enabled and working. The
    design-system tile puts the click on an inner ``Box``, and the visible title exists only
    as *non-clickable* nodes **outside** those bounds — ``Modifier.clickable`` does not merge
    descendants. So matching by visible text returns a node with no click action and no
    ``disabled()`` semantics: the same pair of nodes **whether the control is enabled or
    disabled**. The label's centre also sits ~110px below the clickable bounds, so a tap
    there dispatches, returns ok, and does nothing. It took two devices and a luminance
    measurement to retract the finding.

    Note what this means for geometry: the label is *outside* the control, so bounds
    containment cannot get from one to the other in either direction. Only the tree can,
    which is why :attr:`Element.parent` exists.

    Search order — self, nearest acting ancestor, acting descendant, then an acting relative
    under a shared ancestor — each bounded by :data:`_MAX_ACTING_HOPS`, and each refusing to
    choose between equals. Returning ``ambiguous`` or ``none`` is a real answer here; a
    plausible guess about which node acts would recreate the bug with better manners.
    """
    if can_act(named):
        return ActingNode(named, "self", named)

    by_id = {el.id: el for el in elements}
    kids = _children_by_parent(elements)

    # 1. Nearest acting ancestor: the ordinary Android list-row shape.
    ancestors: list[Element] = []
    cursor = named.parent
    while cursor is not None and len(ancestors) < _MAX_ACTING_HOPS:
        parent = by_id.get(cursor)
        if parent is None:
            break
        ancestors.append(parent)
        if can_act(parent):
            return ActingNode(parent, "ancestor", named)
        cursor = parent.parent

    # 2. An acting descendant: a labelled container wrapping the real control.
    inner = [el for el in _subtree(named.id, kids) if can_act(el)]
    if inner:
        chosen = _one_obvious(inner)
        if chosen is not None:
            return ActingNode(chosen, "descendant", named)
        return ActingNode(named, "ambiguous", named, tuple(sorted((el.id for el in inner), key=str)))

    # 3. An acting relative under a shared ancestor — the tile: click on a sibling Box, the
    #    title rendered outside it. Nearest ancestor first, so the smallest shared scope wins.
    own = {named.id, *(el.id for el in _subtree(named.id, kids))}
    for anc in ancestors:
        siblings = [el for el in _subtree(anc.id, kids) if el.id not in own and can_act(el)]
        if not siblings:
            continue
        chosen = _one_obvious(siblings)
        if chosen is not None:
            return ActingNode(chosen, "sibling-subtree", named)
        return ActingNode(named, "ambiguous", named, tuple(sorted((el.id for el in siblings), key=str)))

    return ActingNode(named, "none", named)


def one_control(elements: Sequence[Element], matches: Sequence[Element]) -> Element | None:
    """The control every match belongs to, or None when they are separate controls.

    A web button often repeats its label on a box inside it, so one label matches a control and
    its own parts. Naming the control is then not a guess. Only the tree can show this: boxes
    that merely lie over each other prove nothing.
    """
    controls: dict[ElementId, Element] = {}
    for match in matches:
        found = acting_node(elements, match)
        if found.relation not in ("self", "ancestor"):
            return None
        controls[found.element.id] = found.element
    by_id = {el.id: el for el in elements}

    def holders(el: Element) -> set[ElementId]:
        above: set[ElementId] = set()
        cursor = el.parent
        while cursor is not None and cursor not in above:
            above.add(cursor)
            parent = by_id.get(cursor)
            cursor = parent.parent if parent is not None else None
        return above

    # Outermost first. Each further control must be a part of the one before it.
    nested = sorted(controls.values(), key=lambda el: len(holders(el)))
    for outer, inner in zip(nested, nested[1:], strict=False):
        if outer.id not in holders(inner) or not _same_press(outer, inner):
            return None
    return nested[0] if nested else None


def _same_press(outer: Element, inner: Element) -> bool:
    """Would pressing either one do the same: one label, one kind, one place to press?

    A switch inside a row that opens its settings page can carry the row's label too.
    """

    def label(el: Element) -> str:
        return " ".join((el.text or el.content_desc or "").split()).casefold()

    x, y = outer.center
    left, top, right, bottom = inner.bounds
    return (
        label(outer) == label(inner)
        and bool(outer.checkable) == bool(inner.checkable)
        and left <= x <= right
        and top <= y <= bottom
    )


def acting_report(found: ActingNode) -> dict[str, Any]:
    """The acting resolution as output — always says which node was used, and why.

    Reported unconditionally rather than only on a redirect: "the node you named is the node
    that acts" is itself the fact a reader needs, and a field that appears only sometimes
    gets read as "nothing to see" when it is missing for the other reason.
    """
    acted, named = found.element, found.named
    # Published ids, like every other id in the response. `acting` exists to say *which* node
    # took the action — usually not the one the caller named — so an ordinal here is a number
    # the caller cannot find among the elements printed beside it.
    out: dict[str, Any] = {"id": _published(acted), "relation": found.relation}
    if found.relation == "self":
        out["detail"] = "the element named is the one that acts"
        return out
    out["named_id"] = _published(named)
    out["named_acts"] = False
    if found.redirected:
        out["clickable"] = bool(acted.clickable)
        out["enabled"] = bool(acted.enabled)
        out["detail"] = (
            f"id={_published(named)} ({named.type}) carries no interaction; acting on its "
            f"{found.relation} id={_published(acted)} ({acted.type}), "
            f"enabled={bool(acted.enabled)}"
        )
        return out
    if found.relation == "ambiguous":
        out["candidates"] = list(found.candidates)
        out["detail"] = (
            f"id={named.id} carries no interaction and several nearby nodes do "
            f"({', '.join(str(c) for c in found.candidates)}) — name one of those instead. "
            "Not guessing which of them acts."
        )
        return out
    out["detail"] = (
        f"id={named.id} ({named.type}) carries no interaction and no node within "
        f"{_MAX_ACTING_HOPS} levels does either, so its enabled/clickable flags say nothing "
        "about whether the control works."
    )
    return out


_NEAR = 0.88  # similarity above which an OCR reading is the same text, misread
_NEAR_MIN_LEN = 6  # below this, a near match is more likely a different word
_GLYPH_MAX_LEN = 2  # an edge token this short is an icon read as letters, not a word


def _strip_glyph_tokens(text: str) -> str:
    """*text* without one- or two-character tokens at either end.

    OCR reads an icon sitting next to a label as a letter, so a button captioned
    "Continue with Example ID" with an E icon beside it comes back as "E Continue with
    Example ID". That reading is *longer* than the tree's text, so a containment test - even a
    fuzzy one - keeps it, and the screen carries a duplicate that differs from the truth
    only by a glyph.

    Only the ends are trimmed, and only tokens too short to be words, so a reading that
    adds real content keeps it: "Save all changes" against a tree that says "Save" still
    survives, because "all" and "changes" are words.
    """
    parts = text.split()
    while parts and _word_len(parts[0]) <= _GLYPH_MAX_LEN and not any(map(str.isdigit, parts[0])):
        parts.pop(0)
    while parts and _word_len(parts[-1]) <= _GLYPH_MAX_LEN and not any(map(str.isdigit, parts[-1])):
        parts.pop()
    return " ".join(parts)


def _word_len(text: str) -> int:
    """How much of *text* is letters and digits: "if." is two characters of word, "%." none.

    OCR glues the punctuation of a neighbouring icon onto its reading, so measuring raw
    length let "if." pass as a three-character word and kept "if. Plana trip" as a label
    of its own.
    """
    return sum(ch.isalnum() for ch in text)


# Apple reads Persian with its Arabic model, which writes the letters Arabic does not have as
# their nearest neighbours. Compare both spellings as one.
_ARABIC_FOLDS = str.maketrans(
    {
        **dict.fromkeys("يىئ", "ی"),
        **dict.fromkeys("كگ", "ک"),
        **dict.fromkeys("ةۀۂ", "ه"),
        **dict.fromkeys("آأإٱ", "ا"),
        **dict.fromkeys("پثت", "ب"),
        **dict.fromkeys("چحخ", "ج"),
        "ژ": "ز",
        "ؤ": "و",
        "ـ": None,
        "\u200c": None,  # zero-width non-joiner, invisible inside a word
    }
)
_NEAR_ARABIC = 0.75


def _is_arabic(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06ff" for ch in text)


def _comparable(text: str) -> str:
    """*text* casefolded, without direction marks, and with Arabic-script spellings folded."""
    folded = text.casefold()
    if not _is_arabic(folded):
        return folded
    plain = "".join(
        str(unicodedata.digit(ch)) if ch.isdigit() and unicodedata.digit(ch, None) is not None
        else ch
        for ch in folded
        if unicodedata.category(ch) not in ("Cf", "Mn") or ch == "\u200c"
    )
    return plain.translate(_ARABIC_FOLDS)


def _near_contained(needle: str, haystack: str) -> bool:
    """Is *needle* a slightly-misread copy of some window of *haystack*?

    Both arguments are already casefolded. Compares only equal-length windows, because a
    misreading changes characters rather than length; that keeps this a same-text test
    rather than a general fuzzy search.
    """
    n = len(needle)
    if n < _NEAR_MIN_LEN or n > len(haystack):
        return False
    near = _NEAR_ARABIC if _is_arabic(needle) else _NEAR
    matcher = difflib.SequenceMatcher(a=needle, autojunk=False)
    numbers = re.findall(r"\d+", needle)
    # Letters the window shares with the needle bound the ratio from above. Counting them as the
    # window slides keeps a long chat message from costing a full comparison at every letter.
    missing = Counter(needle)
    shared = 0
    for end, entering in enumerate(haystack):
        shared += missing[entering] > 0
        missing[entering] -= 1
        start = end - n + 1
        if start > 0:
            leaving = haystack[start - 1]
            missing[leaving] += 1
            shared -= missing[leaving] > 0
        if start < 0 or shared < near * n:
            continue
        window = haystack[start : end + 1]
        if numbers != re.findall(r"\d+", window):
            continue
        matcher.set_seq2(window)
        if matcher.ratio() >= near:
            return True
    return False


def drop_redundant_ocr(elements: Sequence[Element]) -> list[Element]:
    """*elements* without OCR readings of text the hierarchy already reports.

    On macOS every hierarchy observation is fused with an Apple Vision pass, so text the
    tree already describes is described a second time as recognised pixels. For ``analyze``
    both are wanted. For a one-shot selector the second copy is destructive, in two ways:

    * A plain duplicate makes ``tap --text Settings`` raise "matches 2 elements" on a screen
      with one Settings tab.
    * Worse, OCR reads by visual line, so a composite label splits into words. A card
      labelled "Settings and privacy options" yields a fragment reading exactly
      ``Settings``, which is an *exact* match and therefore ties with the real tab - even
      though the hierarchy would have ranked that card below it as a mere substring. Tiering
      is what makes short labels usable, and an OCR fragment silently defeats it.

    Observed on a real bottom-bar layout: 7 of one screen's labels affected, every tab among
    them. So this runs before matching, not after - by the time tiers are computed the
    fragment has already been promoted and the damage is done.

    A reading is redundant when some non-OCR element both encloses it and already carries
    that text. Both conditions matter: enclosure alone would discard a genuine second
    occurrence elsewhere on screen, and text alone would discard web content that happens
    to repeat a word from the surrounding tree. Where the hierarchy is silent - a Chrome
    Custom Tab, a Flutter surface - nothing is enclosing and describing the text, so OCR
    survives untouched and remains the only witness there is.

    **Near matches count as redundant too**, above ``_NEAR`` similarity. OCR confuses
    letterforms - a capital I read as a lowercase L turns "Talk to AI personalities" into
    "Talk to Al personalities" - and an exact-substring test keeps precisely those, so the
    fused screen ends up carrying a subtly *wrong* label for text the tree had right. A
    misreading that survives because it is wrong is the worst of both worlds: an agent
    quoting screen copy, or a scenario asserting exact wording, reports it as fact. The
    threshold is high and short strings are exempt, so genuinely different labels
    ("Save" against "Sale") stay separate.

    **Never drops a repair of lossy text.** When the tree could not represent a character it
    emits U+FFFD, and then the OCR reading is the only correct account of that text - the
    opposite of redundant. Such a neighbour is skipped rather than matched against.

    **Overlap, not centre-containment.** An OCR box rarely lines up with the node that
    produced it - recognised glyphs sit lower and wider than the text view's bounds. Measured
    on a real screen: the tree had "Apps" at y 64-88 and OCR returned it at y 76-122, so the
    box's *centre* landed in the card underneath and the reading was compared against the
    wrong element's text. It then survived as a duplicate. Any overlapping node is a
    candidate now; the text test still does the deciding, so a neighbour that merely touches
    the box cannot cause a drop unless it already says the same thing.
    """
    solid = [
        (el, _comparable(f"{el.text or ''} {el.content_desc or ''}"))
        for el in elements
        if el.source != "ocr"
    ]
    if not solid:
        return list(elements)

    def redundant(el: Element) -> bool:
        seen = _comparable((el.text or "").strip())
        if not seen:
            return False
        box = el.bounds
        variants = tuple(dict.fromkeys((seen.replace(" ", ""), _strip_glyph_tokens(seen).replace(" ", ""))))
        # A partial string match must not turn a different quantity or item
        # number into a duplicate, even if the labels are otherwise identical.
        digits = set(re.findall(r"\d+", seen))
        for h, known in solid:
            b = h.bounds
            if b[2] < box[0] or b[0] > box[2] or b[3] < box[1] or b[1] > box[3]:
                continue  # no overlap at all
            if "�" in known:
                continue  # the tree lost characters here; OCR is the repair, not a copy
            # Spaces are the one thing OCR gets wrong without misreading a character:
            # "Plan a trip" comes back as "Plana trip". Compare without them.
            if digits and not digits.issubset(re.findall(r"\d+", known)):
                continue
            together = known.replace(" ", "")
            # At the edge of a scrollport, partial glyphs in a labelled
            # control can produce a second, highly confident but garbled
            # spelling. Only discount letter substitutions in that exact
            # control. Never collapse quantities, adjacent rows or short labels.
            if h.clipped and h.clickable and h.text and (
                b[0] <= el.center[0] < b[2] and b[1] <= el.center[1] < b[3]
            ):
                label = h.text.casefold().replace(" ", "")
                reading = seen.replace(" ", "")
                if len(label) == len(reading) and len(label) >= 7:
                    changes = [
                        (a, c) for a, c in zip(label, reading, strict=True) if a != c
                    ]
                    if len(changes) <= 2 and all(a.isalpha() and c.isalpha() for a, c in changes):
                        return True
            for flat in variants:
                if flat and (flat in together or _near_contained(flat, together)):
                    return True
        return False

    return [el for el in elements if el.source != "ocr" or not redundant(el)]


_CHROME_WINDOWS = frozenset({"system", "ime", "overlay"})
# The three round buttons in the top left corner of a Mac window, as OCR reads them.
_WINDOW_BUTTONS = re.compile(r"(?!000$)[oO0●•]{3}")


def drop_ocr_noise(elements: Sequence[Element]) -> list[Element]:
    """*elements* without OCR readings that cannot be text the app shows.

    Three kinds, the first two measured on one real session of 16 observations:

    * **One recognised glyph.** OCR reads an icon as the character it most resembles: a
      logo as "2", an add button as "+", a chevron as ">". Every landing screen carried two
      or three of these. A single letter or digit is never evidence of text; two or more
      may be a real label ("OK") and stay.
    * **Pixels inside system chrome or the keyboard.** The status-bar clock and signal icons
      read as "| g" on every screen, and an open keyboard contributes its key rows
      ("ASDFGH"). The tree already describes those windows and they are never the app's
      text, so a reading whose centre lies inside a ``system``/``ime``/``overlay`` node is
      dropped.
    * **The round buttons of a Mac window**, read as "o00" in its top left corner.

    Everything else stays. OCR runs precisely for text the tree cannot see, and a reading in
    app territory that matches no node is the case it exists for.
    """
    from .projection import is_system_rid

    chrome = [
        el
        for el in elements
        if el.source != "ocr" and (el.window in _CHROME_WINDOWS or is_system_rid(el.resource_id))
    ]

    def noise(el: Element) -> bool:
        if _word_len(el.text or "") < 2:
            return True
        cx, cy = el.center
        if cx < 100 and cy < 60 and _WINDOW_BUTTONS.fullmatch((el.text or "").strip()):
            return True
        return any(
            c.bounds[0] <= cx <= c.bounds[2] and c.bounds[1] <= cy <= c.bounds[3] for c in chrome
        )

    return [el for el in elements if el.source != "ocr" or not noise(el)]


def ocr_added_app_content(elements: Sequence[Element]) -> bool:
    """Did the OCR pass contribute anything about the *app*, rather than system chrome?

    This is the evidence behind the experience-based OCR skip, so it has to mean what it
    says. Asking "were any OCR elements kept?" does not: the status-bar clock is read on
    every single screen, its digits never match the tree's, and it therefore survives every
    redundancy test. One clock reading is enough to score every visit as "OCR helped", which
    leaves `hierarchy_only_ok` at zero forever and quietly prevents the skip from ever
    engaging - the optimisation is then dead code that still pays for itself on every call.

    A reading counts as system chrome when a system element encloses it, which is exactly
    how the clock, the battery and the signal icons present. Anything in app territory, or
    over no tree element at all, counts as real.
    """
    from .projection import is_system_rid

    chrome = [
        el
        for el in elements
        if el.source != "ocr" and (is_system_rid(el.resource_id) or el.window == "system")
    ]
    for el in elements:
        if el.source != "ocr" or not (el.text or "").strip():
            continue
        cx, cy = el.center
        inside_chrome = any(
            c.bounds[0] <= cx <= c.bounds[2] and c.bounds[1] <= cy <= c.bounds[3] for c in chrome
        )
        if not inside_chrome:
            return True
    return False


def app_elements(elements: Sequence[Element]) -> list[Element]:
    """*elements* minus system chrome (``com.android.systemui`` & friends).

    A miss on an app selector is never explained by the status bar, so the diagnostic
    counts and candidate lists are computed over the app's own elements.
    """
    from .projection import is_system_rid

    return [
        el
        for el in elements
        if el.window not in {"system", "ime"} and not is_system_rid(el.resource_id)
    ]


def nearest_elements(elements: Sequence[Element], needle: str, limit: int = 5) -> list[Element]:
    """Best "did you mean" candidates for a selector that matched nothing.

    App elements are ranked alone; system chrome is only offered when the app contributed
    nothing at all, because four status-bar ids ranked above nothing is worse than an empty
    hint — it reads as a real answer and sends the caller looking in the wrong place.
    """
    import difflib

    def score(el: Element) -> float:
        hays = [h for h in (el.text, el.content_desc, _id_tail(el.resource_id)) if h]
        return max(
            (difflib.SequenceMatcher(None, needle.lower(), h.lower()).ratio() for h in hays),
            default=0.0,
        )

    pool = app_elements(elements) or list(elements)
    ranked = sorted(((score(el), el) for el in pool), key=lambda pair: pair[0], reverse=True)
    near = [el for value, el in ranked if value >= _NEAREST_FLOOR][:limit]
    return near or [el for _v, el in ranked[:limit]]


def _pick(
    candidates: list[Element], index: int | None, *, require_unique: bool = False
) -> Element | None:
    """The nth candidate when the step asked for one, else the best/first.

    Out of range returns None rather than falling back to the first match: a flow that
    said "the second See all" and got the first would tap the wrong thing and carry on,
    which is the failure mode `index:` exists to prevent. Diverging is the safe direction.
    """
    if not candidates:
        return None
    if index is None:
        if require_unique and len(candidates) != 1:
            return None
        return candidates[0]
    return candidates[index] if 0 <= index < len(candidates) else None


def match_step(elements: list[Element], step: RouteStep) -> Element | None:
    """Resolve a step's target element: resource-id tail first, then label.

    Redacted labels never match — a step whose only identity was PII hands off rather
    than guessing. Label matching keeps the legacy tolerance (exact, then
    prefix/substring for truncation drift).

    ``step.index`` disambiguates a selector that legitimately matches several elements,
    matching the CLI's ``--index``. It applies within whichever tier produced the matches,
    so the rid/exact/substring precedence is unchanged when no index is given.
    """
    rid = (step.resource_id or "").lower()
    # Explicit selector mode is authoritative. New recordings retain supplemental fields
    # for risk/evidence, but those must never outrank the selected identity and tap a
    # different control.
    if rid and step.by in (None, "id"):
        matches = [
            e
            for e in elements
            if e.resource_id and e.resource_id.split("/")[-1].strip().lower() == rid
        ]
        if matches:
            matches.sort(
                key=lambda e: (
                    not e.clickable,
                    (e.bounds[2] - e.bounds[0]) * (e.bounds[3] - e.bounds[1]),
                )
            )
            return _pick(matches, step.index, require_unique=step.by == "id")
        if step.by == "id":
            return None
    desc = (step.content_desc or "").strip()
    if desc and step.by in (None, "desc"):

        def values(e: Element) -> list[str]:
            if step.by == "desc":
                return [(e.content_desc or "").strip()]
            # Legacy YAML accepted ``desc:`` as the old untyped label selector.  Keep its
            # historic text-or-description fallback unless an explicit ``by: desc`` marks a
            # new strict recording.
            return [(e.text or "").strip(), (e.content_desc or "").strip()]

        exact_desc = [e for e in elements if desc in values(e)]
        if exact_desc:
            return _pick(exact_desc, step.index, require_unique=step.by == "desc")
        low_desc = desc.lower()
        loose_desc = [
            e
            for e in elements
            if any(
                value and (value.startswith(low_desc) or low_desc in value)
                for value in (candidate.lower() for candidate in values(e))
            )
        ]
        if loose_desc:
            return _pick(loose_desc, step.index, require_unique=step.by == "desc")
        if step.by == "desc":
            return None
    label = (step.label or "").strip()
    if not label or label in REDACT_TOKENS:
        return None
    # ``by=text`` is the precise new-capture contract.  ``by=None`` is the legacy schema,
    # where label historically meant visible text *or* description, so retain that fallback.
    exact = [
        e
        for e in elements
        if ((e.text or "") if step.by == "text" else (e.text or e.content_desc or "")) == label
    ]
    if exact:
        return _pick(exact, step.index, require_unique=step.by == "text")
    low = label.lower()
    loose = [
        e
        for e in elements
        if (
            t := ((e.text or "") if step.by == "text" else (e.text or e.content_desc or "")).lower()
        )
        and (t.startswith(low) or low in t)
    ]
    return _pick(loose, step.index, require_unique=step.by == "text")


# Private alias kept for engine call sites that used ``_match_step``.
_match_step = match_step


# --------------------------------------------------------------- selectors the app never had

# Below this many distinct mapped ids, "no screen carries this" is a guess about a thin map
# rather than a fact about the app, and a wrong impossibility claim is worse than silence.
_MIN_RID_VOCABULARY = 6


def unknown_map_rids(
    terms: Sequence[str],
    known_rid_tails: Iterable[str],
    *,
    limit: int = 3,
    min_vocabulary: int = _MIN_RID_VOCABULARY,
) -> list[dict[str, Any]]:
    """Unmet ``rid:`` terms that no mapped screen of this app has ever carried.

    A wait reporting only ``unmet: rid:x`` reads as "not there yet" whether or not ``x`` can
    exist. When the map is thick enough to be a survey of the app, an id absent from every
    screen it has recorded is a caller mistake, and saying so ends a retry loop that otherwise
    runs until the agent gives up.

    Only resource ids are judged: the map stores text and content-description anchors
    selectively (short, non-dynamic values only), so their absence carries no signal, while an
    id is recorded whenever it is seen. Negated terms are skipped — an unmet ``!rid:x`` means
    ``x`` *is* on screen, so calling it non-existent would be backwards.
    """
    vocabulary = {tail.strip().casefold() for tail in known_rid_tails if tail.strip()}
    if len(vocabulary) < min_vocabulary:
        return []
    found: list[dict[str, Any]] = []
    for raw in terms:
        term = str(raw).strip()
        if term.startswith("!"):
            continue
        field, _, needle = term.partition(":")
        if field.casefold() not in {"rid", "id"} or not needle.strip():
            continue
        tail = (_id_tail(needle) or needle).strip().casefold()
        if not tail or tail in vocabulary:
            continue
        found.append(
            {
                "term": term,
                "known_in_app": False,
                "nearest": difflib.get_close_matches(tail, sorted(vocabulary), n=limit, cutoff=0.5)
                or difflib.get_close_matches(tail, sorted(vocabulary), n=limit, cutoff=0.3),
            }
        )
    return found
