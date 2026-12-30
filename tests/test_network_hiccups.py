"""A connection that breaks for a moment costs neither a review nor ten minutes, and a review never lands twice."""

from __future__ import annotations

import http.client
import io
import json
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


class RequestTest(unittest.TestCase):
    def ask(self, method: str, answers: list, **options: object):
        """``(result or error, requests made, pauses)`` of one call whose requests get ``answers`` in turn."""
        self.sent = 0
        pauses: list = []

        def urlopen(request, timeout=None):
            answer = answers[self.sent]
            self.sent += 1
            if isinstance(answer, Exception):
                raise answer
            return answer

        client = svc.GitHubClient("o/r")
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), mock.patch.object(client, "_auth_token", lambda: "t" * 20), \
             mock.patch.object(svc.time, "sleep", pauses.append):
            try:
                return client.request(method, "repos/o/r/pulls/1", {} if method != "GET" else None, **options), pauses
            except svc.ServiceError as exc:
                return exc, pauses

    def test_an_answer_lost_on_the_way_is_a_transport_error_whatever_broke(self) -> None:
        for name, broken in BROKEN:
            with self.subTest(name):
                error, _ = self.ask("POST", [broken()])
                self.assertIsInstance(error, svc.ServiceError)
                self.assertTrue(error.transport_error)
                self.assertTrue(svc.post_outcome_is_uncertain(error), "GitHub may have posted it")
                self.assertEqual(self.sent, 1, "what may have been done is never asked for again")

    def test_a_read_is_tried_again(self) -> None:
        for name, broken in BROKEN:
            with self.subTest(name):
                result, pauses = self.ask("GET", [broken(), broken(), Answer({"number": 1})])
                self.assertEqual((result, pauses), ({"number": 1}, [1.0, 5.0]))

    def test_it_gives_up_after_three(self) -> None:
        error, _ = self.ask("GET", [broken() for _, broken in BROKEN])
        self.assertTrue(error.transport_error)
        self.assertEqual(self.sent, 3)

    def test_an_answer_that_came_is_not_asked_for_again(self) -> None:
        refused = urllib.error.HTTPError("https://api.github.com", 502, "Bad gateway", Message(), io.BytesIO(b"down"))
        error, _ = self.ask("GET", [refused])
        self.assertEqual((error.status_code, self.sent), (502, 1))

    def test_a_request_with_a_deadline_is_its_callers_business(self) -> None:
        error, _ = self.ask("GET", [BROKEN[0][1]()], deadline=svc.time.monotonic() + 30)
        self.assertEqual((error.transport_error, self.sent), (True, 1))


class PostedOnceTest(unittest.TestCase):
    def test_a_review_whose_answer_was_lost_is_not_posted_again(self) -> None:
        lost = svc.ServiceError("GitHub API POST failed: TimeoutError: The read operation timed out")
        lost.transport_error = True
        client = _FakeClient()
        client.create_review = mock.Mock(side_effect=lost)
        state: dict = {"reviewed": {}}
        pr = {"number": 3, "head": {"sha": "abc123456789"}, "title": "t", "body": "", "user": {"login": "x"}}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
             mock.patch.object(svc, "run_agent", lambda agent, *a, **k: {"agent": agent["id"], "summary": "", "findings": []}):
            with self.assertRaises(svc.ServiceError):
                svc.review_pr(client, _make_config(Path(tmp) / "work"), ROOT / "config" / "reviewer.json", pr, state)
        self.assertTrue(state["reviewed"]["3"]["post_outcome_unknown"])
        self.assertTrue(svc.head_already_reviewed(state, 3, "abc123456789"), "the poll loop leaves this commit alone")


class CloneTest(unittest.TestCase):
    def clone(self, codes: list, timeout: int = 900):
        """Clone with ``gh`` ending in ``codes``; every other command works. ``(error, clones, pauses, was the rest removed)``."""
        clones: list = []
        pauses: list = []

        def run(args, timeout, cwd=None, env=None):
            if "clone" in args:
                target = Path(args[4])
                clones.append(target.exists())
                code = codes[len(clones) - 1]
                if code:
                    target.mkdir()
                    (target / "half").write_text("x", encoding="utf-8")
                return mock.Mock(returncode=code, stdout="", stderr="unexpected EOF" if code else "")
            return mock.Mock(returncode=0, stdout="abc123456789\n" if "rev-parse" in args else "", stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(svc, "run_command", run), \
             mock.patch.object(svc.time, "sleep", pauses.append), mock.patch.object(svc, "log"):
            try:
                svc.clone_pr_source("o/r", 9, "abc123456789", Path(tmp) / "src", timeout=timeout)
                return None, clones, pauses
            except svc.ServiceError as exc:
                return exc, clones, pauses

    def test_a_clone_the_network_broke_is_made_again_in_an_empty_directory(self) -> None:
        self.assertEqual(self.clone([1, 1, 0]), (None, [False, False, False], [1.0, 5.0]))

    def test_the_third_failure_is_the_attempts(self) -> None:
        error, clones, _ = self.clone([1, 1, 1])
        self.assertIn("failed to clone o/r: unexpected EOF", str(error))
        self.assertEqual(len(clones), 3)

    def test_no_time_left_is_no_second_try(self) -> None:
        error, clones, _ = self.clone([1, 0], timeout=1)
        self.assertEqual((type(error), len(clones)), (svc.ServiceError, 1))


if __name__ == "__main__":
    unittest.main()
