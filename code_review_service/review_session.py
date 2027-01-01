"""One orchestrated review while it runs: who was called, what they raised, and the report.

``ReviewSession`` stands between the models and the service. It owns the
review's MCP server and hands out one connection per model: every reviewer gets
the review tools over the change (review_tools.Reader), the orchestrator gets
those plus its own three (orchestrator.tool_definitions). How a reviewer is run
is the service's business (``run_reviewer``); which one, and with what
assignment, is the orchestrator's.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import dismissals, made_reviewers, orchestrator, replies, repo_memory, review_mcp, review_tools, timing

#: Kept for the orchestrator to check the answers and write the report once the reviewers are done.
REPORT_RESERVE_SECONDS = 600
#: A reviewer with less time than this would only be cut off.
MIN_REVIEWER_SECONDS = 120
MAX_FILES_NAMED = 100
#: How often a report that holds is sent back for its answers to people.
MAX_ANSWER_REPAIRS = 2
_FINDING_FIELDS = ("path", "line", "existing_code", "priority", "title", "body", "failure_scenario", "assumes", "confidence")


#: In a kept result: the files on which another run of that reviewer failed and was not made up for.
UNFINISHED = "unfinished_files"
#: Globs one assignment may hold: each is matched with every file under review.
MAX_ASSIGNED_GLOBS = 20
MAX_NAMES = 2 * review_tools.MAX_DIFF_PATHS


@dataclasses.dataclass
class Run:
    """One call of one reviewer. ``name`` is the agent's id, with ``.2`` and so on from its second call (no id holds a dot)."""

    name: str
    agent: str
    instructions: str = ""
    paths: Tuple[str, ...] = ()
    batch: int = 0  #: which run_reviewers call it came with
    begun_at: Optional[float] = None  #: time.monotonic() when a worker took it
    done: threading.Event = dataclasses.field(default_factory=threading.Event)
    opened: bool = False  #: it saw at least a part of the change
    result: Optional[Dict[str, Any]] = None
    raised: Tuple[orchestrator.Raised, ...] = ()
    reused: bool = False

    @property
    def begun(self) -> bool:
        return self.begun_at is not None

    @property
    def failed(self) -> bool:
        return self.result is not None and "error" in self.result

    @property
    def unfinished(self) -> bool:
        """Kept from an attempt in which another run of this reviewer failed; ``paths`` are that run's."""
        return self.reused and self.result is not None and isinstance(self.result.get(UNFINISHED), list)


@dataclasses.dataclass(frozen=True)
class Connection:
    """What a runner needs to reach its tools, and what it opened with them."""

    config: str  # the mcpServers JSON
    token: str
    reader: review_tools.Reader


#: What these are given may turn out to hold a credential, and a refusal repeats it: the record of tool calls
#: has the names of their fields and how long each was.
KEEPING_TOOLS = frozenset({*repo_memory.TOOLS, *made_reviewers.TOOLS})
_KEEPING_FIELDS = frozenset({"page", "hook", "text", "why", "id", "subject", "instructions", "keep"})


def _without_texts(args: Any) -> Any:
    if not isinstance(args, dict):
        return type(args).__name__
    return {key if key in _KEEPING_FIELDS else "another field": value if isinstance(value, bool) else f"{len(str(value))} characters"
            for key, value in args.items()}


class ReviewSession:
    """``run_reviewer(run, connection, seconds)`` answers an agent result; one that raises fails that run only.

    ``agents`` are the configured reviewers that may be called, as ``{"id", "about"}``.
    ``in_review`` are the changed files under review, ``outside`` the others
    with the reason. ``on_change(runs)`` is told when runs start and when one
    ends, one call at a time. ``kept`` are results of an earlier attempt on the
    same commit: they count as runs, and the orchestrator reads them first.
    ``timeline`` is the clock of the whole attempt, ``size`` the characters of
    diff under review and ``usual`` how long past reviews of that size took
    (timing.py). ``memory`` is what the orchestrator knows about the repository
    and stages for later (repo_memory.py), ``roster`` has the reviewers of this
    repository beside ``agents`` and makes more (made_reviewers.py),
    ``dismissed`` what people dismissed on this pull request (dismissals.py);
    None switches any of them off. ``titles_match`` says whether two titles are
    about one finding (service.titles_match).
    """

    def __init__(
        self,
        change: review_tools.Change,
        agents: Sequence[Mapping[str, str]],
        run_reviewer: Callable[[Run, Connection, float], Dict[str, Any]],
        *,
        in_review: Sequence[str] = (),
        outside: Optional[Mapping[str, str]] = None,
        priority_of: Callable[[Dict[str, Any]], Optional[int]],
        is_blocking: Callable[[Dict[str, Any]], bool],
        max_diff_chars: int = 180000,
        max_parallel: int = 6,
        max_runs: int = 16,
        kept: Sequence[Dict[str, Any]] = (),
        on_change: Callable[[Sequence[Run]], None] = lambda runs: None,
        log: Callable[[str], None] = lambda message: None,
        trace: Callable[[Dict[str, Any]], None] = lambda entry: None,
        version: str = "",
        timeline: Optional[timing.Timeline] = None,
        size: Optional[int] = None,
        usual: Optional[timing.Range] = None,
        memory: Optional[repo_memory.Memory] = None,
        roster: Optional[made_reviewers.Roster] = None,
        dismissed: Optional[dismissals.Dismissed] = None,
        titles_match: Callable[[str, str], bool] = lambda title, other: title == other,
    ) -> None:
        self.change = change
        self._configured = {str(agent["id"]): str(agent.get("about") or "") for agent in agents}
        self.memory = memory
        self.roster = roster
        self.dismissed = dismissed
        self.titles_match = titles_match
        #: What people wrote back and nobody answered yet: asked again for each report, for people dismiss findings
        #: meanwhile. Set before the orchestrator connects.
        self.waiting: Callable[[], Dict[str, replies.Waiting]] = dict
        #: The file and title under which a finding of the report is posted as a P0/P1, None for any other.
        self.published: Callable[[Dict[str, Any]], Optional[Tuple[str, str]]] = lambda raw: None
        self._offered_replies: FrozenSet[str] = frozenset()
        self._holds: Optional[orchestrator.Report] = None  # a report that was fine but for its answers to people
        self._answer_repairs = 0
        self.agents = self._offered()
        self.coverage = review_tools.Coverage()
        self.runs: List[Run] = []
        self.report: Optional[orchestrator.Report] = None
        self.repairs = 0
        self._run_reviewer = run_reviewer
        self._in_review = tuple(in_review)
        self._outside = dict(outside or {})
        self._priority_of = priority_of
        self._is_blocking = is_blocking
        self._max_diff_chars = max_diff_chars
        self._max_runs = max_runs
        self._on_change = on_change
        self._log = log
        self._trace = trace
        self._lock = threading.RLock()
        self._telling = threading.Lock()
        self._deadline = float("inf")
        self._batches = 0
        self._told_unread = False
        self._told_failed = False
        self._asks_time = False  # the report stands; one more call may say where its time went
        self._closed = False
        self.timeline = timeline or timing.Timeline()
        self.explained = timing.Explanation()
        self._size = size
        self._usual = usual
        self._meters: Dict[str, timing.Meter] = {}
        self._beside = {orchestrator.ID}  # those with a meter that are no reviewer
        self._working = 0  # calls of run_reviewers under way
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_parallel), thread_name_prefix="reviewer")
        self._server = review_mcp.ReviewServer(version=version, log=log)
        for result in kept:
            run = self._new_run(str(result["agent"]), paths=[str(path) for path in result.get(UNFINISHED) or []])
            run.reused = True
            self._finish(run, result)

    # --------------------------------------------------------- connections
    def connect_reader(self, who: str, counted: bool = True) -> Connection:
        """The review tools for one model. ``counted`` False: what it opens is not a review of it (the outline).

        Such a one is timed from here until ``beside_ended``.
        """
        if not counted:
            self.beside_began(who)
        reader = review_tools.Reader(
            self.change, who, coverage=self.coverage if counted else None, outside=self._outside,
            max_diff_chars=self._max_diff_chars,
        )
        meter = self._meters.get(who)
        token = self._server.add(review_mcp.Endpoint(
            reader.definitions, self._traced(who, reader.call), reader.reset, meter.heard if meter else None))
        return Connection(self._server.client_config(token), token, reader)

    def connect_orchestrator(self, seconds: float) -> Connection:
        """The orchestrator's connection.

        ``seconds`` is the part of its run in which reviewers may work, less
        REPORT_RESERVE_SECONDS: the caller keeps the rest for opening the code
        behind their answers (service.REVIEWER_TIME_SHARE), well before the
        runner stops tool calls.
        """
        self._deadline = time.monotonic() + seconds
        reader = review_tools.Reader(
            self.change, orchestrator.ID, coverage=self.coverage, outside=self._outside, max_diff_chars=self._max_diff_chars,
        )
        self._own_reader = reader
        self._offered_replies = frozenset(self.waiting())
        definitions = reader.definitions + orchestrator.tool_definitions(
            list(self.agents), more=self.roster is not None and self.roster.can_make, dismissible=self.dismissed is not None,
            waiting=sorted(self._offered_replies))
        if self.roster is not None:
            definitions = definitions + self.roster.definitions()
        if self.memory is not None:
            definitions = definitions + self.memory.definitions()
        meter = self._meter(orchestrator.ID)
        meter.began()
        self.timeline.enter(timing.READING)

        def begins() -> None:
            """A conversation begins. What the one before it opened counts only for the report it handed in."""
            if self.report is None:
                reader.reset()

        token = self._server.add(review_mcp.Endpoint(
            definitions, self._traced(orchestrator.ID, self.call), begins, meter.heard, accepted=lambda: self.report is not None))
        return Connection(self._server.client_config(token), token, reader)

    def _traced(self, who: str, call: Callable[[Any, Any], Tuple[str, bool]]) -> Callable[[Any, Any], Tuple[str, bool]]:
        """``call`` that also tells ``trace`` who called what, the record of how a review came about, and times it."""
        meter = self._meters.get(who)

        def traced(name: Any, args: Any) -> Tuple[str, bool]:
            started = time.monotonic()
            text, failed = call(name, args)
            if meter is not None:
                meter.called(str(name)[:40], time.monotonic() - started, waiting=name == orchestrator.RUN_REVIEWERS)
            with contextlib.suppress(Exception):  # the call has done its work: a record that cannot be kept must not undo it
                keeping = name in KEEPING_TOOLS
                self._trace({
                    "who": who, "tool": name, "arguments": _without_texts(args) if keeping else args, "failed": failed, "chars": len(text),
                    "seconds": round(time.monotonic() - started, 2), **({"answer": text[:2000]} if failed and not keeping else {}),
                })
            return text, failed
        return traced

    def disconnect(self, connection: Connection) -> None:
        self._server.remove(connection.token)

    def close(self) -> None:
        """Waits for reviewers still running: they work in the clone the caller removes next. Safe to call twice."""
        self._pool.shutdown(wait=True)
        with self._telling:  # progress shown after this would be of a review that is over
            first, self._closed = not self._closed, True
        if first:
            self._server.close()

    # --------------------------------------------------------------- tools
    def call(self, name: Any, args: Any) -> Tuple[str, bool]:
        """One tool call of the orchestrator."""
        args = args if isinstance(args, dict) else {}
        if self.report is not None and name != orchestrator.SUBMIT_REPORT:
            return f"the report has been accepted: call {orchestrator.SUBMIT_REPORT} once more to end the review", True
        if name == orchestrator.REVIEW_STATUS:
            return self.status(), False
        if name == orchestrator.REVIEW_METRICS:
            return timing.metrics_text(self.measured()), False
        if name == orchestrator.RUN_REVIEWERS:
            return self._run_reviewers(args)
        if name == orchestrator.SUBMIT_REPORT:
            return self._submit(args)
        if name in made_reviewers.TOOLS and self.roster is not None:
            return self._change_roster(name, args)
        if name in repo_memory.TOOLS and self.memory is not None:
            with self._lock:
                if self.report is not None and name != repo_memory.READ:
                    return "the report has been accepted; the review is over", True
                return self.memory.call(name, args)
        return self._own_reader.call(name, args)

    def _offered(self) -> Dict[str, str]:
        """Who can be called now: id -> what the orchestrator reads about it."""
        return {**self._configured, **({item.id: item.about() for item in self.roster.reviewers} if self.roster else {})}

    def _change_roster(self, name: str, args: Dict[str, Any]) -> Tuple[str, bool]:
        assert self.roster is not None
        with self._lock:
            if self.report is not None:
                return "the report has been accepted; the review is over", True
            wanted = str(args.get("id") or "").strip()
            if name == made_reviewers.CREATE and any(run.agent == wanted for run in self.runs):
                # A later answer makes up for a failed run of the same id (failed_runs): it has to have looked at the same.
                return f"{wanted} was called in this review already and stays as it is: choose another id", True
            answer = self.roster.call(name, args)
            self.agents = self._offered()
            return answer

    def status(self) -> str:
        with self._lock:
            lines = ["Reviewers you may call:"]
            for agent, about in self.agents.items():
                calls = sum(1 for run in self.runs if run.agent == agent)
                lines.append(f"- {agent}: {about}" + (f" [called {calls}x]" if calls else ""))
            if not self.agents:
                lines.append("- none: review the change yourself")
            lines.append(f"Calls left: {self._calls_left()}")
            lines.append(f"Each of them, and you, may open {self._max_diff_chars} characters of diff, about "
                         f"{self._max_diff_chars // review_tools.CHARS_PER_LINE} lines: split a larger change between them.")
            if self.runs:
                lines += ["", "What the ones that ran answered:", orchestrator.raised_json(map(self._answer, self.runs))]
            staged = [line for part in (self.memory, self.roster) if part is not None for line in part.staged()]
            if staged:
                lines += ["", "What this review changes for later ones once it is posted:", *staged]
            lines += ["", self._unread_note() or "Every file in this review has been opened in full by somebody."]
        return "\n".join(lines)

    # ---------------------------------------------------------------- time
    def _meter(self, name: str) -> timing.Meter:
        return self._meters.setdefault(name, timing.Meter(name))

    def _ended(self, name: str, llm: Any) -> None:
        meter = self._meters.get(name)
        if meter is not None:
            meter.closed(llm)
            meter.ended()

    def beside_began(self, who: str) -> None:
        """Somebody who is no reviewer (the outline, the summary) goes to work."""
        with self._lock:
            self._beside.add(who)
            self._meter(who).began()

    def beside_ended(self, who: str, llm: Any) -> None:
        """Their run, or the orchestrator's, is over; ``llm`` is what its runner recorded, if it did."""
        self._ended(who, llm)

    def at_work(self) -> List[Tuple[str, float]]:
        """The reviewers that a model is working for now, not those that wait for a slot, and for how many seconds."""
        now = time.monotonic()
        with self._lock:
            return [(run.name, now - run.begun_at) for run in self.runs if run.begun_at is not None and run.result is None]

    def measured(self) -> Dict[str, Any]:
        """The time account so far."""
        with self._lock:
            names = {run.name for run in self.runs if not run.reused}
            meters = [meter for name, meter in self._meters.items() if name in names or name in self._beside]
            batches: Dict[int, List[str]] = {}
            for run in self.runs:
                if not run.reused:
                    batches.setdefault(run.batch, []).append(run.name)
        return timing.record(
            self.timeline, [meter.record() for meter in meters], batches=list(batches.values()),
            size=self._size, files=len(self._in_review), expected=self._usual,
        )

    def _answer(self, run: Run) -> Dict[str, Any]:
        """One run as the orchestrator reads it."""
        if run.result is None:
            return {"reviewer": run.name, "status": "still at work"}
        if run.failed:
            # With what it was asked: the model that takes over from the first one has not seen the call.
            return {
                "reviewer": run.name, "status": "failed", "why": str(run.result.get("summary") or "")[:300],
                "was_asked": run.instructions, "paths": list(run.paths),
            }
        # A kept one speaks for the run that failed beside it: what is still open of that, not what it had opened itself.
        missed = (self._open_files(run) or []) if run.unfinished else [
            path for path in run.paths if path in self._in_review and path not in self.coverage.read_by(run.name)]
        return {
            "reviewer": run.name,
            "status": "answered" if not run.reused else "answered in an earlier try on this commit" + (
                ", but another run of it failed there: call it again on the files below" if run.unfinished and missed else ""),
            **({"did_not_open_in_full": missed} if missed else {}),
            "summary": str(run.result.get("summary") or "")[:1500],
            "findings": [
                {"id": item.id, **{key: _clip(item.raw[key]) for key in _FINDING_FIELDS if item.raw.get(key) not in (None, "")}}
                for item in run.raised
            ],
        }

    def _calls_left(self) -> int:
        """What an earlier attempt called takes nothing from this one, which may have to open the files again."""
        return self._max_runs - sum(1 for run in self.runs if not run.reused)

    def failed_runs(self) -> List[Run]:
        """The runs that failed and whose files no later run of the same reviewer opened and answered for.

        One that answered beside it, or later on other files, had another
        assignment. What counts is what the later ones opened, not what they
        were asked to. A call that named no files was about all of them.
        """
        with self._lock:
            return [run for run in self.runs if (run.failed or run.unfinished) and self._open_files(run) is not None]

    def _open_files(self, run: Run) -> Optional[List[str]]:
        """The files a failed run leaves open; None when later runs made up for it."""
        later = [
            other for other in self.runs
            if other.agent == run.agent and other.batch > run.batch and other.result is not None and not other.failed
        ]
        opened = {path for other in later for path in self.coverage.read_by(other.name)}
        # A file outside the review has no diff to open in full: it goes by the assignment.
        opened |= {path for other in later for path in other.paths if path not in self._in_review}
        left = [path for path in run.paths or self._in_review if path not in opened]
        return left if left or not later else None

    def unfinished(self) -> Dict[str, List[str]]:
        """Agent id -> the files its failed runs leave open."""
        with self._lock:
            found: Dict[str, List[str]] = {}
            for run in self.failed_runs():
                found[run.agent] = sorted({*found.get(run.agent, []), *(self._open_files(run) or [])})
            return found

    def _unread(self) -> List[str]:
        return review_tools.unread(self._in_review, self.coverage)

    def _unread_note(self) -> str:
        unread = self._unread()
        if not unread:
            return ""
        more = f" and {len(unread) - MAX_FILES_NAMED} more" if len(unread) > MAX_FILES_NAMED else ""
        return (f"Files in this review whose diff nobody has opened in full ({len(unread)}): "
                + ", ".join(unread[:MAX_FILES_NAMED]) + more)

    def _new_run(self, agent: str, instructions: str = "", paths: Sequence[str] = ()) -> Run:
        with self._lock:
            number = 1 + sum(1 for run in self.runs if run.agent == agent)
            run = Run(agent if number == 1 else f"{agent}.{number}", agent, instructions, tuple(paths), self._batches)
            self.runs.append(run)
            return run

    def _finish(self, run: Run, result: Dict[str, Any]) -> None:
        findings = result.get("findings") if isinstance(result.get("findings"), list) else []
        raised = tuple(
            orchestrator.Raised(f"{run.name}#{number}", run.agent, raw, self._priority_of(raw), self._is_blocking(raw))
            for number, raw in enumerate((raw for raw in findings if isinstance(raw, dict)), start=1)
        ) if "error" not in result else ()
        self._ended(run.name, result.get("llm"))  # also one that never got to work: its clock must not run on
        with self._lock:
            run.raised, run.result = raised, result
        run.done.set()

    def _run_reviewers(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        asked = args.get("reviewers")
        if not isinstance(asked, list) or not asked:
            return "reviewers is a list with at least one entry", True
        with self._lock:
            left = self._calls_left()
        if len(asked) > left:  # before anything is worked out for a call that cannot be made
            return f"{left} calls are left in this review; you asked for {len(asked)}", True
        problems: List[str] = []
        assigned: List[List[str]] = []
        for item in asked:
            agent = item.get("agent") if isinstance(item, dict) else None
            if agent not in self.agents:
                problems.append(f"there is no reviewer {str(agent)[:60]!r}; you may call {', '.join(self.agents)}")
            elif not isinstance(item.get("instructions"), str) or not item["instructions"].strip():
                problems.append(f"{agent}: write its instructions")
            elif not isinstance(item.get("paths") or [], list):
                problems.append(f"{agent}: paths is a list")
            else:
                try:
                    assigned.append(self._files_of(item.get("paths") or []))
                except review_tools.ToolError as exc:
                    problems.append(f"{agent}: {exc}")
        if problems:
            return "; ".join(problems), True
        with self._lock:
            if self.report is not None:
                return "the report has been accepted; the review is over", True
            gone = [item["agent"] for item in asked if item["agent"] not in self.agents]
            if gone:  # retired by a call made beside this one
                return f"there is no reviewer {gone[0]!r} any more; you may call {', '.join(self.agents)}", True
            left = self._calls_left()  # again: another call may have taken them since
            if len(asked) > left:
                return f"{left} calls are left in this review; you asked for {len(asked)}", True
            seconds = self._deadline - time.monotonic() - REPORT_RESERVE_SECONDS
            if seconds < MIN_REVIEWER_SECONDS:
                return "there is no time left to run reviewers: check what you have and submit the report", True
            self._batches += 1
            runs = [
                self._new_run(item["agent"], item["instructions"].strip()[: orchestrator.MAX_INSTRUCTIONS_CHARS], files)
                for item, files in zip(asked, assigned)
            ]
            for run in runs:
                self._meter(run.name)
            self._working += 1
            self.timeline.enter(timing.REVIEWERS)
        try:
            return self._answers_of(runs)
        finally:
            with self._lock:
                self._working -= 1
                if not self._working:
                    self.timeline.enter(timing.CHECKING)

    def _answers_of(self, runs: Sequence[Run]) -> Tuple[str, bool]:
        """Run them side by side; what they answered, once all have."""
        self._tell(runs)
        futures = {}
        for run in runs:
            self._meter(run.name).waits()  # for a slot, from now: telling people about it took its own time
            try:
                futures[self._pool.submit(self._one, run, self._deadline - REPORT_RESERVE_SECONDS)] = run
            except RuntimeError as exc:  # no thread to be had, but the run is in the queue already
                with self._lock:
                    if not run.begun:  # else another worker has taken it, and it is waited for as still at work
                        self._finish(run, _not_run(run, f"it could not be started: {exc}"))
        for future in concurrent.futures.as_completed(futures):
            future.result()
            self._tell([futures[future]])
        for run in runs:
            if run not in futures.values():  # its submission failed: given up on, or taken by a worker all the same
                run.done.wait()
                self._tell([run])
        answer = orchestrator.raised_json(map(self._answer, runs))
        note = self._unread_note()
        return (f"{answer}\n\n{note}" if note else answer), False

    def _files_of(self, paths: Sequence[Any]) -> List[str]:
        """The files an assignment names, a glob as the files under review it stands for: only a file can be found unopened.

        ToolError for a glob that names none and for a list that is too long:
        cut, it would lose files without anybody being told.
        """
        if len(paths) > MAX_NAMES:
            raise review_tools.ToolError(f"more than {MAX_NAMES} paths; split them between several calls")
        names = list(dict.fromkeys(review_tools.plain_path(str(path)) for path in paths))
        globs = [name for name in names if review_tools.is_glob(name) and not self._is_file(name)]
        if len(globs) > MAX_ASSIGNED_GLOBS:
            raise review_tools.ToolError(f"more than {MAX_ASSIGNED_GLOBS} globs; name files, or use fewer and wider ones")
        found: List[str] = []
        for name in names:
            matched = review_tools.matching(name, self._in_review) if name in globs else [name]
            if not matched:
                raise review_tools.ToolError(f"{name[:200]} matches no file under review")
            found += matched
        found = list(dict.fromkeys(found))
        if len(found) > review_tools.MAX_DIFF_PATHS:
            raise review_tools.ToolError(
                f"that is {len(found)} files, one call takes {review_tools.MAX_DIFF_PATHS}: split them between several calls")
        return found

    def _is_file(self, name: str) -> bool:
        """Whether this is a file's name, whatever is in it: "app/[id]/page.tsx" is one. Files outside the review and
        those that are gone after the change count."""
        if name in self._in_review:
            return True
        try:
            return name in self.change.paths() or name in self.change.paths(review_tools.BEFORE)
        except review_tools.ToolError:
            return False  # a repository too large to list

    def _tell(self, runs: Sequence[Run]) -> None:
        """Progress only: what goes wrong while it is shown must not cost the reviewers' answers."""
        with self._telling:
            if self._closed:
                return
            try:
                self._on_change(runs)
            except Exception as exc:  # noqa: BLE001 - see above
                self._log(f"WARNING showing the reviewers' progress failed: {type(exc).__name__}: {exc}")

    def _one(self, run: Run, end: float) -> None:
        with self._lock:
            if run.result is not None:
                return  # given up on before its turn came
            run.begun_at = time.monotonic()
        self._meter(run.name).began()
        if end - time.monotonic() < MIN_REVIEWER_SECONDS:  # it waited for the ones before it
            return self._finish(run, _not_run(run, "no time was left when its turn came"))
        connection = None
        try:
            connection = self.connect_reader(run.name)
            result = self._run_reviewer(run, connection, max(end - time.monotonic(), 1.0))
        except Exception as exc:  # noqa: BLE001 - one reviewer must never cost the review
            result = {
                "agent": run.agent, "summary": f"agent failed before returning a result: {exc}", "findings": [],
                "error": repr(exc),
            }
        finally:
            if connection is not None:
                self.disconnect(connection)
                run.opened = connection.reader.opened > 0
        self._finish(run, result)

    def _submit(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        with self._lock:
            if self.report is not None:
                return self._explain(args)
            waiting = [run.name for run in self.runs if run.result is None]
            if waiting:
                return f"{', '.join(waiting)} still at work; read review_status until each has answered", True
            unread = self._unread()
            if self._in_review and len(unread) == len(self._in_review) and not self._opened():
                return "nobody has opened the change: diff it before you report on it", True
            if self.dismissed is not None:
                self.dismissed.refresh()  # a review takes long, and people tick meanwhile
            try:
                report, problems = orchestrator.read_report(args, self.raised(), self._look_up, self.dismissed)
            except (review_tools.GitTimeout, OSError):
                return "the repository could not be read to check your quotes; submit the same report again", True
            if unread and not self._told_unread:
                self._told_unread = True
                problems = problems + [
                    f"{self._unread_note()}. Open them or send a reviewer. If that is not possible, submit again: the "
                    "review will say that nobody read them"]
            failed = [run.name for run in self.failed_runs()]
            if failed and not self._told_failed:
                self._told_failed = True
                problems = problems + [
                    f"{', '.join(failed)} failed: what they were asked to look at was not looked at. Call the reviewer "
                    "again on the same files or do it yourself, then submit again. The review will say which reviewer did "
                    "not finish"]
            # Also when nothing is posted: a P0/P1 that it left out for another reason may be one of them.
            news = self.dismissed.news() if self.dismissed is not None and (report.findings or report.softened()) else ""
            if news:
                problems = problems + [news]
            unclear = self._take_explanation(args)
            # An answer that is no report is never settled by the rules: with nothing raised it would pass for a clean one.
            if problems and (self.repairs < orchestrator.MAX_REPAIRS or not report.usable):
                self.repairs += 1
                return orchestrator.repair_message(problems), True
            if problems:
                self._log("the report was settled by the rules, still wrong: " + "; ".join(problems)[:500])
            wrong = self._answers_to_people(args, report)
            if wrong and self._answer_repairs < MAX_ANSWER_REPAIRS:
                self._answer_repairs += 1
                self._holds = report
                return orchestrator.repair_message(wrong, "The report holds, but these answers to people do not. Repair them, and the "
                                                          "findings where they contradict each other, and submit the whole report again:"), True
            if wrong:
                self._log("answers to people that do not hold wait for the next review: " + "; ".join(wrong)[:500])
            self.report = report
            if unclear:
                # The report stands from here on, whatever becomes of this question.
                self._asks_time = True
                return (
                    "The report is accepted and does not change any more. One thing before you end: say where its time went. "
                    f"Call {orchestrator.SUBMIT_REPORT} once more with time_explained and time_causes; everything else in that "
                    "call is ignored.\n" + "\n".join(f"- {problem}" for problem in unclear)
                    + f"\n\nWhat was measured:\n{timing.metrics_text(self.measured())}"), True
        return "accepted", False

    def _answers_to_people(self, args: Dict[str, Any], report: orchestrator.Report) -> List[str]:
        """Put the answers that hold into ``report``; what is wrong with the others. They never cost the report."""
        waiting = self.waiting()
        if not waiting:
            return []
        try:
            report.answers, wrong = orchestrator.read_answers(
                args, report, self._look_up, waiting, self._offered_replies, self.published, self.titles_match)
        except (review_tools.GitTimeout, OSError) as exc:
            self._log(f"the answers to people could not be checked and wait for the next review: {exc}")
            return []
        return wrong

    def settle_for_what_holds(self) -> None:
        """The run is over: a report that only waited for better answers to people is the report."""
        with self._lock:
            if self.report is None:
                self.report = self._holds

    def _explain(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        """A call after the accepted report: at most the words about its time are taken from it."""
        if self._asks_time:
            self._asks_time = False
            self._take_explanation(args)
        return "accepted", False

    def _take_explanation(self, args: Dict[str, Any]) -> List[str]:
        """Keep what these arguments say about the time, beside what an earlier call said; what is still missing."""
        found, unclear = timing.check(args, self.measured())
        self.explained = timing.Explanation(found.text or self.explained.text, found.causes or self.explained.causes)
        return unclear

    def _opened(self) -> bool:
        return self._own_reader.opened > 0 or any(run.opened for run in self.runs)

    def _look_up(self, path: str, side: str, quote: str) -> Optional[int]:
        try:
            return orchestrator.find_quote(self.change.file_text(path, side), quote)
        except review_tools.GitTimeout:
            raise  # nobody looked: the quote is neither there nor missing
        except review_tools.ToolError:
            return None

    # ------------------------------------------------------------- outcome
    def raised(self) -> Dict[str, orchestrator.Raised]:
        with self._lock:
            return {item.id: item for run in self.runs for item in run.raised}

    def results(self) -> List[Dict[str, Any]]:
        """Every finished run's result as the reviewer returned it, a kept one marked ``reused``."""
        with self._lock:
            return [
                {**run.result, "reused": True} if run.reused else dict(run.result)
                for run in self.runs if run.result is not None
            ]

    def read_by(self) -> Dict[str, FrozenSet[str]]:
        """Agent id -> the files its runs in this session opened in full and answered for; the orchestrator is one of them."""
        found: Dict[str, FrozenSet[str]] = {orchestrator.ID: self.coverage.read_by(orchestrator.ID)}
        with self._lock:
            for run in self.runs:
                if run.failed:
                    continue  # what it saw it never spoke of: no thread is resolved on that
                found[run.agent] = found.get(run.agent, frozenset()) | self.coverage.read_by(run.name)
        return found


def _not_run(run: Run, why: str) -> Dict[str, Any]:
    return {"agent": run.agent, "summary": f"the reviewer did not run: {why}", "findings": [], "error": why, "not_run": True}


def _clip(value: Any) -> Any:
    if isinstance(value, int) and abs(value) > 10 ** 9:
        return "(a number that is none here)"  # no line, and one of thousands of digits cannot even be written as JSON
    return value if not isinstance(value, str) or len(value) <= orchestrator.MAX_TEXT_CHARS else value[: orchestrator.MAX_TEXT_CHARS]
