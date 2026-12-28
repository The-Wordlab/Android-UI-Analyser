"""A screen as plain text, in the order a person reads it.

An agent that reads this needs no picture and no second look: what stands side by side is on one
line, every control says what kind it is and what state it is in, and carries a short id that
any action takes. Names of fields, brackets and default values cost tokens and say nothing, so
they are left out.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

_LONG = 600  # letters of one element
_SHORT_ID = 7
_KINDS = (
    ("password", "password"),
    ("textfield", "field"), ("textarea", "field"), ("searchfield", "field"), ("edittext", "field"),
    ("datefield", "date"), ("timefield", "time"), ("incrementor", "number"), ("stepper", "number"),
    ("combobox", "choice"), ("popupbutton", "choice"), ("spinner", "choice"), ("select", "choice"),
    ("radio", "option"), ("checkbox", "check"), ("switch", "switch"), ("toggle", "switch"),
    ("link", "link"), ("heading", "heading"), ("tab", "tab"),
    ("disclosuretriangle", "fold"), ("row", "row"), ("image", "image"), ("slider", "slider"),
    ("button", "button"),  # also when it is disabled and cannot be pressed
)
_NAMELESS = frozenset({"", "group", "button", "image", "generic", "cell", "row"})
_TOLD = frozenset({  # printed by name elsewhere, or no answer at all
    "schema_version", "items", "count", "apps", "failed_step", "next_steps", "unmet", "unconfirmed",
    "annotation_warnings",
})
_PLUMBING = frozenset({"ok", "goal_progress", "observation", "observation_contract", "caller", "session_id"})
_SESSION = _PLUMBING | {
    "goal", "serial", "package", "current_screen", "observation_note", "recommended_call", "warnings",
    "relevant_capabilities", "aua_version", "goal_hash", "owner", "cleanup", "cleanup_call", "animations",
    "lease_waited_ms", "journey",
}
_JOURNEY = _PLUMBING | {"assertions", "hint", "journey", "recommended_call"}
_FINISHED = _PLUMBING | {
    "verdict", "hint", "cleanup", "finished", "terminated", "summary", "resources", "review", "full_review_call",
    "journey",
}
_QUESTION = _PLUMBING | {
    "found", "source", "bounds", "text", "hint", "wait_clamped_from_ms", "wait_ceiling_ms", "wait_ceiling_mode",
}
_REFUSAL = _PLUMBING | {"code", "hint", "finished", "terminated", "summary", "full_review_call"}
_EVIDENCE = re.compile(r"<observable facts[^>]*>")
Box = tuple[int, int, int, int]


def _said(value: Any) -> str:
    return " ".join(str(value or "").split())


def _kind(el: dict[str, Any]) -> str | None:
    """What it is, in one word, or None for plain text."""
    name = str(el.get("type") or "").rsplit(".", 1)[-1].casefold()
    if el.get("password"):
        return "password"
    if el.get("scrollable"):
        return "page" if _is_page(el) else "list"
    for part, kind in _KINDS:
        whole = kind in {"heading", "image", "tab", "row"}  # these words hide in other names
        if (name == part if whole else part in name) and not (kind == "image" and el.get("clickable")):
            return kind
    if el.get("checkable"):
        return "check"
    return "button" if el.get("clickable") or el.get("long_clickable") else None


def _state(el: dict[str, Any]) -> str:
    words = []
    if el.get("indeterminate"):
        words.append("partly on")
    elif el.get("checkable") and el.get("checked") is not None:
        names = ("open", "closed") if _kind(el) == "fold" else ("on", "off")
        words.append(names[0] if el["checked"] else names[1])
    for key, word in (("selected", "selected"), ("focused", "focus"), ("busy", "busy"),
                      ("pointer_blocked", "covered")):
        if el.get(key):
            words.append(word)
    if el.get("enabled") is False:
        words.append("disabled")
    return " ".join(words)


def _box(el: dict[str, Any]) -> Box:
    x1, y1, x2, y2 = el.get("bounds") or (0, 0, 0, 0)
    return int(x1), int(y1), int(x2), int(y2)


def _inside(inner: Box, outer: Box) -> bool:
    return (
        inner[0] >= outer[0] - 3 and inner[1] >= outer[1] - 3
        and inner[2] <= outer[2] + 3 and inner[3] <= outer[3] + 3
    )


def _beside(a: Box, b: Box, reach: int = 40) -> bool:
    return (
        a[0] - reach <= b[2] and b[0] - reach <= a[2] and a[1] - reach <= b[3] and b[1] - reach <= a[3]
    )


def _covers(outer: Box, inner: Box) -> bool:
    wide = min(outer[2], inner[2]) - max(outer[0], inner[0])
    tall = min(outer[3], inner[3]) - max(outer[1], inner[1])
    area = max(1, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    # A whole panel with a name says nothing about the words drawn inside it.
    close = outer[3] - outer[1] <= 2.5 * max(1, inner[3] - inner[1])
    return close and wide > 0 and tall > 0 and wide * tall >= 0.6 * area


def _short_ids(elements: Sequence[dict[str, Any]]) -> dict[int, str]:
    """The shortest form of each published id that is still unique on this screen."""
    full = [str(el.get("handle") or el.get("id") or "") for el in elements]
    found: dict[int, str] = {}
    for index, name in enumerate(full):
        if not name.startswith("el:"):
            found[index] = name
            continue
        size = 3 + _SHORT_ID
        while size < len(name) and sum(other.startswith(name[:size]) for other in full) > 1:
            size += 2
        found[index] = name[:size]
    return found


def _once(text: str) -> str:
    """An icon and its caption often say the same word twice: "Home Home"."""
    words = text.split(" ")
    half = len(words) // 2
    return " ".join(words[:half]) if len(words) % 2 == 0 and words[:half] == words[half:] else text


def _spoken(el: dict[str, Any]) -> str:
    text, desc = _once(_said(el.get("text"))), _once(_said(el.get("content_desc")))
    if desc and desc.casefold() not in text.casefold():
        text = f"{text} ({desc})" if text else desc
    if len(text) > _LONG:
        text = f"{text[:_LONG]}… (+{len(text) - _LONG} letters)"
    return text


_TOKEN = re.compile(r"[-+−$€£]*\d[\d.,:/]*%?|\w+")


def _retold(text: str, box: Box, spoken: Sequence[tuple[str, Box]]) -> bool:
    """Whether a line read from the picture only repeats the controls drawn along that line."""
    words = _TOKEN.findall(text.casefold())
    # A drawn ring reads as a leading O and an arrow as a v. Any other letter can be a grade or a size.
    if words[:1] == ["o"]:
        words = words[1:]
    said: Counter[str] = Counter()
    for other, place in spoken:
        wide = min(place[2], box[2]) - max(place[0], box[0])
        tall = min(place[3], box[3]) - max(place[1], box[1])
        if 2 * wide >= place[2] - place[0] and 2 * tall >= min(place[3] - place[1], box[3] - box[1]) > 0:
            said.update(_TOKEN.findall(other))
    drawn = Counter(word for word in words if word != "v" or "v" in said)
    return bool(drawn) and drawn <= said


def _shown(elements: Sequence[dict[str, Any]]) -> list[tuple[int, dict[str, Any], str, str | None]]:
    """What is worth a word: no empty containers, and no text that its own control says already."""
    rows = [(index, el, _spoken(el), _kind(el)) for index, el in enumerate(elements)]
    controls = [(text.casefold(), _box(el)) for _, el, text, kind in rows if kind and kind != "list"]
    names = [
        (_said(el.get(key)).casefold(), _box(el))
        for _, el, _, kind in rows if kind and kind != "list" for key in ("text", "content_desc")
    ]
    published = [
        _box(el) for _, el, text, _ in rows if text and el.get("source") != "ocr" and "\ufffd" not in text
        and not el.get("scrollable")
    ]
    spoken = [(text.casefold(), _box(el)) for _, el, text, _ in rows if text and el.get("source") != "ocr"]
    kept = []
    seen: list[tuple[str, Box]] = []
    for index, el, text, kind in rows:
        box = _box(el)
        if kind in {"button", "row"} and text.casefold() in _NAMELESS and any(
            _inside(other, box) and other != box for _, other in controls
        ):
            continue  # a wrapper around controls that are listed themselves
        if kind in {"image", "link", "button"} and text:
            # A picture, its link and its frame often say the same three times in one place.
            if any(text.casefold() == said and (_inside(box, outer) or _inside(outer, box))
                   for said, outer in seen):
                continue
            if kind == "image" and any(
                text.casefold() in said and _inside(box, outer) for said, outer in controls
            ):
                continue
            seen.append((text.casefold(), box))
        if _is_page(el):
            continue
        if kind is None:
            if not text:
                continue
            words = text.casefold()
            if any(words in said and _inside(box, outer) for said, outer in controls):
                continue
            if any(words.rstrip(":* ") == name and _beside(box, outer) for name, outer in names):
                continue  # the caption of a field that says its own name
            if el.get("source") == "ocr" and (
                any(_covers(outer, box) for outer in published)
                or _retold(text, box, spoken)
                or not any(ch.isalnum() and ch not in "0O" for ch in text)  # drawn dots and lines
            ):
                continue  # a second reading of what the app says itself
        kept.append((index, el, text, kind))
    return kept


def _lines(
    shown: Sequence[tuple[int, dict[str, Any], str, str | None]],
) -> list[list[tuple[int, dict[str, Any], str, str | None]]]:
    """Group what stands side by side, from top to bottom and left to right."""
    lines: list[tuple[Box, list[tuple[int, dict[str, Any], str, str | None]]]] = []
    for item in sorted(shown, key=lambda entry: (_box(entry[1])[1], _box(entry[1])[0])):
        box = _box(item[1])
        height = box[3] - box[1]
        if item[3] != "list" and height > 0:
            for at in range(len(lines) - 1, max(-1, len(lines) - 6), -1):
                other, members = lines[at]
                tall = other[3] - other[1]
                shared = min(box[3], other[3]) - max(box[1], other[1])
                if (
                    members[0][3] != "list"
                    and shared >= 0.6 * min(height, tall)
                    and max(height, tall) <= 2.5 * min(height, tall)
                    and all(
                        box[0] >= _box(member[1])[2] - 3 or box[2] <= _box(member[1])[0] + 3
                        for member in members
                    )
                ):
                    members.append(item)
                    break
            else:
                lines.append((box, [item]))
        else:
            lines.append((box, [item]))
    return [sorted(members, key=lambda entry: _box(entry[1])[0]) for _, members in lines]


def _blocks(
    elements: Sequence[dict[str, Any]], shown: Sequence[tuple[int, dict[str, Any], str, str | None]]
) -> list[tuple[int, list[tuple[int, dict[str, Any], str, str | None]]]]:
    """Lines with their depth. What a list holds follows the list, not whatever stands beside it."""
    by_id = {el.get("id"): el for el in elements}
    lists = {id(item[1]) for item in shown if item[3] == "list"}

    def home(el: dict[str, Any]) -> int | None:
        box, seen = _box(el), set()
        parent = by_id.get(el.get("parent"))
        while parent is not None and id(parent) not in seen:
            seen.add(id(parent))
            outer = _box(parent)
            middle = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
            # Some adapters guess the parent from the column, so it must really hold the element.
            if id(parent) in lists and outer[0] <= middle[0] <= outer[2] and outer[1] <= middle[1] <= outer[3]:
                return id(parent)
            parent = by_id.get(parent.get("parent"))
        return None

    held: dict[int | None, list[tuple[int, dict[str, Any], str, str | None]]] = {}
    for item in shown:
        held.setdefault(home(item[1]), []).append(item)
    out: list[tuple[int, list[tuple[int, dict[str, Any], str, str | None]]]] = []

    def add(owner: int | None, depth: int) -> None:
        for line in _lines(held.pop(owner, [])):
            single = line[0]
            nameless = single[3] == "list" and not single[2]
            inside = id(single[1]) if single[3] == "list" else None
            if nameless and len(held.get(inside, [])) == 1 and held[inside][0][3] == "list":
                add(inside, depth)  # a frame around one list is not a second list
                continue
            out.append((depth, line))
            if inside is not None:
                add(inside, depth + 1)

    add(None, 0)
    for owner in list(held):
        add(owner, 0)
    return out


def _in_one_row(
    shown: Sequence[tuple[int, dict[str, Any], str, str | None]],
) -> list[tuple[int, dict[str, Any], str, str | None]]:
    """A table row with its cells as one entry: name, date, size."""
    rows = [(at, _box(item[1])) for at, item in enumerate(shown) if item[3] == "row"]
    cells: dict[int, list[tuple[int, str]]] = {}
    gone = set()
    for at, item in enumerate(shown):
        if item[3] not in {None, "field", "image"} or item[1].get("source") == "ocr" or not item[2]:
            continue
        box = _box(item[1])
        for row, outer in rows:
            # The arrow of a folder stands in its row but is pressed on its own.
            if _inside(box, outer):
                gone.add(at)
                if item[2].casefold() not in shown[row][2].casefold():
                    cells.setdefault(row, []).append((box[0], item[2]))
                break
    return [
        (item[0], item[1], " | ".join([item[2], *(text for _, text in sorted(cells.get(at, [])))]), item[3])
        for at, item in enumerate(shown) if at not in gone
    ]


def _phrase(item: tuple[int, dict[str, Any], str, str | None], ids: dict[int, str]) -> str:
    index, el, text, kind = item
    if kind is None:
        return ("~" if el.get("source") == "ocr" else "") + text
    if kind == "heading":
        return f"## {text}"
    label = text or _said(el.get("resource_id")).rsplit("/", 1)[-1] or "no name"
    state = _state(el)
    more = " scrolls" if kind == "list" else ""
    return f"[{kind}{': ' + state if state else ''}] {label}{more} {_address(el, ids[index])}".rstrip()


def _address(el: dict[str, Any], short: str) -> str:
    """How an action names it: a short id, or a selector where no id can last."""
    selector = el.get("selector")
    if el.get("id_reusable") is False:
        if not isinstance(selector, dict):
            return ""
        return " ".join(f"--{key} {json.dumps(value, ensure_ascii=False)}" for key, value in selector.items())
    return short


def screen_lines(payload: dict[str, Any], told: Sequence[str] = ()) -> list[str]:
    """One observation: a title line, what to know about it, then the screen."""
    screen, meta = payload.get("screen") or {}, payload.get("meta") or {}
    elements = [el for el in payload.get("elements") or [] if isinstance(el, dict)]
    title = next((_said(el.get("text")) for el in elements if _is_page(el)), "")
    # The window's own title is a better name than one that AuA made up for its map.
    named = _said(meta.get("known_screen")) if not meta.get("window_title") else ""
    title = "" if title == "page" else title
    head = [named, title or _said(meta.get("window_title")), _said(screen.get("package"))]
    size = f"{screen.get('width')}x{screen.get('height')}" if screen.get("width") else ""
    out = ["# " + " · ".join(part for part in (*head, size) if part)]
    for key in ("stale_risk", "screen_moved", "arrival_state"):
        value = meta.get(key)
        if value and not isinstance(value, (dict, list)) and key not in told:
            out.append(f"! {key.replace('_', ' ')}: {_said(value).split('. ')[0]}")
    if meta.get("lossy_hint"):
        out.append(f"! {_said(meta['lossy_hint'])}")
    if meta.get("read_was_cut"):
        out.append("! this window holds more than one read can take, so some of it is missing here")
    from .projection import offers

    out += offers(meta)
    ids = _short_ids(elements)
    shown = _shown(elements)
    page, frame = _page(elements), []
    if page is not None:
        frame = [item for item in shown if not _inside(_box(item[1]), page)]
        shown = [item for item in shown if _inside(_box(item[1]), page)]
    lines = _blocks(elements, _in_one_row(shown))
    out += ["  " * depth + "  ".join(_phrase(item, ids) for item in line) for depth, line in lines]
    if frame:
        out += _browser_lines(frame, ids)
    if not lines:
        out.append("(nothing to read here)")
    return out


def _is_page(el: dict[str, Any]) -> bool:
    return str(el.get("type") or "").casefold() == "webarea"


def _page(elements: Sequence[dict[str, Any]]) -> Box | None:
    """Where a browser window shows its page, when the page is part of the tree."""
    boxes = [_box(el) for el in elements if _is_page(el)]
    return max(boxes, key=lambda box: (box[2] - box[0]) * (box[3] - box[1]), default=None)


def _browser_lines(
    frame: Sequence[tuple[int, dict[str, Any], str, str | None]], ids: dict[int, str]
) -> list[str]:
    """The browser around the page: its controls in brief, and its tabs as a number."""
    tabs = [item for item in frame if item[3] in {"option", "tab"}]
    rest = [item for item in frame if item[3] in {"button", "field", "choice"} and item[2]
            and not any(_inside(_box(item[1]), _box(tab[1])) for tab in tabs)]
    out = ["-- browser --", "  ".join(_phrase(item, ids) for line in _lines(rest) for item in line)]
    if tabs:
        current = [text for _, el, text, _ in tabs if el.get("selected") or el.get("checked")]
        out.append(f"{len(tabs)} tabs" + (f", this one: {current[0]}" if current else ""))
    return out


def _quoted(words: Any, most: int) -> str:
    known = [_said(word) for word in words or ()]
    more = f" and {len(known) - most} more" if len(known) > most else ""
    return ", ".join(f'"{word[:80]}"' for word in known[:most]) + more


def _verdict(data: dict[str, Any]) -> list[str]:
    ok = data.get("ok")
    head = ("ok" if ok else "FAILED") if ok is not None else "result"
    out = [" ".join(part for part in (head, _said(data.get("action")), _said(data.get("detail"))) if part)]
    change = data.get("change")
    if isinstance(change, dict):
        parts = []
        new, gone = (
            [_once(_said(word)) for word in change.get(key) or ()] for key in ("text_added", "text_removed")
        )
        if fresh := [word for word in new if word not in gone]:
            parts.append(f"new {_quoted(fresh, 10)}")
        if lost := [word for word in gone if word not in new]:
            parts.append(f"gone {_quoted(lost, 4)}")
        if parts:
            out.append("changed: " + "; ".join(parts))
        elif change.get("changed") is False and data.get("action") != "do":
            out.append("changed: nothing")
        elif change.get("changed") is None and change.get("node_count_before") is not None:
            out.append("changed: not known, words in the picture were read only once")
    if data.get("observation_error") and data.get("note"):
        out.append(f"! {_said(data['note'])}")
    elif ok is False and data.get("note") and not str(data["note"]).startswith("No separate analyze"):
        out.append(f"note: {_said(data['note'])}")
    awaited = data.get("await_outcome")
    if awaited:
        out.append(f"until: {_said(awaited)}")
    for key in ("failed_step", "next_steps", "unmet", "unconfirmed", "hint", "stale_risk",
                "observation_error"):
        value = data.get(key)
        if isinstance(value, (list, tuple)):
            value = "; ".join(_said(entry) for entry in value)
        if value and not isinstance(value, dict):
            words = _said(value)
            out.append(f"{key.replace('_', ' ')}: {words.split('. ')[0] if key == 'stale_risk' else words}")
    for warning in data.get("annotation_warnings") or ():
        out.append(f"warning: {_said(warning.get('message') if isinstance(warning, dict) else warning)}")
    logs = data.get("app_logs")
    if isinstance(logs, dict) and logs.get("errors"):
        out.append(f"app errors: {_said(logs['errors'])[:_LONG]}")
    return out


def _call(call: Any, mcp: bool) -> str:
    """A suggested next call, in the words of the one who reads it."""
    if not isinstance(call, dict) or call.get("executes") is False:
        return ""  # advice to look around is no call
    if not mcp:
        return _said(call.get("cli"))
    tool = call.get("mcp") or {}
    return f"{tool.get('tool')} {_json(tool.get('arguments') or {})}" if tool.get("tool") else ""


def _goal(progress: Any, mcp: bool) -> list[str]:
    """How far the goal is, and how to say that a part of it is done."""
    if not isinstance(progress, dict) or not isinstance(current := progress.get("current"), dict):
        return []
    later = "; ".join(_said(phase.get("objective")) for phase in progress.get("upcoming") or ())
    out = [
        f"goal: {progress.get('completed', 0)} of {progress.get('total', 1)} done. "
        f"Now {_said(current.get('id'))}: {_said(current.get('objective'))}" + (f". Then: {later}" if later else "")
    ]
    checkpoint = progress.get("checkpoint") or {}
    if checkpoint.get("cli"):
        said = _json(checkpoint.get("mcp")) if mcp else checkpoint["cli"]
        said = _EVIDENCE.sub("<what the screen shows>", said)  # the evidence id is not in the text
        out.append(f"when that is done, add to the next call: {said}")
    return out


def _journey(report: Any, mcp: bool) -> list[str]:
    """The steps of an authored journey: what is proven, and what comes next."""
    if not isinstance(report, dict) or not isinstance(report.get("steps"), list):
        return []
    steps = report["steps"]
    done = [step for step in steps if step.get("status") == "completed"]
    out = [f"journey {_said(report.get('name'))}: {_said(report.get('verdict'))}, {len(done)} of {len(steps)} steps done"]
    current = next((step for step in steps if step.get("status") != "completed"), None)
    if current is not None and not report.get("finished"):
        out.append(f"now {_said(current.get('id'))}: {_said(current.get('instruction'))}")
        if current.get("review"):
            out.append(f"then judge: {_said(current['review'])} (the fingerprint is in the JSON answer of an analyze)")
    out += [f"keep to: {_said(rule)}" for rule in report.get("constraints") or ()]
    if words := _call({**(report.get("next_call") or {}), "executes": True}, mcp):
        out.append(f"then call: {words}")
    return out


def _journey_checked(data: dict[str, Any], mcp: bool) -> str:
    out = ["ok" if data["ok"] else "FAILED"]
    out += [
        f"{'ok' if row.get('ok') else 'FAILED'} {_said(row.get('detail'))}" for row in data.get("assertions") or ()
    ]
    if data.get("hint"):
        out.append(f"hint: {_said(data['hint'])}")
    # The checked screen is the one the last action answered with, so it is not repeated.
    return "\n".join(out + _journey(data["journey"], mcp) + _rest(data, _JOURNEY))


def _session_started(data: dict[str, Any], mcp: bool) -> str:
    out = [f"ok session started on {_said(data.get('serial'))}: {_said(data['goal'])}"]
    out += _journey(data.get("journey"), mcp) or _goal(data.get("goal_progress"), mcp)
    advised = data.get("recommended_call") or {}
    if words := _call(advised, mcp):
        out.append(f"next: {words}  ({_said(advised.get('reason'))})")
    if words := _call(data.get("cleanup_call"), mcp):
        out.append(f"at the end: {words}")
    out += [f"warning: {_said(warning)}" for warning in data.get("warnings") or ()]
    out += _rest({key: value for key, value in data.items() if value is not False}, _SESSION)
    return "\n".join([*out, *screen_lines(data["observation"])])


def _session_finished(data: dict[str, Any], mcp: bool) -> str:
    out = [f"ok session finished: {_said(data['verdict'])}"]
    if data.get("hint"):
        out.append(f"hint: {_said(data['hint'])}")
    steps = [step for step in data["cleanup"] if isinstance(step, dict)]
    if done := [_said(step.get("action")).replace("_", " ") for step in steps if step.get("ok") is not False]:
        out.append(f"put back: {', '.join(done)}")
    out += [f"! NOT put back: {_json(step)}" for step in steps if step.get("ok") is False]
    return "\n".join(out + _journey(data.get("journey"), mcp) + _rest(data, _FINISHED))


def _found(data: dict[str, Any]) -> str:
    out = [f"yes: {_said(data.get('text'))}".removesuffix(": ") if data["found"] else "no"]
    if data.get("hint"):
        out.append(f"hint: {_said(data['hint'])}")
    if data.get("wait_clamped_from_ms"):
        out.append(f"waited {data.get('wait_ceiling_ms')} ms at most, not {data['wait_clamped_from_ms']}")
    return "\n".join(out + _rest(data, _QUESTION))


def _refused(data: dict[str, Any], mcp: bool) -> str:
    """A failure of a command that is no action, such as a route nobody knows."""
    out = [f"FAILED {_said(data['code'])}"]
    if data.get("hint"):
        out.append(f"hint: {_said(data['hint'])}")
    progress = data.get("goal_progress")
    out += _goal(progress, mcp)
    if isinstance(progress, dict) and (words := _call(progress.get("next_call"), mcp)):
        out.append(f"next: {words}")
    out += _rest(data, _REFUSAL)
    if _is_screen(data.get("observation")):
        out += screen_lines(data["observation"])
    return "\n".join(out)


def _rest(data: dict[str, Any], told: frozenset[str] | None = None) -> list[str]:
    """What only this command answers, such as rows of a table. An answer is never left out in silence."""
    if told is None:
        from .schema import ActionResult

        told = _TOLD.union(ActionResult.model_fields)
    out: list[str] = []
    for key, value in data.items():
        if key in told or value is None or value in ("", [], {}):
            continue
        name = key.replace("_", " ")
        if isinstance(value, str):
            lines = [line.rstrip() for line in value.splitlines()]
            out += [f"{name}: {_said(value)}"] if len(lines) < 2 else [f"{name}:", *lines]
        elif isinstance(value, list):
            out.append(f"{name}: {len(value)}")
            out += [f"  {_said(row) if isinstance(row, str) else _json(row)}" for row in value]
        else:
            out.append(f"{name}: {_json(value)}")
    return out


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _is_screen(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("elements"), list) and "screen" in value


def render_text(data: dict[str, Any], *, mcp: bool = False) -> str | None:
    """*data* as text: a screen, or an action with the screen it led to. None for other results."""
    if _is_screen(data):
        return "\n".join(screen_lines(data))
    if isinstance(data.get("rows"), list) and "count" in data:
        rows = [
            _said(row.get("text")) if isinstance(row, dict) else _said(row) for row in data["rows"]
        ]
        head = f"{_said(data.get('outcome')) or 'read'}: {data['count']} rows"
        return "\n".join([head, *([_said(data["hint"])] if data.get("hint") else []), *rows])
    if "action" not in data:
        if isinstance(data.get("found"), bool) and "source" in data:
            return _found(data)
        if data.get("ok") is True and data.get("goal") and "cleanup_call" in data and _is_screen(
            data.get("observation")
        ):
            return _session_started(data, mcp)
        if data.get("ok") is True and data.get("verdict") and isinstance(data.get("cleanup"), list):
            return _session_finished(data, mcp)
        if isinstance(data.get("ok"), bool) and isinstance(data.get("journey"), dict) and (
            "steps" in data["journey"] and "verdict" in data["journey"]
        ):
            return _journey_checked(data, mcp)
        if data.get("ok") is False and isinstance(data.get("code"), str):
            return _refused(data, mcp)
    if "action" not in data or "ok" not in data:
        return None
    lines = _verdict(data)
    if isinstance(data.get("items"), list):
        for item in data["items"]:
            key = f"  {item['key']}" if item.get("key") else ""
            lines.append(f"{_said(item.get('path'))}{key}{'' if item.get('enabled', True) else '  (off now)'}")
        lines[0] += f" {data.get('count', len(data['items']))} found"
    if data["action"] == "app-list" and isinstance(data.get("apps"), list):
        for app in data["apps"]:
            state = "" if app.get("running") else "  (not running)"
            state += "  (AuA may not use it)" if app.get("allowed") is False else ""
            lines.append(f"{_said(app.get('name'))}  {_said(app.get('app'))}{state}")
            lines += [f"  {_said(title)}" for title in app.get("windows") or []]
        lines[0] += f" {len(data['apps'])} found"
    if data.get("observation") is None:
        lines += _rest(data)
    if _is_screen(data.get("observation")):
        told = ("stale_risk", "arrival_state") if data.get("stale_risk") else ()
        lines += screen_lines(data["observation"], told)
    return "\n".join(lines)


__all__ = ["render_text", "screen_lines"]
