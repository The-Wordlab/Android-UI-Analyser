"""Persian text is read as Persian, and guessed letters are never published as text.

Vision reads English only until it is told otherwise. On 2026-12-24 a chat window with 974
Persian words on screen gave none of them; titles came out as strings like ``)IgJk¢ (``.
"""

from __future__ import annotations

import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from android_ui_analyser.config import Config
from android_ui_analyser.element_handles import HandleStore
from android_ui_analyser.merge import merge_vision, reads_as_text
from android_ui_analyser.platforms.identity import TargetRef
from android_ui_analyser.providers.base import Availability, DetBox, ScreenImage, TextBox
from android_ui_analyser.providers.ocr.apple_vision import (
    AppleVisionOcrProvider,
    VisionFailed,
    match_languages,
    wanted_languages,
)
from android_ui_analyser.schema import Element, Source
from android_ui_analyser.selectors import _near_contained, drop_redundant_ocr

SUPPORTED = ["en-US", "pt-BR", "ar-SA", "ars-SA"]
on_a_mac = pytest.mark.skipif(
    not AppleVisionOcrProvider().is_available().ok, reason="needs Apple Vision"
)


def request_for(
    settings: dict, image: ScreenImage | None = None, answer: tuple[bool, object] = (True, None)
) -> tuple[MagicMock, MagicMock]:
    vision, quartz = MagicMock(), MagicMock()
    request = vision.VNRecognizeTextRequest.alloc.return_value.init.return_value
    request.supportedRecognitionLanguagesAndReturnError_.return_value = (SUPPORTED, None)
    handler = vision.VNImageRequestHandler.alloc.return_value.initWithData_options_.return_value
    handler.performRequests_error_.return_value = answer
    request.results.return_value = []
    provider = AppleVisionOcrProvider(settings)
    with (
        patch.dict(
            sys.modules, {"Vision": vision, "Quartz": quartz, "Foundation": MagicMock()}
        ),
        patch.object(sys, "platform", "darwin"),
    ):
        provider.recognize(image or ScreenImage.from_pil(_blank(100, 50)))
    return request, quartz


def _blank(width: int, height: int):
    from PIL import Image

    return Image.new("RGB", (width, height), "white")


def test_the_language_is_found_by_itself_unless_named() -> None:
    assert Config().models["apple_vision"]["languages"] == "auto"
    for settings in ({}, {"languages": "auto"}, {"languages": None}):
        request, _ = request_for(settings)
        request.setAutomaticallyDetectsLanguage_.assert_called_once_with(True)
        request.setRecognitionLanguages_.assert_not_called()


def test_a_reader_that_failed_is_not_a_picture_without_words() -> None:
    child = MagicMock(returncode=1)
    child.communicate.return_value = (b"", b"no\nmodel gone\n")
    with (
        patch("subprocess.Popen", return_value=child),
        pytest.raises(VisionFailed, match="here and in a new process: model gone"),
    ):
        request_for({}, answer=(False, "model did not load"))


def test_a_new_process_that_is_slow_is_left_to_load_and_not_started_twice(monkeypatch) -> None:
    def broken(self: AppleVisionOcrProvider, image: ScreenImage) -> list:
        raise VisionFailed("model did not load")

    monkeypatch.setattr(AppleVisionOcrProvider, "read_here", broken)
    monkeypatch.setattr(AppleVisionOcrProvider, "is_available", lambda self: Availability(True, ""))
    provider, image = AppleVisionOcrProvider({}), ScreenImage.from_pil(_blank(100, 50))
    child = MagicMock(returncode=0)
    child.poll.return_value = None
    child.communicate.side_effect = subprocess.TimeoutExpired("python", 8)
    with patch("subprocess.Popen", return_value=child) as started:
        for _ in range(2):
            with pytest.raises(VisionFailed, match="still loading"):
                provider.recognize(image)
        assert started.call_count == 1 and child.communicate.call_args.kwargs["timeout"] <= 10
        child.kill.assert_not_called()
        child.poll.return_value, child.communicate.side_effect = 0, None
        child.communicate.return_value = (b'[["Hello", [1, 2, 3, 4], 0.9]]', b"")
        assert [box.text for box in provider.recognize(image)] == ["Hello"]


@on_a_mac
def test_a_reader_that_broke_reads_in_a_new_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import ImageDraw, ImageFont

    picture = _blank(900, 160)
    ImageDraw.Draw(picture).text(
        (30, 30), "Harbour desk", fill="black", font=ImageFont.load_default(size=70)
    )
    image = ScreenImage(ScreenImage.from_pil(picture).png_bytes, logical_width=450)
    provider = AppleVisionOcrProvider({"languages": "en"})
    here = provider.recognize(image)

    def broken(self: AppleVisionOcrProvider, image: ScreenImage) -> list:
        raise VisionFailed("model did not load")

    monkeypatch.setattr(AppleVisionOcrProvider, "read_here", broken)
    assert here and "Harbour" in here[0].text
    assert provider.recognize(image) == here


def test_named_languages_are_set_and_unknown_ones_fall_back() -> None:
    request, _ = request_for({"languages": ["fa", "en"]})
    request.setRecognitionLanguages_.assert_called_once_with(["ar-SA", "en-US"])
    request.setAutomaticallyDetectsLanguage_.assert_not_called()
    request, _ = request_for({"languages": "tlh"})
    request.setRecognitionLanguages_.assert_not_called()
    request.setAutomaticallyDetectsLanguage_.assert_called_once_with(True)


def test_language_names_are_matched_to_what_vision_supports() -> None:
    assert wanted_languages("fa, en-US") == ["fa", "en-US"]
    assert wanted_languages("AUTO") == [] and wanted_languages(["auto"]) == []
    assert match_languages(["fa-IR", "ar"], SUPPORTED) == ["ar-SA"]
    assert match_languages(["pt_br", "ars-SA", "xx"], SUPPORTED) == ["pt-BR", "ars-SA"]


def test_a_picture_with_one_pixel_per_point_is_not_shrunk() -> None:
    def width_read(logical_width: float | None) -> int:
        import io

        from PIL import Image

        image = ScreenImage.from_pil(_blank(1700, 900))
        image.logical_width = logical_width
        _, quartz = request_for({"max_width": 720}, image)
        data = quartz.CFDataCreate.call_args.args[1]
        return Image.open(io.BytesIO(data)).width

    assert width_read(None) == 720  # a phone screenshot, as before
    assert width_read(1700) == 1700  # a Mac window
    assert width_read(600) == 1200  # two pixels for each point


@pytest.mark.parametrize(
    "text",
    [
        "سلام، فردا ساعت پنج", "Weekly notes", "Save (2)", "(2) Save", "a) First", "$12.99",
        "5¢ each", "10:30 PM", "•••• 4242", "#garden", "Home | About", "C:\\Users\\rosa", "OK",
        "€5", "-5°", "1/2", "Terms & Conditions", "user_name", "Example™", "...",
    ],
)
def test_ordinary_labels_are_text(text: str) -> None:
    assert reads_as_text(text, 0.3) and reads_as_text(text, None)


@pytest.mark.parametrize("text", [")IgJk¢ (", "a%&*/!", "¬Xq§ lo", "{~kI"])
def test_guessed_letters_are_not(text: str) -> None:
    assert not reads_as_text(text, 0.3)


def test_junk_is_neither_an_element_nor_a_controls_name() -> None:
    boxes = [
        TextBox(")IgJk¢ (", (10, 10, 90, 30), 0.3),
        TextBox("Garden club", (10, 50, 90, 70), 1.0),
    ]
    assert [el.text for el in merge_vision([], boxes)] == ["Garden club"]
    (button,) = merge_vision([DetBox((0, 0, 100, 40), None, True, 0.9)], boxes[:1])
    assert button.text is None


def element(ident: int, text: str, source: Source = Source.hierarchy, **extra) -> Element:
    return Element(
        id=ident, type="StaticText", text=text, bounds=(0, 0, 400, 60), center=(200, 30),
        source=source, **extra,
    )


def test_a_persian_reading_spelled_the_arabic_way_is_the_same_text() -> None:
    known = element(0, "گروه آشپزی خانگی، قیمت ۱۲۰۰ تومان")
    same = [element(1, "كروه آشيزى خانكى", Source.ocr), element(2, "قيمت ١٢٠٠ تومان", Source.ocr)]
    other = [element(3, "كتابخانه محله", Source.ocr), element(4, "قيمت ١٣٠٠ تومان", Source.ocr)]
    kept = drop_redundant_ocr([known, *same, *other])
    assert [el.id for el in kept] == [0, 3, 4]


@pytest.mark.parametrize(
    ("needle", "haystack", "same"),
    [
        ("talktoalpersonalities", "xxtalktoaipersonalitiesyy", True),
        ("talktoalpersonalities", "somethingelseentirelyhere", False),
        ("order12345now", "order12346now", False),
        ("aabbccdd", "ddccbbaa", False),
        ("abcdef", "abc", False),
    ],
)
def test_the_sliding_comparison_keeps_its_verdicts(needle: str, haystack: str, same: bool) -> None:
    assert _near_contained(needle, haystack) is same


def test_a_screen_of_repeated_rows_is_compared_once(tmp_path, monkeypatch) -> None:
    """Every ambiguous row used to compare all readings with all rows again: 12 s a screen."""
    from android_ui_analyser import selectors

    calls = []
    original = selectors.drop_redundant_ocr
    monkeypatch.setattr(
        selectors, "drop_redundant_ocr", lambda els: calls.append(1) or original(els)
    )
    rows = [element(index, "Same row") for index in range(30)]
    store = HandleStore(tmp_path, TargetRef("neutral", "one"), "scope")
    published = store.assign(rows, app="example", surface=None)
    assert all(el.id_reusable is False and el.selector for el in published)
    assert len(calls) == 1

    long_text = "کتابخانه محله برنامه تازه دارد " * 30
    screen = [element(i, long_text + str(i)) for i in range(120)]
    readings = [element(500 + i, "Unrelated reading number", Source.ocr) for i in range(30)]
    started = time.monotonic()
    original([*screen, *readings])
    assert time.monotonic() - started < 5


@on_a_mac
def test_vision_reads_persian_and_english_together() -> None:
    AppKit = pytest.importorskip("AppKit")
    lines = ["قیمت هزار تومان است", "کتابخانه محله", "Garden club news"]
    width, height = 900, 200
    canvas = AppKit.NSBitmapImageRep.alloc()
    canvas = canvas.initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
        None, width, height, 8, 4, True, False, AppKit.NSDeviceRGBColorSpace, 0, 0
    )
    context = AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(canvas)
    AppKit.NSGraphicsContext.saveGraphicsState()
    try:
        AppKit.NSGraphicsContext.setCurrentContext_(context)
        AppKit.NSColor.whiteColor().set()
        AppKit.NSRectFill(((0, 0), (width, height)))
        style = {
            AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_(24),
            AppKit.NSForegroundColorAttributeName: AppKit.NSColor.blackColor(),
        }
        for index, line in enumerate(lines):
            text = AppKit.NSString.stringWithString_(line)
            text.drawAtPoint_withAttributes_((60, height - 55 - index * 55), style)
    finally:
        AppKit.NSGraphicsContext.restoreGraphicsState()
    png = canvas.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    boxes = AppleVisionOcrProvider({"max_width": 0}).recognize(
        ScreenImage(bytes(png), width=width, height=height)
    )
    if not boxes:
        pytest.skip("Vision gave no reading on this host")
    known = element(0, " ".join(lines)).model_copy(update={"bounds": (0, 0, width, height)})
    readings = [
        Element(id=i + 1, type="Text", text=box.text, bounds=box.bounds, center=(0, 0),
                source=Source.ocr)
        for i, box in enumerate(boxes)
    ]
    assert any("\u0600" <= ch <= "\u06ff" for box in boxes for ch in box.text)
    assert drop_redundant_ocr([known, *readings]) == [known]
