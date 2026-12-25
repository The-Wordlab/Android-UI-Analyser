"""Sliders, dates, large text fields and lists that the page draws itself."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser import engine_quick
from android_ui_analyser.errors import DeviceError, UsageError
from android_ui_analyser.platforms.web_tools import PlaywrightLauncher, WebLaunchOptions
from android_ui_analyser.platforms.web_tree import normalize


def _types(*nodes: dict[str, Any]) -> list[str]:
    import json

    rows = [{"bounds": [0, 30 * i, 50, 30 * i + 20], "visible": True, "clickable": True, "text": f"t{i}", **node}
            for i, node in enumerate(nodes)]
    return [el.type for el in normalize(json.dumps({"format": "aua-web-dom/1", "nodes": rows}), (400, 400)).elements]


def test_a_large_text_field_is_a_field_and_not_a_button() -> None:
    assert _types({"tag": "textarea"}, {"tag": "div", "role": "textbox"}, {"tag": "input", "role": "textbox"}) == [
        "TextArea", "TextArea", "TextField",
    ]


def test_a_list_drawn_by_the_page_is_opened_and_tapped(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    class Engine:
        platform = SimpleNamespace(supports=lambda name: name == "ui.select")
        config = SimpleNamespace(memory=SimpleNamespace(destructive_labels=[]))
        code = "not_a_native_select"

        def select_option(self, **how: Any) -> None:
            raise UsageError("not a select", code=self.code)

        def tap(self, **how: Any) -> None:
            calls.append(how["selector"]["text"])

    engine: Any = Engine()
    step = engine_quick.QuickStep("pick", "Oslo", "Port")
    engine_quick._pick(engine, step, engine_quick._Guard(engine, False), 0)
    assert calls == ["Port", "Oslo"]
    engine.code = "usage"  # a real list without that choice is not tapped
    with pytest.raises(UsageError):
        engine_quick._pick(engine, step, engine_quick._Guard(engine, False), 0)
    assert calls == ["Port", "Oslo"]


@pytest.fixture(scope="module")
def page(tmp_path_factory: pytest.TempPathFactory) -> Any:
    pytest.importorskip("playwright.sync_api")
    path: Path = tmp_path_factory.mktemp("harder") / "index.html"
    path.write_text("""<!doctype html><style>*{margin:0}body>*{display:block;height:30px;width:200px}</style>
        <input id=speed type=range min=0 max=10 value=3>
        <div id=drawn role=slider tabindex=0 aria-valuenow=2 aria-valuemin=0 aria-valuemax=9
          onkeydown="let n=+this.getAttribute('aria-valuenow')+({ArrowRight:1,ArrowLeft:-1}[event.key]||0);
                     this.setAttribute('aria-valuenow',Math.max(0,Math.min(9,n)))">drawn</div>
        <input id=word><input id=day type=date max=2030-01-01>
        <input id=big type=range min=0 max=2000000 value=3>
        <div id=mirror role=slider tabindex=0 aria-valuenow=4
          onkeydown="let n=+this.getAttribute('aria-valuenow')+({ArrowRight:-1,ArrowLeft:1}[event.key]||0);
                     this.setAttribute('aria-valuenow',Math.max(0,Math.min(9,n)))">mirror</div>
        <div id=numb role=slider aria-valuenow=4>numb</div>""")
    try:
        conn = PlaywrightLauncher().launch(path.as_uri(), WebLaunchOptions(browser="chromium"))
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip("Playwright chromium unavailable")
        raise
    try:
        yield conn
    finally:
        conn.close()


def _value(page: Any, name: str) -> str:
    script = f"(e => e.value ?? e.getAttribute('aria-valuenow'))(document.getElementById('{name}'))"
    return page._call(lambda: page._page.evaluate(script))


def test_a_slider_is_set_and_an_impossible_value_is_refused(page: Any) -> None:
    speed, drawn = SimpleNamespace(bounds=(0, 0, 200, 30)), SimpleNamespace(bounds=(0, 30, 200, 60))
    page.adjust(speed, 7)
    page.adjust(drawn, 6)
    assert (_value(page, "speed"), _value(page, "drawn")) == ("7", "6")
    page.adjust(drawn, 1)
    assert _value(page, "drawn") == "1"
    for slider, wrong in ((speed, 40), (drawn, 40), (drawn, 2.5)):
        with pytest.raises(UsageError):
            page.adjust(slider, wrong)
    assert _value(page, "speed") == "7"
    with pytest.raises(UsageError):
        page.adjust(SimpleNamespace(bounds=(0, 60, 200, 90)), 1)  # a text field


def test_a_date_goes_in_whole_and_a_wrong_one_says_how(page: Any) -> None:
    page._call(lambda: page._page.focus("#day"))
    assert page.type_whole("2027-03-04") is True
    assert _value(page, "day") == "2027-03-04"
    for text in ("4 March", "2027-13-40", "2031-01-01"):
        with pytest.raises(UsageError) as wrong:
            page.type_whole(text)
        assert "2027-03-04" in str(wrong.value.hint) and _value(page, "day") == "2027-03-04"
    page._call(lambda: page._page.focus("#word"))
    assert page.type_whole("4 March") is False
    page.type_text("4 March")
    assert _value(page, "word") == "4 March"


def test_a_date_that_does_not_fit_leaves_the_old_one_alone() -> None:
    from android_ui_analyser.platforms.web_runtime import WebRuntime

    log: list[str] = []

    class Connection:
        def type_whole(self, text: str) -> bool:
            log.append("whole")
            if text == "4 March":
                raise UsageError("does not take it")
            return text == "2027-03-04"

        def clear_text(self) -> None:
            log.append("clear")

        def type_text(self, text: str) -> None:
            log.append("type")

    runtime = WebRuntime.__new__(WebRuntime)
    runtime._connection = Connection()  # type: ignore[assignment]
    with pytest.raises(UsageError):
        runtime.send_text("4 March")
    runtime.send_text("2027-03-04")
    assert log == ["whole", "whole"]
    runtime.send_text("plain")
    assert log[2:] == ["whole", "clear", "type"]


def test_big_numbers_mirrored_sliders_and_ones_without_keys(page: Any) -> None:
    def at(name: str) -> Any:
        box = page._call(lambda: page._page.evaluate(
            f"(r => [r.left, r.top, r.right, r.bottom])(document.getElementById('{name}').getBoundingClientRect())"
        ))
        return SimpleNamespace(bounds=tuple(round(edge) for edge in box))

    page.adjust(at("big"), 1500001)
    assert _value(page, "big") == "1500001"
    for wanted in (7, 1):
        page.adjust(at("mirror"), wanted)
        assert _value(page, "mirror") == str(wanted)
    page.adjust(at("drawn"), 5)  # it keeps the keyboard
    with pytest.raises(UsageError):
        page.adjust(at("numb"), 6)
    assert _value(page, "drawn") == "5"
