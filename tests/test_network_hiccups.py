"""A connection that breaks for a moment costs neither a review nor ten minutes, and a review never lands twice."""

from __future__ import annotations

import http.client
import io
import json
import shutil
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import service as svc
from tests.orchestration import everyone_reviews as setUpModule, reviews_end as tearDownModule  # noqa: F401
from tests.test_progress_comment import _FakeClient, _make_config

#: The real one: setUpModule puts a stand-in in its place for the whole module.
list_files_of_base = svc.list_files_of_base


class Answer(io.BytesIO):
    """An HTTP answer; ``breaks`` is raised while its body is read."""

    headers = Message()

    def __init__(self, payload: object = None, breaks: Exception | None = None) -> None:
        super().__init__(json.dumps(payload).encode())
        self.breaks = breaks

    def read(self, *args: object) -> bytes:
        if self.breaks is not None:
            raise self.breaks
        return super().read(*args)


BROKEN = (
    ("while it is read", lambda: Answer(breaks=TimeoutError("The read operation timed out"))),
    ("before it came", lambda: http.client.RemoteDisconnected("Remote end closed connection without response")),
    ("half way", lambda: Answer(breaks=http.client.IncompleteRead(b"{"))),
    ("in the handshake", lambda: urllib.error.URLError("[SSL: UNEXPECTED_EOF_WHILE_READING]")),
)


def client() -> svc.GitHubClient:
    with mock.patch.object(svc.GitHubClient, "_load_token", return_value="t" * 20):
        return svc.GitHubClient("o/r")


def answering(answers: list):
    """``urlopen`` whose requests get ``answers`` in turn, and the methods and URLs asked for."""
    asked: list = []

    def urlopen(request, timeout=None):
        answer = answers[len(asked)]
        asked.append((request.get_method(), request.full_url))
        if isinstance(answer, Exception):
            raise answer
        return answer

    return mock.patch.object(svc.urllib.request, "urlopen", urlopen), asked


class RequestTest(unittest.TestCase):
    def refused(self, method: str, answer: object) -> svc.ServiceError:
        """The error of one call whose only request gets ``answer``."""
        patch, asked = answering([answer])
        with patch, self.assertRaises(svc.ServiceError) as caught:
            client().request(method, "repos/o/r/pulls/1", {} if method != "GET" else None)
        self.assertEqual(len(asked), 1)
        return caught.exception

    def test_an_answer_lost_on_the_way_is_a_transport_error_whatever_broke(self) -> None:
        for name, broken in BROKEN:
            for method in ("POST", "GET"):
                with self.subTest(name, method=method):
                    error = self.refused(method, broken())
                    self.assertTrue(error.transport_error)
                    self.assertTrue(svc.post_outcome_is_uncertain(error), "GitHub may have posted it")

    def test_a_refusal_whose_text_breaks_off_keeps_its_status(self) -> None:
        for code, uncertain in ((502, True), (422, False)):
            for breaks in (TimeoutError("timed out"), http.client.IncompleteRead(b"{")):
                with self.subTest(code, breaks=breaks):
                    error = self.refused("POST", urllib.error.HTTPError(
                        "https://api.github.com", code, "no", Message(), Answer(breaks=breaks)))
                    self.assertEqual((error.status_code, svc.post_outcome_is_uncertain(error)), (code, uncertain))

    def test_who_the_bot_is_is_asked_again_after_no_answer(self) -> None:
        """An empty name kept for good would make every progress update a new comment."""
        patch, _ = answering([TimeoutError("timed out"), Answer({"login": "bot"})])
        gh = client()
        with patch:
            with self.assertRaises(svc.ServiceError):
                gh.bot_login()
            self.assertEqual(gh.bot_login(), "bot")


class ReadAgainTest(unittest.TestCase):
    def listing(self, answers: list):
        """``(what list_files_of_base answers or raises, the URLs, the pauses)``."""
        pauses: list = []
        patch, asked = answering(answers)
        with patch, mock.patch.object(svc.time, "sleep", pauses.append), mock.patch.object(svc, "log"):
            try:
                result = list_files_of_base(client(), {"base": {"sha": "b" * 40}, "head": {"sha": "a" * 40}}, 1)
            except svc.ServiceError as exc:
                result = exc
        return result, [url.split("/pulls/1")[1].split("?")[0] for _, url in asked], pauses

    def test_the_listing_an_attempt_hangs_on_is_made_again(self) -> None:
        for name, broken in BROKEN:
            with self.subTest(name):
                current = {"base": {"sha": "b" * 40}, "head": {"sha": "a" * 40}}
                (files, base, confirmed), urls, pauses = self.listing(
                    [broken(), broken(), Answer([{"filename": "a"}]), broken(), Answer(current)])
                self.assertEqual((files, base, confirmed), ([{"filename": "a"}], "b" * 40, True))
                self.assertEqual((urls, pauses), (["/files"] * 3 + [""] * 2, [1.0, 5.0, 1.0]))

    def test_it_gives_up_after_three(self) -> None:
        error, urls, _ = self.listing([broken() for _, broken in BROKEN])
        self.assertTrue(error.transport_error)
        self.assertEqual(len(urls), 3)

    def test_an_answer_that_came_is_not_asked_for_again(self) -> None:
        error, urls, pauses = self.listing([urllib.error.HTTPError("https://api.github.com", 502, "Bad gateway", Message(), io.BytesIO(b"down"))])
        self.assertEqual((error.status_code, len(urls), pauses), (502, 1, []))


class PostedOnceTest(unittest.TestCase):
    def test_a_review_whose_answer_was_lost_is_not_posted_again(self) -> None:
        lost = svc.ServiceError("GitHub API POST failed: TimeoutError: The read operation timed out")
        lost.transport_error = True
        client = _FakeClient()
        client.create_review = mock.Mock(side_effect=lost)
        state: dict = {"reviewed": {}}
        kept: list = []
        upsert = client.upsert_issue_comment

        def progress(number, marker, body):
            if "Failed to post PR review" in body:
                kept.append(dict(state["reviewed"]))
            return upsert(number, marker, body)

        client.upsert_issue_comment = progress
        pr = {"number": 3, "head": {"sha": "abc123456789"}, "title": "t", "body": "", "user": {"login": "x"}}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
             mock.patch.object(svc, "run_agent", lambda agent, *a, **k: {"agent": agent["id"], "summary": "", "findings": []}):
            with self.assertRaises(svc.ServiceError):
                svc.review_pr(client, _make_config(Path(tmp) / "work"), ROOT / "config" / "reviewer.json", pr, state)
        self.assertTrue(kept[0]["3"]["post_outcome_unknown"], "in the ledger before anything else goes over the network")
        self.assertTrue(svc.head_already_reviewed(state, 3, "abc123456789"), "the poll loop leaves this commit alone")


class CloneTest(unittest.TestCase):
    def setUp(self) -> None:
        self.logged: list = []

    def clone(self, codes: list, timeout: int = 900, took: float = 0.0):
        """Clone with ``gh`` ending in ``codes``; every other command works. ``(error, clones, pauses, was the rest removed)``."""
        clones: list = []
        pauses: list = []

        self.allowed: list = []
        self.clock = 0.0

        def run(args, timeout, cwd=None, env=None):
            if "clone" in args:
                self.allowed.append(timeout)
                self.clock += took
                target = Path(args[4])
                clones.append(target.exists())
                code = codes[len(clones) - 1]
                if code:
                    target.mkdir()
                    (target / "half").write_text("x", encoding="utf-8")
                return mock.Mock(returncode=code, stdout="", stderr="unexpected EOF" if code else "")
            return mock.Mock(returncode=0, stdout="abc123456789\n" if "rev-parse" in args else "", stderr="")

        def sleep(seconds):
            pauses.append(seconds)
            self.clock += seconds

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(svc, "run_command", run), \
             mock.patch.object(svc.time, "sleep", sleep), mock.patch.object(svc.time, "monotonic", lambda: self.clock), \
             mock.patch.object(svc, "log", self.logged.append):
            try:
                svc.clone_pr_source("o/r", 9, "abc123456789", Path(tmp) / "src", timeout=timeout)
                return None, clones, pauses
            except svc.ServiceError as exc:
                return exc, clones, pauses

    def test_a_clone_the_network_broke_is_made_again_in_an_empty_directory(self) -> None:
        self.assertEqual(self.clone([1, 1, 0]), (None, [False, False, False], [1.0, 5.0]))
        self.assertEqual(self.logged, ["cloning o/r for pr #9 failed (exit 1), trying again in 1s",
                                       "cloning o/r for pr #9 failed (exit 1), trying again in 5s"])

    def test_the_third_failure_is_the_attempts(self) -> None:
        error, clones, _ = self.clone([1, 1, 1])
        self.assertIn("failed to clone o/r: unexpected EOF", str(error))
        self.assertEqual(len(clones), 3)

    def test_no_time_left_is_no_second_try(self) -> None:
        error, clones, _ = self.clone([1, 0], timeout=1)
        self.assertEqual((type(error), len(clones)), (svc.ServiceError, 1))

    def test_all_tries_share_one_time_limit(self) -> None:
        self.clone([1, 1, 0], timeout=100, took=40)
        self.assertEqual(self.allowed, [100, 59.0, 14.0])

        def slow_removal(path):
            shutil.rmtree(path)
            self.clock += 100
            return 0

        with mock.patch.object(svc, "_remove_tree", slow_removal):
            error, clones, _ = self.clone([1, 0], timeout=100)
        self.assertIn("unexpected EOF", str(error), "the error is the clone's, not that of one begun with no time left")
        self.assertEqual(len(clones), 1)


if __name__ == "__main__":
    unittest.main()
