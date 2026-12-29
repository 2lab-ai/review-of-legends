"""A stand-in orchestrator for the tests that are not about it.

Many tests drive ``review_pr`` with a clone that is no git repository and with
``run_agent`` replaced, to look at what happens around the reviewers. With

    from tests.orchestration import everyone_reviews as setUpModule, reviews_end as tearDownModule

every review of that module is led by ``call_everyone``: it calls each reviewer
that may be called (but not one whose earlier result was kept), opens every
file for all of them, and hands in a report that settles nothing, so each
finding is posted as it was raised. The real orchestrator is tested in
test_orchestrator.py and test_review_session.py.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import orchestrator, review_tools
from code_review_service import service as svc

_patches: List[Any] = []
#: The sessions ``call_everyone`` led, newest last: what was under review, what was left out, the limit.
sessions: List[Any] = []
#: Files nobody opens (the test empties it again).
unopened: set = set()


class NoChange:
    """The change of a clone that is none: nothing is listed, nothing can be read."""

    commits = {review_tools.BEFORE: "b" * 40, review_tools.AFTER: "a" * 40}

    def files(self) -> tuple:
        return ()

    def hide(self, paths: Any) -> None:
        pass

    def paths(self, side: str = review_tools.AFTER) -> list:
        return []

    def file_text(self, path: str, side: str = review_tools.AFTER) -> str:
        raise review_tools.ToolError("there is no repository in this test")


def open_all(session: Any, who: str, paths: Any = None) -> None:
    """``who`` has opened the whole diff of ``paths`` (every file under review)."""
    for path in [path for path in session._in_review if path not in unopened] if paths is None else paths:
        session.coverage.add(who, review_tools.ChangedFile(path, "modified"), 3, 1, 1, 1)


def settle(session: Any, report: Dict[str, Any] | None = None) -> None:
    """Hand in ``report`` until it is accepted: past the repairs, the rules settle what it leaves open."""
    for _ in range(orchestrator.MAX_REPAIRS + 1):
        text, failed = session.call(orchestrator.SUBMIT_REPORT, {
            "summary": "stand-in report", "reviewer_choice": "", "findings": [], "not_posted": [], **(report or {}),
        })
        if not failed:
            return
    raise AssertionError(f"the report was never accepted: {text}")


def call_everyone(session: Any, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    sessions.append(session)
    session.connect_orchestrator(10 ** 6)
    session._own_reader.opened = 1
    kept = {run.agent for run in session.runs}
    open_all(session, orchestrator.ID)
    asked = [{"agent": agent, "instructions": "look"} for agent in session.agents if agent not in kept]
    if asked:
        text, failed = session.call(orchestrator.RUN_REVIEWERS, {"reviewers": asked})
        assert not failed, text
    for agent in session.agents:  # after the calls: a reviewer that connects starts with nothing opened
        open_all(session, agent)
    settle(session)
    return {"agent": orchestrator.ID, "summary": session.report.summary, "findings": []}


def _unless_it_reads_pulls(real: Any, answer: Any) -> Any:
    """``real`` for a client that can read a pull request again; most of these tests' clients know one that never changes."""
    return lambda client, *args: real(client, *args) if hasattr(client, "get_pr") else answer(client, *args)


def everyone_reviews() -> None:
    _patches.append((
        mock.patch.object(svc, "open_change", lambda *args: NoChange()),
        mock.patch.object(svc, "run_orchestrator", call_everyone),
        # There is no clone to compare GitHub's list with.
        mock.patch.object(review_tools, "differing", lambda *args: frozenset()),
        mock.patch.object(svc, "list_files_of_base", _unless_it_reads_pulls(
            svc.list_files_of_base, lambda client, pr, number: (client.list_files(number), str((pr.get("base") or {}).get("sha") or ""), True))),
        mock.patch.object(svc, "still_this_diff", _unless_it_reads_pulls(svc.still_this_diff, lambda *args: True)),
    ))
    for patch in _patches[-1]:
        patch.start()


def reviews_end() -> None:
    for patch in _patches.pop():
        patch.stop()
