"""When a label matches two genuine nodes and only one is tappable, tap that one.

Found by a sweep lane and diagnosed by it precisely, which is why this fix is narrow.
`tap --text "Attach Photos"` raised `selector_ambiguous` on a Compose bottom sheet, and the
lane established what the candidates actually were:

    id=25  View      clickable=True   bounds=[32,840,352,1000]    text="Attach Photos"
    id=27  TextView  clickable=False  bounds=[98,1016,287,1051]   text="Attach Photos"

Both are **hierarchy** nodes - OCR elements in the same capture carried `source="ocr"` and
these carried none - and their boxes do not overlap at all, 16px apart. So this is not the
fused-OCR duplicate this project fixed twice today, and no dedup rule can address it: neither
element is a second reading of the other. They are a clickable icon tile and the caption
beneath it, both legitimately carrying the same label because `mergeDescendants` did not
collapse them.

What resolves it is the verb. The caller said *tap*, and only one candidate can be tapped, so
picking it is the only interpretation that can be carried out - not a guess. Two tappable
matches stay ambiguous, because then the ambiguity is real.
"""

from __future__ import annotations

import pytest

from android_ui_analyser.errors import SelectorAmbiguousError
from android_ui_analyser.schema import AnalyzeResult, Element, Meta, Screen

TILE = Element(
    id=25, type="View", text="Attach Photos", clickable=True,
    bounds=[32, 840, 352, 1000], center=[192, 920],
)
CAPTION = Element(
    id=27, type="TextView", text="Attach Photos", clickable=False,
    bounds=[98, 1016, 287, 1051], center=[192, 1033],
)


def _result(*elements: Element) -> AnalyzeResult:
    return AnalyzeResult(
        screen=Screen(width=720, height=1280, package="com.example", source="hierarchy"),
        elements=list(elements),
        meta=Meta(duration_ms=10, tier_used="hierarchy", path="hierarchy"),
    )


class _FakeEngine:
    _last_analyze_result = None

    def __init__(self, tree):
        self._tree = tree

    def analyze(self, *, source="auto", record=True, **_kw):
        return self._tree

    def _read_cache(self):
        return None

    def _note_screen_moved(self, _shown, _fresh):
        """Not what this double is for: it exercises the tie-break, not the caller's turn."""
        return None

    def _resolve_container_rid(self, _rid):
        return None


def _bind(tree):
    from android_ui_analyser.engine import Engine

    e = _FakeEngine(tree)
    e.resolve_selector = Engine.resolve_selector.__get__(e)
    e._match_by_vision = Engine._match_by_vision.__get__(e)
    e._target = Engine._target.__get__(e)
    return e


def test_tap_takes_the_clickable_tile():
    engine = _bind(_result(TILE, CAPTION))
    assert engine.resolve_selector(text="Attach Photos", prefer_clickable=True).id == 25


def test_a_tap_verb_enables_the_tie_break_without_being_asked():
    """`aua tap --text ...` must work with no extra flag - that is the point."""
    engine = _bind(_result(TILE, CAPTION))
    assert engine._target(None, {"text": "Attach Photos"}, verb="tap").id == 25


def test_a_non_tap_verb_still_reports_the_ambiguity():
    """`has`/`wait` are not asking to act, so the ambiguity is information, not an obstacle."""
    engine = _bind(_result(TILE, CAPTION))
    with pytest.raises(SelectorAmbiguousError):
        engine._target(None, {"text": "Attach Photos"}, verb="wait")


def test_two_clickable_matches_stay_ambiguous():
    """Real ambiguity must keep raising: silently picking one hides a wrong tap."""
    other = Element(
        id=26, type="View", text="Attach Photos", clickable=True,
        bounds=[368, 840, 688, 1000], center=[528, 920],
    )
    engine = _bind(_result(TILE, other))
    with pytest.raises(SelectorAmbiguousError):
        engine.resolve_selector(text="Attach Photos", prefer_clickable=True)


def test_no_clickable_match_stays_ambiguous():
    engine = _bind(_result(CAPTION, Element(
        id=28, type="TextView", text="Attach Photos", clickable=False,
        bounds=[454, 1016, 602, 1051], center=[528, 1033],
    )))
    with pytest.raises(SelectorAmbiguousError):
        engine.resolve_selector(text="Attach Photos", prefer_clickable=True)


def test_explicit_first_still_wins():
    engine = _bind(_result(CAPTION, TILE))
    assert engine.resolve_selector(text="Attach Photos", first=True).id == 27


def test_a_single_match_is_unaffected():
    engine = _bind(_result(TILE))
    assert engine.resolve_selector(text="Attach Photos", prefer_clickable=True).id == 25


# ----------------------------------------------------- one control that repeats its own label


def _node(id: int, parent: int | None, bounds: list[int], **fields) -> Element:
    x1, y1, x2, y2 = bounds
    fields.setdefault("text", "Add photo")
    return Element(
        id=id, type=fields.pop("type", "View"), parent=parent, bounds=bounds,
        center=[(x1 + x2) // 2, (y1 + y2) // 2], **fields,
    )


BUTTON = _node(1, 0, [100, 100, 300, 140], type="Button", clickable=True)


@pytest.mark.parametrize("verb", ["tap", "long-press", "upload"])
@pytest.mark.parametrize("inner_clickable", [False, True])
def test_a_button_and_the_boxes_inside_it_are_one_control(verb, inner_clickable):
    """Seen on a real site: a button and a box inside it both carry the button's label."""
    box = _node(2, 1, [120, 105, 280, 135], clickable=inner_clickable)
    label = _node(3, 2, [130, 110, 270, 130])
    engine = _bind(_result(label, box, BUTTON))
    assert engine._target(None, {"text": "Add photo"}, verb=verb).id == 1


def test_two_captions_of_one_unnamed_button_name_that_button():
    button = _node(1, None, [100, 100, 300, 180], text=None, clickable=True)
    engine = _bind(_result(
        button, _node(2, 1, [110, 105, 290, 135]), _node(3, 1, [110, 140, 290, 170]),
    ))
    assert engine._target(None, {"text": "Add photo"}, verb="upload").id == 1


@pytest.mark.parametrize(
    "others",
    [
        pytest.param([_node(2, 0, [100, 200, 300, 240], clickable=True)], id="beside it"),
        pytest.param([_node(2, None, [100, 100, 300, 140], clickable=True)], id="drawn over it"),
        pytest.param(
            [_node(2, 1, [250, 105, 295, 135], clickable=True)], id="a button at its side"
        ),
        pytest.param(
            [_node(2, 1, [120, 105, 280, 135], clickable=True, checkable=True)], id="a switch"
        ),
        pytest.param(
            [_node(2, 1, [120, 105, 280, 135], clickable=True, text="Add photo album")],
            id="another label",
        ),
        pytest.param(
            [
                _node(2, 1, [110, 105, 290, 135], clickable=True),
                _node(3, 1, [110, 105, 290, 135], clickable=True),
            ],
            id="two buttons inside",
        ),
        pytest.param(
            [
                _node(2, 1, [120, 105, 280, 135], clickable=True),
                _node(3, 9, [100, 300, 300, 340]),
                _node(9, None, [90, 290, 310, 350], text="Card", clickable=True),
            ],
            id="a caption of another control",
        ),
    ],
)
@pytest.mark.parametrize("verb", ["tap", "upload"])
def test_separate_controls_with_one_label_still_ask(verb, others):
    # The outer control's label is found with the inner one's, as `--text photo` would.
    engine = _bind(_result(BUTTON, *others))
    with pytest.raises(SelectorAmbiguousError):
        engine._target(None, {"text": "photo"}, verb=verb)


def test_a_look_still_reports_every_match_of_one_control():
    engine = _bind(_result(BUTTON, _node(2, 1, [120, 105, 280, 135])))
    with pytest.raises(SelectorAmbiguousError):
        engine._target(None, {"text": "Add photo"}, verb="wait")
