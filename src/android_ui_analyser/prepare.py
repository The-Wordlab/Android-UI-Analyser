"""What AUA must be told before it can prove a claim about an app it has not seen.

"The hub badge shows once on first open" is not yet a test.  It needs a build, a way past
sign-in, a definition of *first open* that a machine can establish, a decision about whether the
backend is in scope, and - the part that is easiest to skip - a statement of what a person would
actually see, written so it can be asserted rather than believed.

The agent that just implemented the feature has all of that.  AUA does not.  So this module is the
question list AUA hands over, plus the bookkeeping that stops the same question being asked twice.

Three deliberate constraints:

* **No device, no network, no model.**  This is a catalogue, a matcher against what the app map
  already knows, and a validator.  An interview that needed a model would put a provider outage in
  front of the cheapest part of a run, and would invent answers when it should be asking for them.
* **The oracle is never guessed.**  ``success``/``repeat`` answers are AUA predicate terms, so
  turning them into contract assertions is a mechanical translation.  A module that read English
  and emitted assertions would sometimes produce a contract that looks right and asserts the wrong
  thing, which is worse than no contract at all.
* **Additive.**  ``session start`` is untouched.  Preparation produces a contract and a command;
  running without it remains the normal path.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from .errors import UsageError
from .mcp_http import PUBLIC_URL_ENV

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .memory import AppMap

PREPARE_SCHEMA_VERSION = 1

AnswerKind = Literal["text", "path", "choice", "predicate"]


# --------------------------------------------------------------------------- seeding strategies


@dataclass(frozen=True)
class SeedingStrategy:
    """One way to put the device into the state the claim is about, and its honest price.

    ``fakes`` is the load-bearing field.  Every strategy but the last two substitutes something for
    the real thing, and which substitution is acceptable depends entirely on what the test is for:
    mocking the backend is the obvious choice for a UI-only check and disqualifying for an
    end-to-end one.  Ranking without that distinction recommends the fastest option every time.
    """

    key: str
    summary: str
    calls: tuple[str, ...]
    seconds: int
    reversible: bool
    # What this substitutes: "local" app state, the code "behaviour", or the "backend".
    fakes: tuple[str, ...]
    # Does it destroy an existing signed-in session?
    wipes_signin: bool
    proves_nothing_about: str


SEEDING_STRATEGIES: tuple[SeedingStrategy, ...] = (
    SeedingStrategy(
        key="datastore",
        summary="Write the app's own Preferences/DataStore key to the pre-condition value.",
        calls=("aua datastore backup", "aua datastore set", "aua datastore restore"),
        seconds=1,
        reversible=True,
        fakes=("local",),
        wipes_signin=False,
        proves_nothing_about="how that key gets its very first value on a genuinely new install",
    ),
    SeedingStrategy(
        key="database",
        summary="Update the row the feature reads, in the app's own SQLite database.",
        calls=("aua db backup", "aua db execute", "aua db restore"),
        seconds=3,
        reversible=True,
        fakes=("local",),
        wipes_signin=False,
        proves_nothing_about="the migration or writer that normally produces that row",
    ),
    SeedingStrategy(
        key="flags",
        summary="Apply a feature flag that forces the branch under test.",
        calls=("aua flags apply",),
        seconds=5,
        reversible=True,
        fakes=("behaviour",),
        wipes_signin=False,
        proves_nothing_about="the default branch real users get when the flag is off",
    ),
    SeedingStrategy(
        key="mock",
        summary="Serve a recorded or rewritten backend response through the AUA proxy.",
        calls=("aua proxy start", "aua mock map", "aua mock replay", "aua proxy stop"),
        seconds=10,
        reversible=True,
        fakes=("backend",),
        wipes_signin=False,
        proves_nothing_about="whether the real backend sends that shape at all",
    ),
    SeedingStrategy(
        key="reinstall",
        summary="Uninstall and install the build, so the app really is on its first run.",
        calls=("aua session start --apk <path> --fresh --yes",),
        seconds=45,
        reversible=False,
        fakes=(),
        wipes_signin=True,
        proves_nothing_about="nothing - this is the real thing, at the price of the whole app state",
    ),
    SeedingStrategy(
        key="ui",
        summary="Drive the app by hand into the state, using no back door at all.",
        calls=("aua goto", "aua tap-and-analyze"),
        seconds=60,
        reversible=True,
        fakes=(),
        wipes_signin=False,
        proves_nothing_about="nothing - but a once-only state usually cannot be re-entered this way",
    ),
)

_STRATEGY_BY_KEY = {strategy.key: strategy for strategy in SEEDING_STRATEGIES}
SEEDING_KEYS: tuple[str, ...] = tuple(strategy.key for strategy in SEEDING_STRATEGIES)

SCOPE_CHOICES: tuple[str, ...] = ("ui", "e2e")


def _speed_points(seconds: int) -> int:
    if seconds <= 2:
        return 3
    if seconds <= 10:
        return 2
    return 0


def rank_seeding(
    *,
    scope: str = "ui",
    available: Sequence[str] | None = None,
    signin_required: bool = True,
) -> list[dict[str, Any]]:
    """Rank the ways to reach the pre-condition, best first, each with its reason.

    The ranking is a small integer score rather than a judgement call so that it is inspectable:
    the caller sees the same arithmetic AUA used and can disagree with a specific line of it.
    """

    scope_value = scope if scope in SCOPE_CHOICES else "ui"
    allowed = set(available) if available is not None else set(SEEDING_KEYS)
    unknown = sorted(allowed - set(SEEDING_KEYS))
    if unknown:
        raise UsageError("unknown seeding strategy: " + ", ".join(unknown))

    ranked: list[dict[str, Any]] = []
    for strategy in SEEDING_STRATEGIES:
        if strategy.key not in allowed:
            continue
        reasons: list[str] = []
        score = 0
        if strategy.reversible:
            score += 3
            reasons.append("AUA can put it back")
        else:
            reasons.append("not reversible; the app's data is gone")
        speed = _speed_points(strategy.seconds)
        score += speed
        reasons.append(f"about {strategy.seconds}s to apply")
        if scope_value == "e2e" and "backend" in strategy.fakes:
            score -= 4
            reasons.append("faking the backend removes the thing an end-to-end run is for")
        if "behaviour" in strategy.fakes:
            score -= 1
            reasons.append("a forced branch is not the branch real users get")
        if strategy.wipes_signin and signin_required:
            score -= 2
            reasons.append("sign-in has to be done again afterwards")
        ranked.append(
            {
                "strategy": strategy.key,
                "score": score,
                "summary": strategy.summary,
                "calls": list(strategy.calls),
                "reasons": reasons,
                "proves_nothing_about": strategy.proves_nothing_about,
            }
        )
    # Ties keep catalogue order, which runs cheapest-and-most-local first; that is the order a
    # reader expects, and a stable order keeps the recommendation reproducible across runs.
    ranked.sort(key=lambda entry: -entry["score"])
    return ranked


def seeding_recommendation(**kwargs: Any) -> dict[str, Any] | None:
    """The single strategy AUA suggests, or ``None`` when every option was excluded."""

    ranked = rank_seeding(**kwargs)
    return ranked[0] if ranked else None


# --------------------------------------------------------------------------- the question list


@dataclass(frozen=True)
class Question:
    """One thing AUA cannot find out for itself."""

    key: str
    ask: str
    why: str
    kind: AnswerKind = "text"
    choices: tuple[str, ...] = ()
    # Goal phrasings that make an existing knowledge item an answer to this question.
    aliases: tuple[str, ...] = ()
    required: bool = True
    # Worth keeping in the app map afterwards?  A build path and a sign-in recipe are facts about
    # the app; the scope of one particular test is not, and remembering it would quietly answer a
    # question the next agent should be asked.
    durable: bool = False
    knowledge_kind: str = "note"
    example: str | None = None
    # Asked only when this returns True for (goal, answers so far).
    applies: Callable[[str, Mapping[str, str]], bool] | None = None


_ONCE_ONLY = re.compile(
    r"\bonce\b"
    r"|\bfirst[- ]?(?:run|open|launch|time)\b"
    r"|\bone[- ]?shot\b"
    # "is not shown again", "never appears again": the negation and `again` can be a few words
    # apart, and it is the pair that means bounded, not either word alone.
    r"|\b(?:not|never|no longer|n't)\b(?:\W+\w+){0,4}\W+\bagain\b",
    re.IGNORECASE,
)


def goal_is_once_only(goal: str) -> bool:
    """Does the claim say the thing happens a bounded number of times?

    This is the difference between a test that can pass by accident and one that cannot: showing a
    badge is trivial, showing it exactly once is the actual claim, and only the second half needs a
    second checkpoint.
    """

    return bool(_ONCE_ONLY.search(goal or ""))


QUESTIONS: tuple[Question, ...] = (
    Question(
        key="build",
        ask="Which build should AUA install, and what package does it launch?",
        why="AUA installs and launches it; without the path it can only drive whatever is already on the device.",
        kind="path",
        aliases=("apk path", "where is the build", "install the app", "debug build"),
        durable=True,
        knowledge_kind="note",
        example="/Users/me/app/build/outputs/apk/debug/app-debug.apk",
    ),
    Question(
        key="signin",
        ask="How does a test user get past sign-in? Say `none` if the app opens straight in.",
        why="Every later screen is behind it, so a wrong guess here blocks the whole run.",
        aliases=("log in", "sign in", "authentication", "guest user", "account"),
        durable=True,
        knowledge_kind="recipe",
        example="tap `Continue as guest` on the welcome screen",
    ),
    Question(
        key="precondition",
        ask="What has to be true before the check, in terms the app actually stores?",
        why="AUA has to put the device into that state; a description of the user's experience is not enough to do it.",
        aliases=("first open", "first run", "first launch", "fresh install", "precondition"),
        durable=True,
        knowledge_kind="note",
        example="the DataStore key `hub_badge_seen` is absent or false",
    ),
    Question(
        key="flags",
        ask="Any feature flags that must be on for this to exist at all? `none` is fine.",
        why=(
            "A flag-gated surface is simply absent without them, and an absent surface looks "
            "exactly like a broken one."
        ),
        aliases=("feature flag", "experiment", "treatment", "flag key"),
        required=False,
        durable=True,
        knowledge_kind="note",
        example="myFeatureExperiment=a",
    ),
    Question(
        key="setup_flow",
        ask="A saved AUA flow that gets to the starting screen? Path or name; `none` is fine.",
        why=(
            "Sign-in and onboarding are long, well-known and identical every run. Replaying a "
            "proven flow is seconds; rediscovering it costs a minute of model time each time."
        ),
        aliases=("setup flow", "onboarding flow", "sign in flow"),
        required=False,
        durable=True,
        knowledge_kind="recipe",
        example="flows/common/enter-app-as-guest.yaml",
    ),
    Question(
        key="seeding",
        ask="How should AUA reach that state?",
        why="Each option fakes something different, and which substitution is acceptable is your call, not AUA's.",
        kind="choice",
        choices=SEEDING_KEYS,
        aliases=("seed state", "reset state", "mock", "fake state"),
        durable=True,
        knowledge_kind="recipe",
    ),
    Question(
        key="scope",
        ask="Is this a UI-only check, or must the real backend be in the loop?",
        why="It decides whether mocking is a shortcut or a way of not testing the thing.",
        kind="choice",
        choices=SCOPE_CHOICES,
        durable=False,
    ),
    Question(
        key="success",
        ask="What must be on screen when it works? Use AUA predicate terms, comma separated.",
        why="This becomes the contract. AUA will not translate a sentence into an assertion - a guessed oracle is worse than none.",
        kind="predicate",
        durable=False,
        example="rid:hubBadge,text:New",
    ),
    Question(
        key="repeat",
        ask="And what must be on screen the *second* time, when it should not happen again?",
        why="The claim is `once`. Without this the run proves only that it happened at all.",
        kind="predicate",
        required=True,
        durable=False,
        example="!rid:hubBadge",
        applies=lambda goal, answers: goal_is_once_only(goal),
    ),
    Question(
        key="restore",
        ask="Anything AUA should put back afterwards beyond what it changed itself? `none` is a fine answer.",
        why="AUA already undoes its own device changes; this covers state only you know about.",
        required=False,
        durable=False,
        example="none",
    ),
)

QUESTION_BY_KEY = {question.key: question for question in QUESTIONS}


# --------------------------------------------------------------------------- answer validation


_SELECTORS = {"rid": "rid", "id": "rid", "text": "text", "desc": "desc"}


def split_predicate_terms(value: str) -> list[str]:
    """Split on commas, except inside quotes.

    Real labels contain commas - the first app this was used on had an accessibility description
    of `Create, New` - so a bare split silently turned one assertion into two, the second of them
    asserting the word "New" somewhere on screen. Quoting the value is the escape hatch:
    `desc:"Create, New"`.
    """

    terms: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for char in str(value or ""):
        if quote is not None:
            if char == quote:
                quote = None
            else:
                current.append(char)
        elif char in "\"'":
            quote = char
        elif char == ",":
            terms.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if quote is not None:
        raise UsageError(f"unbalanced {quote} in predicate {value!r}")
    terms.append("".join(current).strip())
    return [term for term in terms if term]


def parse_predicate_terms(value: str, *, where: str) -> list[dict[str, Any]]:
    """Turn `rid:hubBadge,!text:New` into assert mappings, with no interpretation.

    A bare term is treated as visible text, which is what `until:` already does, so an agent that
    has learned one predicate grammar has learned this one.  ``!`` asserts absence.
    """

    terms = split_predicate_terms(value)
    if not terms:
        raise UsageError(f"{where} needs at least one predicate term, e.g. `rid:hubBadge`")
    out: list[dict[str, Any]] = []
    for term in terms:
        negated = term.startswith("!")
        body = term[1:].strip() if negated else term
        head, sep, tail = body.partition(":")
        selector = _SELECTORS.get(head.strip().casefold()) if sep else None
        if selector is not None:
            # `rid:` with nothing after it used to fall through to "text matching the literal
            # string rid:", which is a contract that passes on the wrong screen and never says why.
            if not tail.strip():
                raise UsageError(f"{where} term {term!r} names a selector with no value")
            assertion: dict[str, Any] = {selector: tail.strip()}
        else:
            if not body.strip():
                raise UsageError(f"{where} term {term!r} has no selector value")
            assertion = {"text": body.strip()}
        assertion["absent" if negated else "exists"] = True
        out.append({"assert": assertion})
    return out


def validate_answer(question: Question, value: str) -> str:
    """Normalize one answer, or say precisely what is wrong with it."""

    text = str(value if value is not None else "").strip()
    if not text:
        raise UsageError(f"answer for `{question.key}` is empty")
    if question.kind == "choice" and text not in question.choices:
        raise UsageError(
            f"`{question.key}` must be one of " + ", ".join(question.choices) + f", got {text!r}"
        )
    if question.kind == "predicate":
        parse_predicate_terms(text, where=f"`{question.key}`")
    return text


# --------------------------------------------------------------------------- the prepare session


@dataclass
class PrepareSession:
    """The interview so far: what was already known, what was answered, what is still missing."""

    id: str
    package: str
    goal: str
    created_at: str
    answers: dict[str, str] = field(default_factory=dict)
    # question key -> the id of the prior answer reused from the app map
    reused: dict[str, str] = field(default_factory=dict)
    # question key -> related knowledge, shown but never treated as an answer
    context: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    schema_version: int = PREPARE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "package": self.package,
            "goal": self.goal,
            "created_at": self.created_at,
            "answers": dict(self.answers),
            "reused": dict(self.reused),
            "context": {key: list(items) for key, items in self.context.items()},
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> PrepareSession:
        if not isinstance(value, Mapping):
            raise UsageError("a prepare session must be a mapping")
        version = value.get("schema_version", PREPARE_SCHEMA_VERSION)
        if version != PREPARE_SCHEMA_VERSION:
            raise UsageError(
                f"unsupported prepare session version {version}; expected {PREPARE_SCHEMA_VERSION}"
            )
        for required in ("id", "package", "goal", "created_at"):
            if not isinstance(value.get(required), str) or not value[required].strip():
                raise UsageError(f"prepare session is missing `{required}`")
        answers = value.get("answers") or {}
        reused = value.get("reused") or {}
        context = value.get("context") or {}
        if not all(isinstance(part, Mapping) for part in (answers, reused, context)):
            raise UsageError("prepare session `answers`/`reused`/`context` must be mappings")
        return cls(
            id=str(value["id"]),
            package=str(value["package"]),
            goal=str(value["goal"]),
            created_at=str(value["created_at"]),
            answers={str(k): str(v) for k, v in answers.items()},
            reused={str(k): str(v) for k, v in reused.items()},
            context={str(k): list(v) for k, v in context.items() if isinstance(v, list)},
        )


def applicable_questions(goal: str, answers: Mapping[str, str]) -> list[Question]:
    """The questions this goal actually raises, in catalogue order."""

    return [
        question
        for question in QUESTIONS
        if question.applies is None or question.applies(goal, answers)
    ]


def open_preparation(
    *,
    package: str,
    goal: str,
    app_map: AppMap | None = None,
    now: str | None = None,
    session_id: str | None = None,
    context_id: str | None = None,
) -> PrepareSession:
    """Start an interview, pre-filling every question the app map can already answer."""

    if not str(package or "").strip():
        raise UsageError("prepare needs a package")
    if not str(goal or "").strip():
        raise UsageError("prepare needs a goal; it decides which questions apply")
    session = PrepareSession(
        id=session_id or f"prep-{uuid.uuid4().hex[:12]}",
        package=str(package).strip(),
        goal=str(goal).strip(),
        created_at=now or datetime.now(UTC).isoformat(),
    )
    if app_map is not None:
        for key, item in answers_on_file(app_map).items():
            try:
                session.answers[key] = validate_answer(QUESTION_BY_KEY[key], item["text"])
            except UsageError:
                continue  # a stored answer the catalogue no longer accepts is simply re-asked
            session.reused[key] = item["id"]
        session.context = recall(app_map, context_id=context_id)
    return session


PREPARE_KNOWLEDGE_PREFIX = "prepare:"


def answers_on_file(app_map: AppMap) -> dict[str, dict[str, Any]]:
    """Answers a previous interview saved for this app, by question key.

    Only these may skip a question.  Merely *relevant* knowledge may not: relevance and answering
    are different relations, and conflating them removes the question rather than answering it.
    Every one of these was written by an agent that was asked this exact question about this exact
    app, which is the only provenance strong enough to stop asking again.
    """

    out: dict[str, dict[str, Any]] = {}
    for item in app_map.knowledge:
        name = item.name or ""
        if item.status != "accepted" or not name.startswith(PREPARE_KNOWLEDGE_PREFIX):
            continue
        key = name[len(PREPARE_KNOWLEDGE_PREFIX) :]
        question = QUESTION_BY_KEY.get(key)
        if question is None or not question.durable:
            continue
        out[key] = {"id": item.id, "text": item.text, "last_verified": item.last_verified}
    return out


# A question is only treated as already answered when the match is strong: the alias phrase
# appears verbatim in the item, or every one of its terms does. The first real app this ran
# against had a note about forced dark theme, and a permissive threshold let it stand as the
# answer to "where is the build" - which does not merely add noise, it *removes* the question, so
# the run starts with no APK and nobody was ever asked for one.
KNOWLEDGE_ANSWERS_THRESHOLD = 40


def recall(
    app_map: AppMap,
    *,
    context_id: str | None = None,
    per_question: int = 3,
    threshold: int = KNOWLEDGE_ANSWERS_THRESHOLD,
) -> dict[str, list[dict[str, Any]]]:
    """Knowledge already on file that *bears on* a question, keyed by question.

    This is context handed to the agent beside the question, not an answer to it - see
    :func:`answers_on_file` for the distinction and why it matters.  Matching runs per question
    against that question's own aliases, never against the goal: matching on the goal looked
    helpful and was not, because every item the goal touched attached itself to every question.
    """

    from .session import relevant_knowledge  # local: session.py is large and rarely needed here

    found: dict[str, list[dict[str, Any]]] = {}
    for question in QUESTIONS:
        if not question.aliases:
            continue
        hits: list[dict[str, Any]] = []
        seen: set[str] = set()
        for phrase in question.aliases:
            for item in relevant_knowledge(
                app_map,
                phrase,
                context_id=context_id,
                limit=per_question,
                threshold=threshold,
            ):
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                hits.append(item)
        if hits:
            found[question.key] = hits[:per_question]
    return found


def outstanding(session: PrepareSession) -> list[Question]:
    """Questions still unanswered.  An answer reused from the app map counts as answered."""

    return [
        question
        for question in applicable_questions(session.goal, session.answers)
        if question.key not in session.answers
    ]


def record_answers(session: PrepareSession, answers: Mapping[str, str]) -> list[str]:
    """Validate and store answers; returns the keys accepted, in the order given."""

    accepted: list[str] = []
    for key, value in answers.items():
        question = QUESTION_BY_KEY.get(key)
        if question is None:
            raise UsageError(
                f"unknown prepare answer `{key}`; expected one of "
                + ", ".join(sorted(QUESTION_BY_KEY))
            )
        session.answers[key] = validate_answer(question, value)
        accepted.append(key)
    return accepted


def parse_answer_pairs(pairs: Iterable[str]) -> dict[str, str]:
    """Read repeated `key=value` CLI arguments, keeping `=` inside the value."""

    out: dict[str, str] = {}
    for pair in pairs or ():
        text = str(pair)
        if "=" not in text:
            raise UsageError(f"expected `key=value`, got {text!r}")
        key, _, value = text.partition("=")
        key = key.strip()
        if not key:
            raise UsageError(f"expected `key=value`, got {text!r}")
        out[key] = value.strip()
    return out


def missing_required(session: PrepareSession) -> list[str]:
    """Required questions with neither an answer nor prior knowledge."""

    return [question.key for question in outstanding(session) if question.required]


def is_ready(session: PrepareSession) -> bool:
    """Can a contract be built from what is on file?"""

    # A contract needs a stated oracle, and knowledge can never supply one: the app map records
    # what an app *is*, not what this particular claim should look like when it holds.
    return not missing_required(session) and "success" in session.answers


def interview(session: PrepareSession) -> dict[str, Any]:
    """The payload handed back to the calling agent: what AUA knows, and what it still needs."""

    pending = outstanding(session)
    scope = session.answers.get("scope", "ui")
    signin = session.answers.get("signin", "").strip().lower()
    ranked = rank_seeding(scope=scope, signin_required=signin not in {"none", "not needed", ""})
    questions: list[dict[str, Any]] = []
    for question in pending:
        entry: dict[str, Any] = {
            "key": question.key,
            "ask": question.ask,
            "why": question.why,
            "kind": question.kind,
            "required": question.required,
        }
        if question.choices:
            entry["choices"] = list(question.choices)
        if question.example:
            entry["example"] = question.example
        if question.key == "seeding":
            entry["aua_suggests"] = ranked[0]["strategy"] if ranked else None
            entry["options"] = ranked
        related = session.context.get(question.key)
        if related:
            # Shown, never substituted. These bear on the question; they do not answer it, and the
            # agent is the one who knows whether any of them still holds.
            entry["related_knowledge"] = [
                {"id": item["id"], "name": item.get("name"), "text": item["text"]}
                for item in related
            ]
        questions.append(entry)
    return {
        "ok": True,
        "prepare_id": session.id,
        "package": session.package,
        "goal": session.goal,
        "reused_from_memory": {
            key: {"knowledge_id": knowledge_id, "answer": session.answers.get(key)}
            for key, knowledge_id in session.reused.items()
        },
        "answers": dict(session.answers),
        "questions": questions,
        "missing_required": missing_required(session),
        "ready": is_ready(session),
        "answer_with": (
            "aua prepare answer "
            + session.id
            + " "
            + " ".join(f"--answer {question.key}=<value>" for question in pending)
        ).strip()
        if pending
        else None,
    }


# --------------------------------------------------------------------------- what comes out


_SLUG = re.compile(r"[^a-z0-9]+")


def scenario_name(goal: str, *, limit: int = 48) -> str:
    """A stable file-safe name for this claim, so re-running it is a lookup rather than a rewrite."""

    slug = _SLUG.sub("-", str(goal or "").casefold()).strip("-")[:limit].strip("-")
    return slug or "scenario"


def _checkpoint(
    *, ident: str, description: str, answer_key: str, terms: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    assertions = parse_predicate_terms(terms, where=f"`{answer_key}`")
    checkpoint = {"id": ident, "description": description, "assertions": assertions}
    trace = {
        "checkpoint": ident,
        "from_answer": answer_key,
        "you_said": terms,
        "asserts": assertions,
    }
    return checkpoint, trace


def build_contract_document(session: PrepareSession) -> dict[str, Any]:
    """The contract YAML document, as a plain mapping, with nothing inferred.

    Every checkpoint comes from exactly one answer, and the provenance returned beside it names
    which.  That pairing is the whole safety story here: a generated contract that looks right and
    asserts the wrong thing is worse than no contract, so the caller is always shown the
    translation and can reject it before a device is touched.
    """

    if "success" not in session.answers:
        raise UsageError(
            "no contract yet: `success` is unanswered",
            hint="Answer it with predicate terms, e.g. --answer success=rid:hubBadge,text:New",
        )
    checkpoints: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []

    first, trace = _checkpoint(
        ident="observed",
        description=session.goal,
        answer_key="success",
        terms=session.answers["success"],
    )
    checkpoints.append(first)
    provenance.append(trace)

    if "repeat" in session.answers:
        second, trace = _checkpoint(
            ident="not_repeated",
            description=f"After the first time: {session.goal}",
            answer_key="repeat",
            terms=session.answers["repeat"],
        )
        checkpoints.append(second)
        provenance.append(trace)

    return {
        "document": {"version": 1, "checkpoints": checkpoints},
        "provenance": provenance,
    }


def render_contract_yaml(session: PrepareSession) -> str:
    """Canonical contract YAML, parsed back through the authored schema before it is returned."""

    import yaml as yaml_lib

    from .session_contracts import parse_session_contract_yaml, render_session_contract_yaml

    document = build_contract_document(session)["document"]
    draft = yaml_lib.safe_dump(document, sort_keys=False, allow_unicode=True, width=100)
    # Round-trip through the real parser rather than trusting the mapping we just built: the
    # contract schema is the authority on what an assertion may say, and a generator that emits
    # something it would reject should fail here, not at session start with a device leased.
    return render_session_contract_yaml(parse_session_contract_yaml(draft))


_NOT_APPLICABLE = {"none", "not needed", "nothing", "n/a", "no", "-"}


def listed_answer(value: str | None) -> list[str]:
    """Comma-separated answer values, with the polite ways of saying `nothing` removed."""

    items = [part.strip() for part in str(value or "").split(",")]
    return [item for item in items if item and item.casefold() not in _NOT_APPLICABLE]


def setup_plan(session: PrepareSession) -> list[dict[str, Any]]:
    """The ordered, concrete steps that put the device where the contract can be judged."""

    steps: list[dict[str, Any]] = []
    build = session.answers.get("build")
    if build:
        steps.append(
            {
                "step": "install",
                "detail": f"install and launch {build}",
                "from_answer": "build",
            }
        )
    flows = listed_answer(session.answers.get("setup_flow"))
    if flows:
        steps.append(
            {
                "step": "replay setup flow",
                "detail": ", ".join(flows),
                "from_answer": "setup_flow",
            }
        )
    flags = listed_answer(session.answers.get("flags"))
    if flags:
        steps.append(
            {
                "step": "apply flags",
                "detail": ", ".join(flags),
                "calls": ["aua flags apply"],
                "from_answer": "flags",
            }
        )
    seeding = session.answers.get("seeding")
    if seeding == "reinstall":
        steps.append(
            {
                "step": "grant permissions",
                "detail": "a fresh install has none, and the system dialog reads as a product bug",
                "calls": ["aua session start --grant-permissions"],
                "from_answer": "seeding",
            }
        )
    if seeding:
        strategy = _STRATEGY_BY_KEY[seeding]
        steps.append(
            {
                "step": "seed",
                "detail": strategy.summary,
                "calls": list(strategy.calls),
                "precondition": session.answers.get("precondition"),
                "reversible": strategy.reversible,
                "proves_nothing_about": strategy.proves_nothing_about,
                "from_answer": "seeding",
            }
        )
    signin = session.answers.get("signin", "").strip()
    if signin and signin.lower() not in {"none", "not needed", "n/a"}:
        steps.append({"step": "sign in", "detail": signin, "from_answer": "signin"})
    restore = session.answers.get("restore", "").strip()
    if restore and restore.lower() not in {"none", "nothing", "n/a"}:
        steps.append({"step": "restore", "detail": restore, "from_answer": "restore"})
    return steps


def knowledge_writes(session: PrepareSession) -> list[dict[str, Any]]:
    """Answers worth keeping about the app, so the next agent is not asked them again.

    Only facts about the app are durable.  The scope of one test and its expected screen are not
    facts about the app, and remembering them would quietly answer a question the next agent has
    every right to answer differently.
    """

    out: list[dict[str, Any]] = []
    for question in QUESTIONS:
        if not question.durable or question.key not in session.answers:
            continue
        if question.key in session.reused:
            continue  # it came from the app map; re-adding would only duplicate it
        out.append(
            {
                "kind": question.knowledge_kind,
                "name": f"{PREPARE_KNOWLEDGE_PREFIX}{question.key}",
                "text": session.answers[question.key],
                "aliases": list(question.aliases),
            }
        )
    return out


def session_start_call(
    *,
    goal: str,
    contract_yaml: str,
    package: str | None,
    apk: str | None,
    fresh: bool,
    artifacts_dir: str | None,
) -> dict[str, Any]:
    """The MCP ``session_start`` call that runs a prepared claim, for agents without a shell."""
    arguments: dict[str, Any] = {"goal": goal, "contract_yaml": contract_yaml}
    if package:
        arguments["package"] = package
    if apk:
        arguments["apk"] = apk
        if fresh:
            arguments.update(fresh=True, confirmed=True)
    if artifacts_dir:
        arguments.update(artifacts_dir=artifacts_dir, evidence="all")
    return {"tool": "session_start", "arguments": arguments}


def prepared(
    session: PrepareSession,
    *,
    contract_path: str | None = None,
    artifacts_dir: str | None = None,
) -> dict[str, Any]:
    """Everything the calling agent needs to run this claim, and to run it again later."""

    built = build_contract_document(session)
    name = scenario_name(session.goal)
    apk = session.answers.get("build")
    command = ["aua session start", f"--goal {session.goal!r}"]
    if contract_path:
        command.append(f"--contract {contract_path}")
    if apk:
        command.append(f"--apk {apk}")
    command.append("--fresh --yes" if session.answers.get("seeding") == "reinstall" else "")
    if artifacts_dir:
        command.append(f"--artifacts-dir {artifacts_dir} --evidence all")
    run: str | dict[str, Any] = " ".join(part for part in command if part)
    run_again: str | dict[str, Any] = f"aua prepare run {name} --app {session.package}"
    if os.environ.get(PUBLIC_URL_ENV):
        # Over `aua mcp --http` the agent has no shell on this machine: hand it MCP calls.
        run = session_start_call(
            goal=session.goal,
            contract_yaml=render_contract_yaml(session),
            package=session.package,
            apk=apk,
            fresh=session.answers.get("seeding") == "reinstall",
            artifacts_dir=artifacts_dir,
        )
        run_again = {
            "tool": "prepare_run",
            "arguments": {"package": session.package, "scenario": name},
        }
    return {
        "ok": True,
        "prepare_id": session.id,
        "scenario": name,
        "package": session.package,
        "goal": session.goal,
        "scope": session.answers.get("scope", "ui"),
        "contract_yaml": render_contract_yaml(session),
        "contract_path": contract_path,
        "provenance": built["provenance"],
        "setup": setup_plan(session),
        "remembering": knowledge_writes(session),
        "run": run,
        "run_again": run_again,
        "confirm": (
            "Read `provenance`: every checkpoint is a literal translation of one answer. "
            "If a checkpoint does not say what you meant, re-answer that question - AUA will not "
            "weaken or widen an assertion for you."
        ),
    }


def flow_repair(
    divergence: Mapping[str, Any], *, flow_path: str | None = None
) -> dict[str, Any]:
    """What to ask the agent when a setup flow stopped where the app no longer goes.

    A stale flow and a broken feature are the same thing from here - a step that did not land -
    and only the agent that wrote the change knows which. So AUA asks, with the evidence
    attached: the step that stopped, the screen the app reached instead, and the markers that
    screen does publish. Answering "yes, on purpose" is what turns a divergence the next run
    would pay for again into a flow that replays in seconds.

    Nothing is written here on purpose. A flow is shared by every later run, and one rewritten
    on a guess is worse than one that keeps diverging loudly: the divergence is at least
    visible. `docs/lessons.md` records two sessions that concluded a marker was gone when it
    was not, and the committed flow library came within one edit of being rewritten on it.
    """
    step = divergence.get("step")
    reached = divergence.get("reached_screen") or "a screen it did not name"
    markers = [str(m) for m in divergence.get("markers_on_the_screen_reached") or []]
    return {
        "flow": flow_path or divergence.get("flow"),
        "stopped_at_step": divergence.get("step_index"),
        "step": step,
        "code": divergence.get("code"),
        "reached_instead": reached,
        "markers_on_the_screen_reached": markers,
        "ask": (
            f"`{step}` did not land; the app was on {reached} instead. Did that change on "
            "purpose in this build?"
        ),
        "if_it_changed_on_purpose": (
            "update the flow so the next run replays it in seconds instead of paying for the "
            "divergence again: re-point the step at a marker the new screen publishes (see "
            "`markers_on_the_screen_reached`), or add the step the app now needs before it. "
            "Confirm the replacement on a device before saving - a shared flow is replayed by "
            "every later run."
        ),
        "if_it_did_not": (
            "leave the flow alone: the step that stopped names exactly what the app no longer "
            "does, which is a defect the flow just caught."
        ),
    }
