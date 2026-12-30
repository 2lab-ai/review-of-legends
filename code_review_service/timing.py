"""Where the time of a review went: measured here, explained by the orchestrator.

A review runs through phases (``Timeline``) and is worked on by participants
(``Meter``): the orchestrator and every reviewer it called. Both are read off
the clock. The orchestrator gets them as ``metrics_text`` while it works, its
own among them, and hands in its explanation with the report; ``check`` sends
the explanation back when it names something else than what took the longest.
``section`` is what the posted review says about it, ``usual`` what past
reviews of this size took.

This module does no I/O and imports nothing from the package. Standard library
only (macOS's stock Python 3.9).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
import re
import statistics
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.8 and older are not supported
    ZoneInfo = None  # type: ignore[assignment, misc]

SCHEMA = 1
ORCHESTRATOR = "orchestrator"

PREPARING = "preparing"
OUTLINE = "outline"
READING = "reading"
REVIEWERS = "reviewers"
CHECKING = "checking"
WRITING = "writing"
#: Every phase in the order it is first entered, and how a reader sees it.
PHASES: Dict[str, str] = {
    PREPARING: "Fetching the change",
    OUTLINE: "Drafting the outline",
    READING: "Orchestrator reads the change",
    REVIEWERS: "Reviewers at work",
    CHECKING: "Orchestrator checks the findings",
    WRITING: "Writing it up",
}
#: What the runner tells with each tool call, and what it is called here.
USAGE = {
    "input_tokens": "input_tokens", "output_tokens": "output_tokens",
    "cache_read_input_tokens": "cache_read_tokens", "cache_creation_input_tokens": "cache_write_tokens",
}
TOKENS = tuple(USAGE.values())

_MODEL = re.compile(r"[\w.:/@+\[\]-]{1,120}", re.ASCII)

#: A review shorter than this needs no explanation, and none is asked for twice.
LONG_SECONDS = 600
#: Phases or participants this close to the longest one explain a review as well as that one does.
AS_LONG = 0.9
MAX_EXPLAINED_CHARS = 900
MAX_CAUSES = 5
MAX_CAUSE_CHARS = 300
MAX_PARTICIPANTS = 40
BAR = 20

#: Fewer past reviews than this say nothing about the next one.
MIN_SAMPLES = 5
#: The past reviews of the most similar size that make the range.
NEAREST = 15
OTHER_REPOSITORY = 0.5
UNKNOWN_SIZE = 1.0


# ---------------------------------------------------------------------- clock
class Timeline:
    """The phases of one attempt, one after the other; the clock runs from the start to ``stop``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, queued: Optional[float] = None) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._spent: Dict[str, float] = {}
        self._phase = PREPARING
        self._since = self._begun = clock()
        self._stopped: Optional[float] = None
        #: Seconds the pull request waited for its turn; None when nobody measured it.
        self.queued = queued

    def _now(self) -> float:
        return self._clock() if self._stopped is None else self._stopped

    def enter(self, phase: str) -> None:
        with self._lock:
            now = self._now()
            self._spent[self._phase] = self._spent.get(self._phase, 0.0) + now - self._since
            self._phase, self._since = phase, now

    def stop(self) -> None:
        with self._lock:
            if self._stopped is None:
                self._stopped = self._clock()

    @property
    def running(self) -> bool:
        return self._stopped is None

    def total(self) -> float:
        return max(self._now() - self._begun, 0.0)

    def phases(self) -> Dict[str, float]:
        """Seconds per phase so far, in the order of ``PHASES``."""
        with self._lock:
            spent = dict(self._spent)
            spent[self._phase] = spent.get(self._phase, 0.0) + self._now() - self._since
        return {phase: spent[phase] for phase in PHASES if spent.get(phase, 0.0) > 0}


class Meter:
    """The clock of one participant. Its tool calls come one at a time, except where a reader looks on."""

    def __init__(self, name: str, clock: Callable[[], float] = time.monotonic) -> None:
        self.name = name
        self._clock = clock
        self._lock = threading.Lock()
        self._asked = clock()
        self._began: Optional[float] = None
        self._ended: Optional[float] = None
        self._tools = self._others = 0.0
        self._calls: Dict[str, int] = {}
        self._usage: Dict[str, int] = {}
        self._model = ""
        self._attempts = 1

    def waits(self) -> None:
        """For a slot, from now."""
        with self._lock:
            self._asked = self._clock()

    def began(self) -> None:
        with self._lock:
            self._began = self._clock()

    def ended(self) -> None:
        with self._lock:
            if self._ended is None:
                self._ended = self._clock()

    def called(self, tool: str, seconds: float, *, waiting: bool = False) -> None:
        """One tool call; ``waiting``: it was spent on other participants, not on the code."""
        with self._lock:
            self._calls[tool] = self._calls.get(tool, 0) + 1
            if waiting:
                self._others += seconds
            else:
                self._tools += seconds

    def heard(self, told: Any) -> None:
        """What the runner says of itself with a tool call: the model and the tokens so far. Not to be trusted with more."""
        if not isinstance(told, dict):
            return
        usage = told.get("usage") if isinstance(told.get("usage"), dict) else {}
        counted = {name: _count(usage.get(key)) for key, name in USAGE.items()}
        with self._lock:
            if _is_model(told.get("model")):
                self._model = told["model"]
            self._usage.update((name, count) for name, count in counted.items() if count is not None)

    def closed(self, llm: Any) -> None:
        """The runner's own record at the end: it holds the last answer too, and the attempts that failed."""
        if not isinstance(llm, dict):
            return
        with self._lock:
            if _is_model(llm.get("model")):
                self._model = llm["model"]
            self._attempts = max(_count(llm.get("attempts")) or 1, 1)
            counted = {name: _count(llm.get(name)) for name in TOKENS}
            if any(count is not None for count in counted.values()):
                self._usage = {name: count for name, count in counted.items() if count is not None}

    def record(self) -> Dict[str, Any]:
        with self._lock:
            now = self._ended if self._ended is not None else self._clock()
            began = self._began if self._began is not None else now
            seconds = max(now - began, 0.0)
            return {
                "name": self.name,
                "seconds": _round(seconds),
                "waited": _round(max(began - self._asked, 0.0)),
                "tools": _round(min(self._tools, seconds)),
                "others": _round(min(self._others, seconds)),
                "model_seconds": _round(max(seconds - self._tools - self._others, 0.0)),
                "calls": dict(self._calls),
                "model": self._model,
                "attempts": self._attempts,
                **self._usage,
            }


def _is_model(name: Any) -> bool:
    """A name to print as code: the runner may be anybody's, and a backtick or a pipe would break the table it stands in."""
    return isinstance(name, str) and _MODEL.fullmatch(name) is not None


def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 12 else None


def _round(seconds: float) -> float:
    return round(float(seconds), 1)


# --------------------------------------------------------------------- record
def record(
    timeline: Timeline, participants: Iterable[Mapping[str, Any]], *, batches: Sequence[Sequence[str]] = (),
    size: Optional[int] = None, files: Optional[int] = None, expected: Optional["Range"] = None,
) -> Dict[str, Any]:
    """Everything measured, as it is kept with the attempt.

    ``batches`` names the reviewers of each ``run_reviewers`` call. The phase
    waited for the slowest one of each; ``waited_for`` keeps those that took
    about as long as the slowest of all. ``running``: the attempt has not ended,
    so its total is no length of a review yet.
    """
    people = sorted(participants, key=lambda item: (item["name"] != ORCHESTRATOR, -item["waited"] - item["seconds"]))
    took = {item["name"]: item["waited"] + item["seconds"] for item in people}
    slowest = [max(batch, key=lambda name: took[name]) for batch in
               ([name for name in names if name in took] for names in batches) if batch]
    most = max((took[name] for name in slowest), default=0.0)
    waited_for = [name for name in slowest if took[name] >= AS_LONG * most]
    return {
        "schema": SCHEMA,
        "running": timeline.running,
        "queued": None if timeline.queued is None else _round(max(timeline.queued, 0.0)),
        "total": _round(timeline.total()),
        "phases": {phase: _round(seconds) for phase, seconds in timeline.phases().items()},
        "participants": people[:MAX_PARTICIPANTS],
        "unlisted": max(len(people) - MAX_PARTICIPANTS, 0),
        "waited_for": list(dict.fromkeys(waited_for)),
        "size": size,
        "files": files,
        "usual": None if expected is None else dataclasses.asdict(expected),
    }


def longest(measured: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """The phase that took the most of the time, and every name that stands for it in an explanation."""
    phases = {phase: seconds for phase, seconds in measured["phases"].items() if phase in PHASES}
    if not phases:
        return "", []
    top = max(phases, key=lambda phase: phases[phase])
    names: List[str] = []
    for phase, seconds in phases.items():
        if seconds < AS_LONG * phases[top]:
            continue
        names.append(phase)
        if phase == REVIEWERS:
            names += measured["waited_for"]
        elif phase in (READING, CHECKING):
            names.append(ORCHESTRATOR)
    return top, list(dict.fromkeys(names))


# ----------------------------------------------------------- the explanation
@dataclasses.dataclass(frozen=True)
class Explanation:
    """The orchestrator's words on the time its review took."""

    text: str = ""
    causes: Tuple[Tuple[str, str], ...] = ()  # (who, why)


#: The part of the report's schema that asks for it.
SCHEMA_PROPERTIES: Dict[str, Any] = {
    "time_explained": {
        "type": "string",
        "description": (
            "one to three plain sentences for the author: what made this review take as long as it did, your own part "
            "included. Read review_metrics first; the numbers are printed beside your words"
        ),
    },
    "time_causes": {
        "type": "array",
        "description": "what took the time, longest first; the phase or reviewer that took the longest must be in it",
        "items": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "a reviewer, orchestrator, or a phase, as review_metrics names them"},
                "why": {"type": "string", "description": "what it was busy with: name the code, the question or the failure"},
            },
            "required": ["who", "why"],
        },
    },
}


def check(answer: Any, measured: Mapping[str, Any]) -> Tuple[Explanation, List[str]]:
    """``(what of the explanation holds, what is wrong with it)``; a cause that names nobody of this review is dropped."""
    answer = answer if isinstance(answer, dict) else {}
    known = {item["name"] for item in measured["participants"]} | set(measured["phases"])
    causes: List[Tuple[str, str]] = []
    problems: List[str] = []
    given = answer.get("time_causes")
    for item in (given if isinstance(given, list) else [])[:MAX_CAUSES]:
        who, why = (_line(item.get(key)) for key in ("who", "why")) if isinstance(item, dict) else ("", "")
        if who not in known:
            problems.append(f"time_causes: {who[:60]!r} took no part in this review")
        elif why and who not in (name for name, _ in causes):
            causes.append((who, why[:MAX_CAUSE_CHARS]))
    explained = Explanation(_line(answer.get("time_explained"))[:MAX_EXPLAINED_CHARS], tuple(causes))
    if measured["total"] < LONG_SECONDS:
        return explained, []
    if not explained.text:
        problems.append("time_explained is missing")
    top, names = longest(measured)
    if names and not any(who in names for who, _ in causes):
        problems.append(
            f"time_causes leaves out what took the longest: {top} ({PHASES[top].lower()}, {span(measured['phases'][top])}). "
            f"Say why, under {' or '.join(names)}")
    return explained, problems


def _line(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


# ------------------------------------------------------- what past reviews took
@dataclasses.dataclass(frozen=True)
class Range:
    """Seconds a review of this size usually takes: at least three in five of ``samples`` past ones took between low and high."""

    low: float
    middle: float
    high: float
    samples: int

    def ends(self, started: dt.datetime) -> Tuple[dt.datetime, dt.datetime]:
        """The earliest and the latest time a review that ``started`` then usually ends."""
        return started + dt.timedelta(seconds=self.low), started + dt.timedelta(seconds=self.high)


def usual(history: Iterable[Mapping[str, Any]], repo: str, size: Optional[int]) -> Optional[Range]:
    """The range of the most similar past reviews (``{"repo", "seconds", "size"}``), None when there are too few.

    Similar means a diff of about the same size, and rather the same
    repository; how far apart two sizes are is a ratio, not a difference.
    """
    def apart(item: Mapping[str, Any]) -> float:
        other = _count(item.get("size"))
        distance = UNKNOWN_SIZE if other is None or size is None else abs(math.log((other + 2000) / (size + 2000)))
        return distance + (0.0 if str(item.get("repo") or "").lower() == repo.lower() else OTHER_REPOSITORY)

    known = [item for item in history if isinstance(item.get("seconds"), (int, float)) and item["seconds"] > 0]
    took = sorted(float(item["seconds"]) for item in sorted(known, key=apart)[:NEAREST])
    if len(took) < MIN_SAMPLES:
        return None
    # A fifth at either end is left out before anything is read off: one review that hung says nothing.
    outer = len(took) // 5
    kept = took[outer:len(took) - outer]
    return Range(_round(kept[0]), _round(statistics.median(kept)), _round(kept[-1]), len(took))


# ---------------------------------------------------------------------- words
def span(seconds: float, language: str = "en") -> str:
    """"40 s", "12 min", "1 h 5 min"; in Korean "40초", "12분", "1시간 5분"."""
    seconds = max(float(seconds), 0.0)
    second, minute, hour = ("초", "분", "시간") if language == "ko" else (" s", " min", " h")
    if seconds < 90:
        return f"{seconds:.0f}{second}"
    minutes = int(round(seconds / 60))
    return f"{minutes}{minute}" if minutes < 90 else f"{minutes // 60}{hour} {minutes % 60}{minute}"


def spans(low: float, high: float, language: str = "en") -> str:
    """"18 to 30 min", in Korean "18~30분": the unit once when both have the same."""
    first, last = span(low, language), span(high, language)
    if first == last:
        return last
    one, other = (re.fullmatch(r"(\d+)(\D+)", text) for text in (first, last))
    to = "~" if language == "ko" else " to "
    return f"{one[1] if one and other and one[2] == other[2] else first}{to}{last}"


def usual_text(measured: Mapping[str, Any]) -> str:
    """"usually 18 to 30 min", or nothing when too little is known."""
    expected = measured.get("usual")
    if not isinstance(expected, dict):
        return ""
    return f"usually {spans(expected['low'], expected['high'])}"


def _tokens(item: Mapping[str, Any]) -> str:
    if not any(item.get(name) for name in TOKENS):
        return ""
    fresh = (item.get("input_tokens") or 0) + (item.get("cache_write_tokens") or 0)
    return f"{_short(fresh)} read, {_short(item.get('cache_read_tokens') or 0)} read again, {_short(item.get('output_tokens') or 0)} written"


def _short(number: int) -> str:
    if number < 1000:
        return str(number)
    return f"{number / 1000:.0f}k" if number < 10 ** 6 else f"{number / 10 ** 6:.1f}M"


def metrics_text(measured: Mapping[str, Any]) -> str:
    """What the orchestrator reads about its own review."""
    beside = usual_text(measured)
    lines = [f"This review has run for {span(measured['total'])}" + (f" ({beside} for a change of this size)" if beside else "") + "."]
    if measured.get("queued") is not None:
        lines.append(f"Before that the pull request waited {span(measured['queued'])} for its turn.")
    lines += ["", "Phases:"]
    lines += [f"- {phase}: {span(seconds)} ({PHASES[phase].lower()})" for phase, seconds in measured["phases"].items()]
    lines += ["", "Participants (you are the orchestrator):"]
    for item in measured["participants"]:
        bits = [f"{span(item['seconds'])} in all", f"{span(item['model_seconds'])} with the model", f"{span(item['tools'])} opening code"]
        if item["others"]:
            bits.append(f"{span(item['others'])} waiting for reviewers")
        if item["waited"] >= 1:
            bits.append(f"{span(item['waited'])} before that waiting for a free slot")
        if item["calls"]:
            bits.append("calls: " + ", ".join(f"{name} {count}" for name, count in sorted(item["calls"].items())))
        if _tokens(item):
            bits.append(f"tokens: {_tokens(item)}")
        if item["attempts"] > 1:
            bits.append(f"{item['attempts']} attempts")
        lines.append(f"- {item['name']}: " + "; ".join(bits))
    top, names = longest(measured)
    if top:
        lines += ["", f"What took the longest: {top}, {span(measured['phases'][top])}. In time_causes that is {' or '.join(names)}."]
    return "\n".join(lines)


def headline(measured: Mapping[str, Any]) -> str:
    """One line: how long it took, beside what is usual, and how long it waited before."""
    beside = usual_text(measured)
    waited = measured.get("queued")
    return (span(measured["total"]) + (f" ({beside})" if beside else "")
            + (f", after {span(waited)} in the queue" if waited is not None and waited >= 60 else ""))


def section(measured: Mapping[str, Any], explained: Explanation, plain: Callable[[str], str] = lambda text: text) -> List[str]:
    """The lines of the posted review: the words and a bar per phase. ``plain`` makes a model's words safe as Markdown."""
    lines = ["### How long this took, and why", f"**{headline(measured)}.**" + (f" {plain(explained.text)}" if explained.text else "")]
    phases = measured["phases"]
    if measured["total"] >= LONG_SECONDS:
        causes = [f"- **{who if who not in PHASES else PHASES[who]}**: {plain(why)}" for who, why in explained.causes]
        top, names = longest(measured)
        if top and not any(who in names for who, _ in explained.causes):
            # Told apart from the model's words: writing it up begins after them, and others it may have passed over.
            causes.append(f"- **{PHASES[top]}** took the longest, {span(phases[top])}" + (
                ": it began after the explanation above was written." if top == WRITING else "; the orchestrator did not say why."))
        lines += ["", *causes] if causes else []
    most = max(phases.values(), default=0.0)
    if most > 0:
        width = max(len(PHASES[phase]) for phase in phases)
        lines += ["", "```text"]
        for phase, seconds in phases.items():
            note = f"  waited longest for {', '.join(measured['waited_for'])}" if phase == REVIEWERS and measured["waited_for"] else ""
            lines.append(f"{PHASES[phase]:<{width}}  {span(seconds):>10}  {'█' * max(round(BAR * seconds / most), 1)}{note}")
        lines.append("```")
    return lines


def everybody(measured: Mapping[str, Any]) -> List[str]:
    """The lines that follow ``section``, folded: every participant with its time, tool calls and tokens."""
    lines = [
        "<details>", "<summary>The participants: time, tool calls and tokens</summary>", "",
        "| Who | Time | With the model | Opening code | Waited for a slot | Tool calls | Tokens | Model |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for item in measured["participants"]:
        others = f", {span(item['others'])} of it waiting for reviewers" if item["others"] else ""
        attempts = f", {item['attempts']} attempts" if item["attempts"] > 1 else ""
        lines.append(
            f"| {item['name']} | {span(item['seconds'])}{others} | {span(item['model_seconds'])} | {span(item['tools'])} "
            f"| {span(item['waited']) if item['waited'] >= 1 else '—'} | {sum(item['calls'].values())} "
            f"| {_tokens(item) or '—'} | {('`' + item['model'] + '`') if item['model'] else '—'}{attempts} |")
    if measured.get("unlisted"):
        lines += ["", f"{measured['unlisted']} more took part; these are the ones that took the longest."]
    return lines + ["", "</details>"]


# ------------------------------------------------- when it starts and when it ends
class Running:
    """When the reviews under way in this process should end, for those that wait behind them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ends: Dict[Tuple[str, int], float] = {}

    def expect(self, repo: str, number: int, end: float) -> None:
        with self._lock:
            self._ends[(repo.lower(), number)] = end

    def done(self, repo: str, number: int) -> None:
        with self._lock:
            self._ends.pop((repo.lower(), number), None)

    def end_of(self, repo: str, number: int) -> Optional[float]:
        with self._lock:
            return self._ends.get((repo.lower(), number))


def starts(
    running: Sequence[Tuple[float, bool]], waiting: Sequence[bool], *, slots: int, update_slots: int, each: float,
) -> List[float]:
    """Seconds until each waiting review starts, in the order they are taken.

    ``running`` holds, per review under way, the seconds it still needs and
    whether it takes an update slot; ``waiting`` whether each one in the queue
    does. Every waiting review counts ``each`` seconds. An update that finds its
    own slots taken lets a first review behind it go ahead, as the scheduler does.
    """
    busy = [(max(end, 0.0), update) for end, update in running]
    left = list(enumerate(waiting))
    found = [math.inf] * len(waiting)
    now = 0.0
    while left:
        for place, update in list(left):
            if len(busy) >= slots:
                break
            if update and sum(1 for _, taken in busy if taken) >= update_slots:
                continue
            found[place] = now
            busy.append((now + each, update))
            left.remove((place, update))
        if not left or not busy:
            break
        now = min(end for end, _ in busy)
        busy = [(end, update) for end, update in busy if end > now]
    return found


def _zone(name: Any) -> Optional[dt.tzinfo]:
    if name == "UTC":
        return dt.timezone.utc  # the default must not need a time zone database
    if isinstance(name, str) and name.strip() and ZoneInfo is not None:
        try:
            return ZoneInfo(name.strip())
        except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
            pass
    return None


def is_zone(name: Any) -> bool:
    return _zone(name) is not None


def zone(name: Any) -> dt.tzinfo:
    """The time zone people read times in (``display_time_zone``); UTC for an unknown name."""
    return _zone(name) or dt.timezone.utc


def clock(moment: dt.datetime, where: dt.tzinfo, *, day: bool = False, named: bool = True) -> str:
    """"19:02 KST", with ``day`` "12-30 19:02 KST"."""
    return moment.astimezone(where).strftime(("%m-%d " if day else "") + "%H:%M" + (" %Z" if named else ""))


def period(low: dt.datetime, high: dt.datetime, where: dt.tzinfo, to: str = " to ") -> str:
    """"19:20 to 19:32 KST"; both ends named in full when the day or the clock changes between them."""
    first, last = low.astimezone(where), high.astimezone(where)
    alike = first.tzname() == last.tzname()
    day = first.date() != last.date()
    return f"{clock(low, where, day=day, named=not alike)}{to}{clock(high, where, day=day)}"


_WORDS = {
    "ko": {
        "to": " ~ ", "started": "시작", "expected": "예상 완료", "finished": "종료", "took": "{span} 걸렸습니다",
        "basis": "비슷한 크기의 최근 리뷰 {samples}건이 걸린 시간({range})을 기준으로 했습니다.",
        "unknown": "예상 완료 시각은 아직 말할 수 없습니다. 참고할 지난 리뷰가 부족합니다.",
        "late": "평소보다 오래 걸리고 있습니다.", "working": "지금 일하는 중: {names}.", "since": "{name} ({span}째)",
        "queued": "대기 중", "place": "앞에 {ahead}건이 기다리고 있습니다", "next": "다음 차례입니다", "running": "지금 {running}건을 리뷰하고 있습니다",
        "start": "예상 시작", "about": "{time}쯤", "as_of": "{time} 기준입니다.", "becomes": "리뷰가 시작되면 이 코멘트에 진행 상황이 표시됩니다.",
        "broken": "커밋 `{head}`의 리뷰가 끝나기 전에 중단되었습니다. 게시된 리뷰는 없습니다.",
        "again": "{time} 이후에 자동으로 다시 시도합니다. 새 커밋을 올리면 바로 리뷰합니다.",
        "stopped": "이 커밋은 더 이상 자동으로 다시 시도하지 않습니다. 새 커밋을 올리면 리뷰합니다.",
        "why": "원인은 대시보드에 있습니다",
    },
    "en": {
        "to": " to ", "started": "Started", "expected": "Expected to finish", "finished": "Finished", "took": "took {span}",
        "basis": "Based on how long the last {samples} reviews of a similar size took ({range}).",
        "unknown": "When it will finish cannot be said yet: there are too few past reviews to go by.",
        "late": "This is taking longer than usual.", "working": "At work now: {names}.", "since": "{name} (for {span})",
        "queued": "Queued", "place": "{ahead} ahead of this one", "next": "this one is next", "running": "{running} under review now",
        "start": "Expected to start", "about": "about {time}", "as_of": "As of {time}.", "becomes": "Once the review starts, this comment shows its progress.",
        "broken": "The review of commit `{head}` broke off before it was finished. No review was posted.",
        "again": "It is tried again automatically, not before {time}. A new push is reviewed right away.",
        "stopped": "This commit is not tried again automatically. A new push is reviewed as usual.",
        "why": "The dashboard has the reason",
    },
}


def words(language: str) -> Dict[str, str]:
    return _WORDS.get(language, _WORDS["en"])


def spans_text(language: str, started: dt.datetime, expected: Range, where: dt.tzinfo) -> str:
    """"19:20 to 19:32 KST": when a review that started then should be done."""
    return period(*expected.ends(started), where, words(language)["to"])


def schedule_lines(
    language: str, started: dt.datetime, expected: Optional[Range], now: dt.datetime, where: dt.tzinfo, *,
    finished: bool = False, working: Sequence[Tuple[str, float]] = (), sized: bool = True,
) -> List[str]:
    """When the review started and when it will be done, or was; past the upper end, who is still ``working`` and for how long.

    ``sized`` False: the change has not been read yet, so nothing is said about its end.
    """
    say = words(language)
    begun = f"**{say['started']}** {clock(started, where, day=True)}"
    if finished:
        took = say["took"].format(span=span((now - started).total_seconds(), language))
        other_day = started.astimezone(where).date() != now.astimezone(where).date()
        return [f"{begun} · **{say['finished']}** {clock(now, where, day=other_day)} · {took}"]
    if expected is None:
        return [begun, "", say["unknown"]] if sized else [begun]
    lines = [f"{begun} · **{say['expected']}** {spans_text(language, started, expected, where)}", ""]
    if now > expected.ends(started)[1]:
        names = ", ".join(say["since"].format(name=name, span=span(seconds, language)) for name, seconds in working)
        return lines + [say["late"] + (" " + say["working"].format(names=names) if names else "")]
    return lines + [say["basis"].format(samples=expected.samples, range=spans(expected.low, expected.high, language))]


def queue_lines(
    language: str, now: dt.datetime, ahead: int, running: int, start: Optional[dt.datetime], where: dt.tzinfo,
) -> List[str]:
    """The place of a pull request that waits, and when its review should start, as it stands ``now``."""
    say = words(language)
    parts = [f"**{say['queued']}**", say["place"].format(ahead=ahead) if ahead else say["next"], say["running"].format(running=running)]
    if start is not None:
        parts.append(f"**{say['start']}** " + say["about"].format(time=clock(start, where)))
    return [" · ".join(parts), "", f"{say['as_of'].format(time=clock(now, where))} {say['becomes']}"]


def broken_lines(language: str, head: str, again: str, link: str = "") -> List[str]:
    """An attempt that ended without a word of its own: nothing runs or waits any more, whatever the comment said before.

    ``again``: when the service tries the commit again by itself, "" when it does not.
    """
    say = words(language)
    return [say["broken"].format(head=head), say["again"].format(time=again) if again else say["stopped"],
            *([f"[{say['why']}]({link})."] if link else [])]


def next_five(moment: dt.datetime) -> dt.datetime:
    """Rounded up to five minutes: no queue knows it better."""
    return moment + dt.timedelta(seconds=-(moment.minute * 60 + moment.second + moment.microsecond / 1e6) % 300)
