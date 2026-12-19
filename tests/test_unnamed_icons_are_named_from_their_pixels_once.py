"""A clickable control the app never named gets a name from its pixels, once.

Measured on one real app: 26% of the controls a navigator was offered carried no text, no
content description and no resource id, so they were offered as "unlabelled control, top left
of the screen". A hosted vision model names such a crop correctly ("hamburger menu button,
opens the side drawer") for about $0.00005, but takes 0.6-2.6 s, so the name is asked for once
per distinct icon and kept in one SQLite database shared by every AUA run on the machine, not
in a per-run cache directory; every later sight of the same pixels is free. The feature is off
by default: it is a paid call and needs a key.

Only controls that could carry an icon are sent: clickable, in the app's own window, with no
name of their own, of a plausible size, and with something drawn in them. An invisible touch
target is a blank crop and is skipped; the vision model would only say "unanswerable".
When the model looks and sees nothing drawn, that answer is kept like a name, so the same
pixels are never asked about twice.
"""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from android_ui_analyser.config import Config
from android_ui_analyser.icon_names import KEY_TOLERANCE_BITS, icon_key, key_distance
from android_ui_analyser.providers.base import Availability, IconNamerProvider, ScreenImage
from android_ui_analyser.providers.icon_names import hosted_vision
from android_ui_analyser.providers.registry import register_icon_names
from conftest import FakeDevice, make_config, make_engine

W, H = 720, 1280
ICON = (16, 56, 112, 152)  # unnamed, drawn: three white bars on a dark disc
BLANK = (500, 56, 596, 152)  # unnamed, nothing drawn: an invisible touch target
XML = (
    '<hierarchy rotation="0">'
    '<node class="android.widget.ImageButton" clickable="true" enabled="true" '
    f'bounds="[{ICON[0]},{ICON[1]}][{ICON[2]},{ICON[3]}]"/>'
    '<node class="android.widget.Button" text="Save" clickable="true" enabled="true" '
    'bounds="[200,56][400,152]"/>'
    '<node class="android.widget.ImageView" enabled="true" bounds="[16,300][112,396]"/>'
    '<node class="android.widget.ImageButton" clickable="true" enabled="true" '
    f'bounds="[{BLANK[0]},{BLANK[1]}][{BLANK[2]},{BLANK[3]}]"/>'
    "</hierarchy>"
)


def hamburger_png(jitter: int = 0) -> bytes:
    img = Image.new("RGB", (W, H), (12, 14, 18))
    draw = ImageDraw.Draw(img)
    x0, y0, x1, y1 = ICON
    draw.ellipse((x0 + 4, y0 + 4, x1 - 4, y1 - 4), fill=(40, 42, 48))
    for k in range(3):
        y = y0 + 34 + k * 14 + jitter
        draw.rectangle((x0 + 30, y, x1 - 30, y + 4), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@register_icon_names("fake_namer")
class FakeNamer(IconNamerProvider):
    crops: list[tuple[int, int]] = []

    def is_available(self) -> Availability:
        return Availability(True, "fake namer")

    def name_icon(self, image: ScreenImage) -> str | None:
        FakeNamer.crops.append((image.width, image.height))
        return "hamburger menu button, opens the side drawer."


@register_icon_names("scripted_namer")
class ScriptedNamer(IconNamerProvider):
    answer: str | None = ""
    crops: list[tuple[int, int]] = []

    def is_available(self) -> Availability:
        return Availability(True, "scripted namer")

    def name_icon(self, image: ScreenImage) -> str | None:
        ScriptedNamer.crops.append((image.width, image.height))
        return ScriptedNamer.answer


def engine_with(png: bytes, **overrides):
    device = FakeDevice(hierarchy_xml=XML, width=W, height=H, screenshot_bytes=png)
    return make_engine(device=device, **overrides)


def by_bounds(result, bounds):
    return next(el for el in result.elements if tuple(el.bounds) == bounds)


def names_in(db: str) -> list[tuple[str, str]]:
    with sqlite3.connect(Path(db).expanduser()) as conn:
        return conn.execute("SELECT name, provider FROM icon_names").fetchall()


def test_an_unnamed_drawn_icon_is_named_and_everything_else_is_left_alone(tmp_path: Path) -> None:
    FakeNamer.crops.clear()
    engine = engine_with(hamburger_png(), icon_names={"enabled": True, "chain": ["fake_namer"]})

    result = engine.analyze(source="hierarchy", with_ocr=False)

    icon = by_bounds(result, ICON)
    assert icon.content_desc == "hamburger menu button, opens the side drawer"
    assert icon.named_by == "fake_namer"
    assert by_bounds(result, (200, 56, 400, 152)).content_desc is None, "a named button is not sent"
    assert by_bounds(result, (16, 300, 112, 396)).content_desc is None, "a picture is not a control"
    assert by_bounds(result, BLANK).content_desc is None, "nothing drawn, nothing to ask about"
    assert len(FakeNamer.crops) == 1, "one paid call for the one icon worth naming"
    rows = names_in(engine.config.icon_names.db)
    assert rows == [("hamburger menu button, opens the side drawer", "fake_namer")]


def test_the_second_sight_of_the_same_pixels_costs_nothing() -> None:
    FakeNamer.crops.clear()
    overrides = {"icon_names": {"enabled": True, "chain": ["fake_namer"]}}
    engine_with(hamburger_png(), **overrides).analyze(source="hierarchy", with_ocr=False)
    assert len(FakeNamer.crops) == 1

    # A new engine, a fresh process as far as the cache is concerned, and a screenshot whose
    # icon sits one pixel lower: the same icon as a person sees it.
    result = engine_with(hamburger_png(jitter=1), **overrides).analyze(source="hierarchy", with_ocr=False)

    assert by_bounds(result, ICON).content_desc == "hamburger menu button, opens the side drawer"
    assert len(FakeNamer.crops) == 1, "the cache answered; no second call"


@pytest.mark.parametrize(
    ("answer", "calls"),
    [("", 1), (None, 2)],
    ids=["nothing drawn is remembered", "no answer is asked again"],
)
def test_the_model_seeing_nothing_drawn_is_remembered_like_a_name(answer: str | None, calls: int) -> None:
    """A dark control is not blank to the pixel check, yet the model sees nothing drawn in it.

    Measured on one app: never remembered, that one crop was asked about on every read and
    added 1-4 s to each. A reply with no answer in it is different, and is asked again.
    """
    ScriptedNamer.crops.clear()
    ScriptedNamer.answer = answer
    naming = {"icon_names": {"enabled": True, "chain": ["scripted_namer"]}}
    for _ in range(2):
        result = engine_with(hamburger_png(), **naming).analyze(source="hierarchy", with_ocr=False)

    assert len(ScriptedNamer.crops) == calls
    assert by_bounds(result, ICON).content_desc is None, "nothing is not a name"
    assert by_bounds(result, ICON).named_by is None


def test_the_hosted_namer_tells_nothing_drawn_from_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = iter(["Nothing.", "", "Hamburger menu button, opens the side drawer"])

    def post(url: str, **_: object) -> httpx.Response:
        body = {"choices": [{"message": {"content": next(replies)}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(hosted_vision.httpx, "post", post)
    monkeypatch.setenv("OPEN_ROUTER_API_KEY", "sk-or-test")
    namer = hosted_vision.HostedVisionNamer({"model": "example/vision-model"})
    crop = ScreenImage.from_pil(Image.new("RGB", (96, 96), (40, 42, 48)))

    assert namer.name_icon(crop) == "", "the model looked and saw nothing drawn"
    assert namer.name_icon(crop) is None, "an empty reply is no answer at all"
    assert namer.name_icon(crop) == "Hamburger menu button, opens the side drawer"


def test_every_run_on_the_machine_shares_one_database(tmp_path: Path) -> None:
    """Harnesses give each run its own cache.dir; the names must not follow it."""
    FakeNamer.crops.clear()
    naming = {"enabled": True, "chain": ["fake_namer"]}
    engine_with(hamburger_png(), icon_names=naming, cache={"dir": str(tmp_path / "run-a")}).analyze(
        source="hierarchy", with_ocr=False
    )
    result = engine_with(hamburger_png(), icon_names=naming, cache={"dir": str(tmp_path / "run-b")}).analyze(
        source="hierarchy", with_ocr=False
    )

    assert by_bounds(result, ICON).content_desc == "hamburger menu button, opens the side drawer"
    assert len(FakeNamer.crops) == 1, "the second run found the first run's name"
    default_db = Path(Config().icon_names.db).expanduser()
    assert not default_db.is_relative_to(Path(Config().cache.dir).expanduser())
    assert default_db.parent == Path(Config().memory.dir).expanduser(), "next to the app maps"


def test_naming_is_off_unless_switched_on() -> None:
    FakeNamer.crops.clear()
    result = engine_with(hamburger_png()).analyze(source="hierarchy", with_ocr=False)
    assert by_bounds(result, ICON).content_desc is None
    assert FakeNamer.crops == []
    assert make_config().icon_names.enabled is False


def test_the_key_forgives_a_pixel_of_antialiasing_but_not_a_different_icon() -> None:
    bars = Image.open(io.BytesIO(hamburger_png())).crop(ICON)
    bars_shifted = Image.open(io.BytesIO(hamburger_png(jitter=1))).crop(ICON)
    other = Image.new("RGB", bars.size, (40, 42, 48))
    ImageDraw.Draw(other).ellipse((20, 20, 76, 76), outline=(255, 255, 255), width=6)
    assert key_distance(icon_key(bars), icon_key(bars_shifted)) <= KEY_TOLERANCE_BITS
    assert key_distance(icon_key(bars), icon_key(other)) > 4 * KEY_TOLERANCE_BITS


def test_the_payload_says_the_name_came_from_pixels() -> None:
    FakeNamer.crops.clear()
    engine = engine_with(hamburger_png(), icon_names={"enabled": True, "chain": ["fake_namer"]})
    result = engine.analyze(source="hierarchy", with_ocr=False)
    for fmt in ("json", "compact"):
        element = next(e for e in result.as_dict(fmt)["elements"] if tuple(e["bounds"]) == ICON)
        assert element["named_by"] == "fake_namer", fmt
        assert element["content_desc"] == "hamburger menu button, opens the side drawer", fmt


def _button(index, **flags):
    from android_ui_analyser.schema import Element

    x = index * 64
    return Element(
        id=index, type="ImageButton", window="app", clickable=True,
        center=(x + 32, 32), bounds=(x + 5, 5, x + 59, 59),
    ).model_copy(update=flags)


def _toolbar():
    image = Image.new("RGB", (12 * 64, 64), "white")
    draw = ImageDraw.Draw(image)
    for x in range(0, image.width, 64):
        for y in (18, 30, 42):
            draw.rectangle((x + 12, y, x + 50, y + 2), fill="black")
    return ScreenImage.from_pil(image)


def _name(elements, path, *, budget=4, timeout=1.0):
    from android_ui_analyser.icon_names import IconNameCache, name_unlabelled

    return name_unlabelled(
        elements, _toolbar(), [FakeNamer()], IconNameCache(path),
        max_per_screen=budget, min_side=24, max_side=320, timeout_s=timeout,
    )


def test_identical_controls_are_billed_once_even_on_the_first_frame(tmp_path: Path) -> None:
    FakeNamer.crops.clear()
    path = tmp_path / "icons.db"
    for budget in (1, 0):
        elements = [_button(i) for i in range(12)]
        assert _name(elements, path, budget=budget) == 12
        assert all(el.named_by == "fake_namer" for el in elements)
        assert len(FakeNamer.crops) == 1
        assert len(names_in(str(path))) == 1


@pytest.mark.parametrize("override", [
    {"password": True}, {"type": "AXSecureTextField"}, {"type": "android.widget.EditText"},
    {"enabled": False}, {"clipped": True}, {"pointer_blocked": True}, {"window": "system"},
    {"bounds": (-1, 5, 60, 59)}, {"bounds": (0, 0, 60, 70)},
])
def test_private_or_unreliable_crops_never_reach_the_provider(tmp_path: Path, override) -> None:
    FakeNamer.crops.clear()
    assert _name([_button(0, **override)], tmp_path / "icons.db") == 0
    assert not FakeNamer.crops


def test_cache_hits_and_zero_budget_skip_provider_setup(tmp_path: Path) -> None:
    from android_ui_analyser.icon_names import IconNameCache, name_unlabelled

    path = tmp_path / "icons.db"
    for budget, expected in [(0, 0), (1, 12)]:
        if budget:
            assert _name([_button(0)], path) == 1
        assert name_unlabelled(
            [_button(index) for index in range(12)], _toolbar(),
            lambda: pytest.fail("unnecessary provider setup"), IconNameCache(path),
            max_per_screen=budget, min_side=24, max_side=320, timeout_s=1,
        ) == expected


def test_protection_covers_the_padding_outside_the_button(tmp_path: Path) -> None:
    FakeNamer.crops.clear()
    password = _button(1, password=True, bounds=(60, 5, 160, 59), clickable=False)
    assert _name([_button(0), password], tmp_path / "icons.db") == 0
    assert not FakeNamer.crops


def test_zero_budget_is_cache_only_even_when_the_cache_is_empty(tmp_path: Path) -> None:
    FakeNamer.crops.clear()
    path = tmp_path / "icons.db"
    assert _name([_button(0)], path, budget=0) == 0
    assert _name([_button(0)], path, timeout=0) == 0
    assert not FakeNamer.crops


@pytest.mark.parametrize("reverse", [True, False])
def test_cache_abstains_when_the_nearest_labels_disagree(tmp_path: Path, reverse: bool) -> None:
    from android_ui_analyser.icon_names import IconNameCache

    cache = IconNameCache(tmp_path / "icons.db")
    pairs = [("1".zfill(120), "Delete"), ("2".zfill(120), "Back")]
    for key, name in reversed(pairs) if reverse else pairs:
        cache.put(key, name, provider="fixture", model=None)
    assert cache.get("0" * 120) is None
    assert cache.get("2".zfill(120))["name"] == "Back"
    cache.put("0" * 120, "Menu", provider="fixture", model=None)
    assert cache.get("0" * 120)["name"] == "Menu"


def test_named_screen_needs_no_screenshot_or_model(tmp_path: Path, monkeypatch) -> None:
    from android_ui_analyser.engine_analyze import _HierarchyObservation

    engine = engine_with(hamburger_png(), icon_names={"enabled": True, "chain": ["fake_namer"]})
    monkeypatch.setattr(engine, "_screenshot", lambda **kw: pytest.fail("unnecessary screenshot"))
    monkeypatch.setattr(engine.factory, "build_chain", lambda *a: pytest.fail("unnecessary provider"))
    observation = _HierarchyObservation([_button(0, text="Save")], "example", None, None, [], [], None, None)
    assert engine._name_unlabelled_icons(observation) is observation
