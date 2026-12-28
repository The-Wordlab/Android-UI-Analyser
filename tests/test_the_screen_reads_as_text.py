"""``--format text``: enough to understand and act on a screen without a picture."""

from __future__ import annotations

from typing import Any

from android_ui_analyser.element_handles import HandleStore
from android_ui_analyser.platforms.identity import TargetRef
from android_ui_analyser.schema import AnalyzeResult, OutputFormat
from android_ui_analyser.screen_text import render_text


def el(ident: str, kind: str, box: tuple[int, int, int, int], text: str | None = None, **more: Any) -> dict[str, Any]:
    return {"id": f"el:{ident * 4}", "type": kind, "text": text, "bounds": list(box), **more}


def screen(*elements: dict[str, Any], **meta: Any) -> dict[str, Any]:
    return {"screen": {"width": 400, "height": 300, "package": "com.example.boats"},
            "elements": list(elements), "meta": meta}


FORM = screen(
    el("aaaa1111", "Heading", (10, 10, 200, 30), "Paper boats"),
    el("bbbb2222", "Button", (10, 40, 60, 60), "Back", clickable=True, enabled=False),
    el("cccc3333", "Button", (70, 41, 130, 61), "Forward", clickable=True),
    el("dddd4444", "TextField", (10, 80, 200, 100), "Ada", content_desc="Name", clickable=True, focused=True),
    el("eeee5555", "TextField", (10, 110, 200, 130), None, content_desc="Secret", password=True),
    el("ffff6666", "Switch", (210, 80, 260, 100), "Sails", clickable=True, checkable=True, checked=False),
    el("99990000", "Link", (10, 140, 100, 160), "Second page", clickable=True),
    el("88887777", "StaticText", (12, 142, 98, 158), "Second page"),
    el("77776666", "Group", (0, 0, 400, 300)),
    el("66665555", "List", (0, 170, 400, 300), "Boats", scrollable=True),
    el("55554444", "ocr", (10, 180, 90, 200), "Kite", source="ocr"),
    known_screen="boats",
)


def test_a_screen_reads_from_top_to_bottom_with_kind_state_and_short_id() -> None:
    assert (render_text(FORM) or "").splitlines() == [
        "# boats · com.example.boats · 400x300",
        "## Paper boats",
        "[button: disabled] Back el:bbbb222  [button] Forward el:cccc333",
        "[field: focus] Ada (Name) el:dddd444  [switch: off] Sails el:ffff666",
        "[password] Secret el:eeee555",
        "[link] Second page el:9999000",
        "[list] Boats scrolls el:6666555",
        "~Kite",
    ]


def test_a_caption_and_a_second_reading_are_not_repeated() -> None:
    text = render_text(screen(
        el("aaaa1111", "StaticText", (10, 10, 50, 20), "Name:"),
        el("bbbb2222", "TextField", (60, 8, 200, 24), "Bo", content_desc="Name"),
        el("cccc3333", "StaticText", (10, 40, 80, 56), "Waiting"),
        el("dddd4444", "ocr", (11, 41, 79, 55), "waiung", source="ocr"),
        el("eeee5555", "ocr", (11, 90, 79, 105), "Drawn only", source="ocr"),
    )) or ""
    assert text.splitlines()[1:] == ["[field] Bo (Name) el:bbbb222", "Waiting", "~Drawn only"]


def test_ids_grow_until_they_are_unique_and_a_shaky_one_gives_its_selector() -> None:
    twins = screen(
        {**el("aaaa1111", "Button", (0, 0, 10, 10), "A", clickable=True), "id": "el:aaaaaaaa1" + "0" * 23},
        {**el("aaaa1111", "Button", (0, 20, 10, 30), "B", clickable=True), "id": "el:aaaaaaaa2" + "0" * 23},
        el("cccc3333", "Button", (0, 40, 10, 50), "Row", clickable=True, id_reusable=False,
           selector={"text": "Row", "index": 1}),
    )
    text = render_text(twins) or ""
    assert "A el:aaaaaaaa1" in text and "B el:aaaaaaaa2" in text
    assert '[button] Row --text "Row" --index 1' in text


def test_an_action_says_what_changed_before_the_screen() -> None:
    text = render_text({
        "ok": True, "action": "tap", "detail": None, "hint": None,
        "change": {"text_added": ["Done"], "text_removed": ["Waiting"], "changed": True},
        "observation": FORM,
    }) or ""
    assert text.startswith('ok tap\nchanged: new "Done"; gone "Waiting"\n# boats')
    failed = render_text({"ok": False, "action": "do", "detail": "stopped at step 2 of 3"}) or ""
    assert failed == "FAILED do stopped at step 2 of 3"


def test_warnings_and_long_text_are_never_dropped_silently() -> None:
    text = render_text(screen(el("aaaa1111", "StaticText", (0, 0, 9, 9), "x" * 700), stale_risk="old")) or ""
    assert "! stale risk: old" in text and "(+100 letters)" in text
    assert "nothing to read here" in (render_text(screen()) or "")


def test_known_routes_saved_flows_and_questions_stay_visible() -> None:
    text = render_text(screen(suggested_gotos=["goto harbour"], flows=["sail_home"],
                              ask={"id": "q1", "q": "What is this?", "how": "--answers"})) or ""
    assert "# goto: harbour" in text and "# flows: sail_home" in text and "# aua asks: What" in text


def test_a_browser_shows_its_page_first_and_its_tabs_as_a_number() -> None:
    text = render_text(screen(
        el("aaaa1111", "RadioButton", (0, 0, 80, 20), "Boats", clickable=True, checkable=True, checked=True),
        el("bbbb2222", "RadioButton", (80, 0, 160, 20), "Private tab", clickable=True, checkable=True, checked=False),
        el("cccc3333", "Button", (0, 22, 30, 38), "Reload", clickable=True),
        el("dddd4444", "WebArea", (0, 40, 400, 300), "Boats"),
        el("eeee5555", "Button", (5, 50, 300, 120), "group", clickable=True),
        el("ffff6666", "Link", (10, 60, 60, 80), "Kite", clickable=True),
        el("99990000", "Image", (10, 60, 60, 80), "Kite"),
    )) or ""
    assert text.splitlines() == [
        "# Boats · com.example.boats · 400x300", "[link] Kite el:ffff666", "-- browser --", "[button] Reload el:cccc333",
        "2 tabs, this one: Boats",
    ]


def test_what_a_list_holds_follows_it_and_a_row_is_one_line() -> None:
    side = el("aaaa1111", "Outline", (0, 0, 100, 200), "Places", scrollable=True)
    frame = el("bbbb2222", "ScrollArea", (100, 0, 400, 200), None, scrollable=True)
    files = {**el("cccc3333", "Table", (100, 0, 400, 200), "Files", scrollable=True), "parent": frame["id"]}

    def row(ident: str, y: int, name: str, home: dict[str, Any], *cells: str) -> list[dict[str, Any]]:
        x = home["bounds"][0]
        return [
            {**el(ident, "Row", (x, y, x + 100, y + 20), name, clickable=True), "parent": home["id"]},
            *({**el(ident[::-1], "TextField", (x + 10 + 30 * at, y + 2, x + 35 + 30 * at, y + 18), cell),
               "parent": home["id"]} for at, cell in enumerate((name, *cells))),
        ]

    text = render_text(screen(
        side, frame, files, *row("dddd4441", 10, "Desktop", side), *row("eeee5551", 40, "Music", side),
        *row("ffff6661", 11, "a.txt", files, "Today", "4 bytes"), *row("99990001", 41, "b.txt", files, "Monday"),
        el("88887771", "ocr", (5, 180, 25, 190), "000", source="ocr"),
    )) or ""
    assert text.splitlines()[1:] == [
        "[list] Places scrolls el:aaaa111",
        "  [row] Desktop el:dddd444",
        "  [row] Music el:eeee555",
        "[list] Files scrolls el:cccc333",
        "  [row] a.txt | Today | 4 bytes el:ffff666",
        "  [row] b.txt | Monday el:9999000",
    ]


def test_what_only_this_command_answers_is_never_left_out() -> None:
    text = render_text({
        "ok": True, "action": "database-query", "columns": ["id", "name"], "rows_read": 2, "wal": False,
        "found": [{"id": 1, "name": "Kite"}, {"id": 2, "name": "Oar"}], "stdout": "one\n  two\n",
        "empty": None, "caller": {"gap_ms": 4},
    })
    assert text == (
        "ok database-query\ncolumns: 2\n  id\n  name\nrows read: 2\nwal: false\nfound: 2\n"
        '  {"id":1,"name":"Kite"}\n  {"id":2,"name":"Oar"}\nstdout:\none\n  two'
    )
    # With a screen the answer is the screen, and what came with it stays out of the way.
    seen = render_text({"ok": True, "action": "tap", "rows_read": 2, "observation": FORM}) or ""
    assert "rows read" not in seen and "Paper boats" in seen


def test_advice_of_a_failure_is_shown() -> None:
    failed = {"ok": False, "action": "do", "detail": "stopped", "note": "Name it: type hello into Message."}
    assert render_text(failed) == "FAILED do stopped\nnote: Name it: type hello into Message."
    assert render_text({**failed, "ok": True}) == "ok do stopped"


def test_apps_and_their_windows_are_listed() -> None:
    text = render_text({"ok": True, "action": "app-list", "current": None, "apps": [
        {"name": "Boats", "app": "com.example.boats", "running": True, "windows": ["Harbour", "Log"]},
        {"name": "Kites", "app": "com.example.kites", "running": True, "allowed": False},
        {"name": "Sails", "app": "com.example.sails", "running": False},
    ]})
    assert text == (
        "ok app-list 3 found\nBoats  com.example.boats\n  Harbour\n  Log\n"
        "Kites  com.example.kites  (AuA may not use it)\nSails  com.example.sails  (not running)"
    )


def test_found_menu_commands_are_listed() -> None:
    text = render_text({"ok": True, "action": "menu-find", "count": 2, "items": [
        {"path": "File > New", "key": "cmd+n", "enabled": True}, {"path": "Edit > Cut", "enabled": False}]})
    assert text == "ok menu-find 2 found\nFile > New  cmd+n\nEdit > Cut  (off now)"


def test_rows_of_a_list_are_one_line_each() -> None:
    text = render_text({"outcome": "read", "count": 2, "rows": [{"text": "One"}, {"text": "Two"}],
                        "partial": True, "hint": "rows are missing"})
    assert text == "read: 2 rows\nrows are missing\nOne\nTwo"


def test_the_format_belongs_to_the_model_too() -> None:
    result = AnalyzeResult.model_validate({
        "screen": {"width": 10, "height": 10, "package": "a", "source": "hierarchy"}, "elements": [],
        "meta": {"tier_used": "hierarchy", "path": "hierarchy", "duration_ms": 1},
    })
    assert result.render(OutputFormat.text).startswith("# a")


def test_a_short_id_finds_one_element_and_a_wrong_long_one_is_never_corrected(tmp_path) -> None:
    store = HandleStore(tmp_path, TargetRef("macos", "mac"), "scope")
    full = "el:" + "abcdef12" * 4
    store._read = lambda: {"records": {"k": {"handle": full}, "j": {"handle": "el:" + "abcdef99" * 4}}}  # type: ignore[method-assign]
    assert store.expand("el:abcdef12") == full
    assert store.expand("el:abcdef1") == full
    assert store.expand("el:abcde") == "el:abcde"  # too short to mean anything
    assert store.expand(full[:-1] + "0") == full[:-1] + "0"


def test_a_picture_line_across_several_controls_is_kept_only_when_it_says_more() -> None:
    def shown(line: str) -> bool:
        text = render_text(screen(
            el("aaaa1111", "CheckBox", (10, 10, 60, 30), "Loud", checkable=True, checked=True),
            el("bbbb2222", "Button", (200, 10, 260, 30), "Finish", clickable=True),
            el("cccc3333", "Button", (10, 200, 60, 220), "Far", clickable=True),
            el("dddd4444", "ocr", (5, 8, 265, 32), line, source="ocr"),
        )) or ""
        return "~" in text

    assert not shown("~O Loud v Finish")
    assert shown("Loud 3 Finish") and shown("Loud Far Finish") and shown("Loud Green Finish")


def test_a_grade_a_size_or_a_minus_read_from_the_picture_is_kept() -> None:
    def shown(line: str, *beside: tuple[str, tuple[int, int, int, int]]) -> bool:
        parts = [el(f"{i}{i}{i}{i}1111", "Button", box, name, clickable=True) for i, (name, box) in enumerate(beside)]
        return "~" in (render_text(screen(*parts, el("dddd4444", "ocr", (5, 8, 200, 32), line, source="ocr"))) or "")

    assert shown("Grade B", ("Grade", (10, 10, 60, 30))) and shown("Size M", ("Size", (10, 10, 60, 30)))
    assert shown("Balance -5", ("Balance", (10, 10, 60, 30)), ("5", (70, 10, 90, 30)))
    assert shown("Total 5", ("Total", (10, 10, 60, 30)), ("5", (198, 10, 240, 30)))
    assert not shown("Total 5", ("Total", (10, 10, 60, 30)), ("5", (70, 10, 90, 30)))


def test_a_screen_that_cannot_be_read_says_why() -> None:
    text = render_text({
        "ok": True, "action": "do", "detail": "1 of 1 steps done", "observation_present": False,
        "observation_error": "no_target", "note": "Readback unavailable: no running Mac app matches Demo.",
    })
    assert text is not None and "no running Mac app matches Demo" in text


PROGRESS = {
    "completed": 0, "total": 2, "current": {"id": "phase_1", "objective": "open the log"},
    "upcoming": [{"id": "phase_2", "objective": "save a note"}],
    "checkpoint": {
        "cli": '--phase-done phase_1="<observable facts or observation_contract.evidence_id>"',
        "mcp": {"phase_done": {"id": "phase_1", "evidence": "<observable facts or observation evidence_id>"}},
    },
    "next_call": {"cli": "aua tap-and-analyze --text Log", "mcp": {"tool": "tap_and_analyze", "arguments": {"text": "Log"}}},
}


def test_a_new_session_says_the_goal_the_next_call_and_the_screen() -> None:
    started = {
        "ok": True, "goal": "open the log; save a note", "serial": "boat-1", "goal_progress": PROGRESS,
        "recommended_call": {**PROGRESS["next_call"], "reason": "One control fits."},  # type: ignore[dict-item]
        "cleanup_call": {"cli": "aua session finish", "mcp": {"tool": "session_finish", "arguments": {}}},
        "relevant_capabilities": [{"id": "x"}], "emulator_started": False, "virtual_target_started": True,
        "relevant_knowledge": ["The log opens slowly."], "observation": FORM,
    }
    lines = (render_text(started) or "").splitlines()
    assert lines[:10] == [
        "ok session started on boat-1: open the log; save a note",
        "goal: 0 of 2 done. Now phase_1: open the log. Then: save a note",
        'when that is done, add to the next call: --phase-done phase_1="<what the screen shows>"',
        "next: aua tap-and-analyze --text Log  (One control fits.)",
        "at the end: aua session finish",
        "virtual target started: true",
        "relevant knowledge: 1",
        "  The log opens slowly.",
        "# boats · com.example.boats · 400x300",
        lines[9],
    ]
    tools = render_text(started, mcp=True) or ""
    assert 'next: tap_and_analyze {"text":"Log"}' in tools and "aua " not in tools


def test_a_session_that_ends_says_what_was_not_put_back() -> None:
    text = render_text({"ok": True, "verdict": "passed", "resources": {"duration_s": 3}, "cleanup": [
        {"action": "network_restore", "ok": True}, {"action": "lease_release", "ok": False, "error": "gone"},
    ]})
    assert text == (
        "ok session finished: passed\nput back: network restore\n"
        '! NOT put back: {"action":"lease_release","ok":false,"error":"gone"}'
    )


def test_a_question_is_answered_in_a_word() -> None:
    assert render_text({"found": False, "source": "hierarchy", "goal_progress": PROGRESS}) == "no"
    assert render_text({"found": True, "source": "ocr", "text": None}) == "yes"
    assert render_text({"found": True, "source": "ocr", "text": "Kite", "wait_clamped_from_ms": 9000,
                        "wait_ceiling_ms": 5000}) == "yes: Kite\nwaited 5000 ms at most, not 9000"


def test_a_refused_command_keeps_every_reason() -> None:
    text = render_text({"ok": False, "code": "route_unknown", "hint": "Explore.", "goal": "log",
                        "goal_progress": PROGRESS})
    assert text is not None and text.splitlines()[:2] == ["FAILED route_unknown", "hint: Explore."]
    assert "next: aua tap-and-analyze --text Log" in text and text.endswith("goal: log")


def test_a_journey_says_what_is_proven_and_what_comes_next() -> None:
    steps = [
        {"id": "save", "instruction": "Save the note", "status": "completed", "review": None},
        {"id": "look", "instruction": "Open the log", "status": "active", "review": "Is it calm?"},
    ]
    report = {
        "name": "Boats", "verdict": "incomplete", "finished": False, "steps": steps, "constraints": ["Send nothing"],
        "next_call": {"cli": "aua journey record", "executes": False, "mcp": {"tool": "journey_record", "arguments": {}}},
    }
    checked = {"ok": True, "assertions": [{"kind": "assert", "ok": True, "detail": "text:Saved: exists"}],
               "journey": report, "observation": FORM, "goal_progress": PROGRESS}
    lines = (render_text(checked) or "").splitlines()
    assert lines[:4] == ["ok", "ok text:Saved: exists", "journey Boats: incomplete, 1 of 2 steps done",
                         "now look: Open the log"]
    assert lines[4].startswith("then judge: Is it calm?")
    assert lines[5:] == ["keep to: Send nothing", "then call: aua journey record"]
    assert (render_text(checked, mcp=True) or "").endswith("then call: journey_record {}")
    failed = render_text({**checked, "ok": False, "code": "journey_incomplete"}) or ""
    assert failed.startswith("FAILED\n") and "code: journey_incomplete" in failed
    ended = render_text({"ok": True, "verdict": "asserted_pass", "cleanup": [{"action": "lease_release"}],
                         "journey": {**report, "finished": True, "next_call": None, "constraints": []}})
    assert ended == ("ok session finished: asserted_pass\nput back: lease release\n"
                     "journey Boats: incomplete, 1 of 2 steps done")
