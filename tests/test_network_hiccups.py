"""A connection that breaks for a moment costs neither a review nor ten minutes, and a review never lands twice."""

from __future__ import annotations

import http.client
import io
import json
import shutil
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import scheduler
from code_review_service import service as svc
from tests.orchestration import everyone_reviews as setUpModule, reviews_end as tearDownModule  # noqa: F401
from tests.test_progress_comment import _FakeClient, _make_config

#: The real one: setUpModule puts a stand-in in its place for the whole module.
list_files_of_base = svc.list_files_of_base


class Answer(io.BytesIO):
    """An HTTP answer; ``breaks`` is raised while its body is read."""

    def __init__(self, payload: object = None, breaks: Exception | None = None, raw: bytes | None = None, kind: str = "application/json",
                 status: int = 200, github: bool = True) -> None:
        super().__init__(json.dumps(payload).encode() if raw is None else raw)
        self.breaks, self.status, self.headers = breaks, status, Message()
        self.headers["Content-Type"] = kind + "; charset=utf-8"
        if github:
            self.headers["X-GitHub-Request-Id"] = "0AB1:2"

    def read(self, *args: object) -> bytes:
        if self.breaks is not None:
            raise self.breaks
        return super().read(*args)


BROKEN = (
    ("while it is read", lambda: Answer(breaks=TimeoutError("The read operation timed out"))),
    ("before it came", lambda: http.client.RemoteDisconnected("Remote end closed connection without response")),
    ("half way", lambda: Answer(breaks=http.client.IncompleteRead(b"{"))),
    ("in the middle of a word", lambda: Answer(raw=b'[{"filename": "')),
    ("inside a letter", lambda: Answer(raw='"é'.encode()[:-1])),
    ("in the handshake", lambda: urllib.error.URLError("[SSL: UNEXPECTED_EOF_WHILE_READING]")),
)


class Line:
    """A socket whose other end says ``said`` to whatever it is sent."""

    def __init__(self, said: bytes) -> None:
        self.said = said

    def sendall(self, data: bytes) -> None:
        pass

    def makefile(self, *args: object, **kwargs: object) -> io.BytesIO:
        return io.BytesIO(self.said)

    def setsockopt(self, *args: object) -> None:
        pass

    def close(self) -> None:
        pass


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

    def test_an_empty_answer_to_a_read_is_none(self) -> None:
        self.assertTrue(self.refused("GET", Answer(raw=b"")).transport_error)
        patch, _ = answering([Answer(raw=b"", status=204), Answer(raw=b"", status=201)])
        with patch:
            self.assertEqual([client().request("GET", "x"), client().request("POST", "x", {})], [None, None], "one that has no content")

    def test_an_answer_lost_on_the_way_is_a_transport_error_whatever_broke(self) -> None:
        for name, broken in BROKEN:
            for method in ("POST", "GET"):
                with self.subTest(name, method=method):
                    error = self.refused(method, broken())
                    self.assertTrue(error.transport_error)
                    self.assertTrue(svc.post_outcome_is_uncertain(error), "GitHub may have posted it")

    def test_a_refusal_whose_text_breaks_off_keeps_its_status(self) -> None:
        limited = urllib.error.HTTPError("https://api.github.com", 429, "slow down", Message(), Answer(breaks=TimeoutError()))
        self.assertEqual(self.refused("GET", limited).status_code, 429, "it needs no text to say: not now")
        for code, uncertain in ((502, True), (422, False)):
            for breaks in (TimeoutError("timed out"), http.client.IncompleteRead(b"{")):
                with self.subTest(code, breaks=breaks):
                    error = self.refused("POST", urllib.error.HTTPError(
                        "https://api.github.com", code, "no", Message(), Answer(breaks=breaks)))
                    self.assertEqual((error.status_code, svc.post_outcome_is_uncertain(error)), (code, uncertain))

    def test_a_limit_that_the_headers_tell_needs_no_text(self) -> None:
        for name, value in (("Retry-After", "60"), ("X-RateLimit-Remaining", "0")):
            for method in ("GET", "POST"):
                headers = Message()
                headers[name] = value
                with self.subTest(name, method=method):
                    error = self.refused(method, urllib.error.HTTPError("https://api.github.com", 403, "no", headers, Answer(breaks=TimeoutError())))
                    self.assertTrue(scheduler._rate_limit_refusal(error))
                    self.assertFalse(getattr(error, "transport_error", False), "it is not asked again at once")

    def test_a_limit_in_other_words_is_one_too(self) -> None:
        headers = Message()
        headers["Retry-After"] = "60"
        said = {"message": "You have triggered an abuse detection mechanism"}
        for given, limited in ((headers, True), (Message(), False)):
            error = self.refused("POST", urllib.error.HTTPError("https://api.github.com", 403, "no", given, Answer(said)))
            self.assertEqual((scheduler._rate_limit_refusal(error), "abuse detection" in str(error)), (limited, True))

    def test_a_refused_read_whose_text_breaks_off_is_no_answer(self) -> None:
        """Its text tells a missing file from a missing commit, and a limit from a lost permission."""
        for code in (403, 404):
            with self.subTest(code):
                broken = urllib.error.HTTPError("https://api.github.com", code, "no", Message(), Answer(breaks=http.client.IncompleteRead(b"{")))
                error = self.refused("GET", broken)
                self.assertEqual((error.transport_error, hasattr(error, "status_code")), (True, False))
                patch, _ = answering([urllib.error.HTTPError("https://api.github.com", code, "no", Message(), Answer(breaks=TimeoutError()))])
                with patch, self.assertRaises(svc.ServiceError):
                    client().repository_file(".github/rol.config", "a" * 40)

    def unsent(self, connecting: Exception, proxy: str = "", says: bytes = b"") -> svc.ServiceError:
        """The error of a POST whose connection fails in http.client itself, the way ``connecting`` says."""
        proxies = {"https": proxy} if proxy else {}
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
        kwargs = {"return_value": Line(says)} if proxy else {"side_effect": connecting}
        with mock.patch.object(svc.urllib.request, "urlopen", opener.open), mock.patch("socket.create_connection", **kwargs), \
             mock.patch.object(svc.urllib.request, "proxy_bypass", lambda host: False), self.assertRaises(svc.ServiceError) as caught:
            client().request("POST", "repos/o/r/pulls/1/reviews", {})
        return caught.exception

    def test_a_post_that_never_left_is_no_unknown_outcome(self) -> None:
        refused = self.unsent(OSError(), "http://proxy.example:3128", b"HTTP/1.1 407 No entry for http://user:secret@proxy.example\r\n\r\n")
        self.assertIn("the proxy answered 407", str(refused))
        for name, error in (
            ("no name", self.unsent(socket.gaierror(8, "nodename nor servname provided"))),
            ("no route", self.unsent(OSError(65, "No route to host"))),
            ("a proxy that talks nonsense", self.unsent(OSError(), "http://proxy.example:3128", b"nonsense from http://user:secret@proxy.example\r\n")),
            ("a proxy that refuses", refused),
        ):
            with self.subTest(name):
                self.assertEqual((error.transport_error, error.request_sent), (True, False))
                self.assertFalse(svc.post_outcome_is_uncertain(error), "no review can be there: the commit is tried again")
                self.assertNotIn("secret", str(error), "this text reaches the pull request")

    def test_a_review_github_took_is_posted_although_the_answer_breaks_off(self) -> None:
        for name, answer in (("in time", Answer(breaks=TimeoutError("timed out"))), ("in the text", Answer(raw=b"{"))):
            patch, asked = answering([answer])
            with self.subTest(name), patch:
                self.assertEqual(client().create_review(1, "a" * 40, "body", []), {})
                self.assertEqual(len(asked), 1)

    def test_a_page_of_something_in_between_is_no_success(self) -> None:
        for answer in (Answer(raw=b"<html>blocked</html>", kind="text/html"), Answer(breaks=TimeoutError(), kind="text/html"),
                       Answer(raw=b'{"error": "blocked', github=False)):
            patch, _ = answering([answer])
            with patch, self.assertRaises(svc.ServiceError) as caught:
                client().create_review(1, "a" * 40, "body", [])
            self.assertTrue(svc.post_outcome_is_uncertain(caught.exception))

    def test_a_status_github_took_is_set_although_the_answer_breaks_off(self) -> None:
        patch, asked = answering([Answer(breaks=TimeoutError()), urllib.error.HTTPError("https://api.github.com", 422, "no", Message(), Answer())])
        with patch:
            client().create_commit_status("a" * 40, "success", "fine")
            with self.assertRaises(svc.ServiceError):
                client().create_commit_status("a" * 40, "success", "fine")
        self.assertEqual(len(asked), 2)

    def test_a_post_that_is_sent_elsewhere_posted_nothing(self) -> None:
        """urllib would follow it as a GET, and whatever became of that would be taken for the POST's."""
        moved = b"HTTP/1.1 301 Moved Permanently\r\nLocation: https://api.github.com/repositories/7/%s\r\nContent-Length: 90\r\n\r\n"
        there = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with mock.patch.object(svc.urllib.request, "urlopen", opener.open), mock.patch("ssl.SSLContext.wrap_socket", lambda self, sock, **more: sock), \
             mock.patch("socket.create_connection") as connect:
            connect.side_effect = [Line(moved % b"pulls/1/reviews")]
            with self.assertRaisesRegex(svc.ServiceError, "redirected and not carried out") as caught:
                client().create_review(1, "a" * 40, "body", [])
            self.assertEqual((connect.call_count, svc.post_outcome_is_uncertain(caught.exception)), (1, False))
            connect.side_effect = [Line(moved.replace(b"90", b"0") % b"pulls/1/files"), Line(there)]
            self.assertEqual(client().list_files(1), [], "a read may go where the repository is now")

    def test_a_log_that_cannot_be_written_undoes_nothing(self) -> None:
        with mock.patch("builtins.print", side_effect=BrokenPipeError()):
            svc.log("posted")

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

    def test_it_does_not_begin_again_after_its_time(self) -> None:
        for took, tries in ((svc.READ_AGAIN_SECONDS - 3, 2), (svc.READ_AGAIN_SECONDS, 1)):  # a pause of one second fits, five do not
            clock = {"now": 0.0}

            def slow() -> None:
                read.append(clock["now"])
                clock["now"] += took if len(read) == 1 else 0
                error = svc.ServiceError("broke")
                error.transport_error = True
                raise error

            read: list = []
            with mock.patch.object(svc.time, "monotonic", lambda: clock["now"]), mock.patch.object(svc, "log"), \
                 mock.patch.object(svc.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds)), self.assertRaises(svc.ServiceError):
                svc.read_again(slow)
            self.assertEqual(len(read), tries)

    def test_it_gives_up_after_three(self) -> None:
        error, urls, _ = self.listing([broken() for _, broken in BROKEN[:3]])
        self.assertTrue(error.transport_error)
        self.assertEqual(len(urls), 3)

    def test_an_answer_that_came_is_not_asked_for_again(self) -> None:
        error, urls, pauses = self.listing([urllib.error.HTTPError("https://api.github.com", 502, "Bad gateway", Message(), io.BytesIO(b"down"))])
        self.assertEqual((error.status_code, len(urls), pauses), (502, 1, []))


    def test_a_long_listing_is_not_begun_a_third_time(self) -> None:
        clock = iter(range(0, 1000, 100))
        with mock.patch.object(svc.time, "monotonic", lambda: float(next(clock))):
            error, urls, _ = self.listing([broken() for _, broken in BROKEN[:3]])
        self.assertTrue(error.transport_error)
        self.assertEqual(len(urls), 2)

    def test_a_listing_whose_token_could_not_be_fetched_is_made_again(self) -> None:
        unsent = svc.ServiceError("GitHub App token failed: gaierror")
        unsent.transport_error, unsent.request_sent = True, False
        with mock.patch.object(svc.GitHubClient, "_auth_token", side_effect=[unsent, "t" * 20, "t" * 20]):
            (files, _, confirmed), _, pauses = self.listing([Answer([]), Answer({"base": {"sha": "b" * 40}, "head": {"sha": "a" * 40}})])
        self.assertEqual((files, confirmed, pauses), ([], True, [1.0]))


class PostedOnceTest(unittest.TestCase):
    def test_a_review_whose_answer_was_lost_is_not_posted_again(self) -> None:
        lost = svc.ServiceError("GitHub API POST failed: TimeoutError: The read operation timed out")
        lost.transport_error = True
        client = _FakeClient()
        client.create_review = mock.Mock(side_effect=lost)
        client.repo = "owner/repo"
        state: dict = {"reviewed": {}}
        saved: list = []
        statuses: list = []
        upsert = client.upsert_issue_comment

        def progress(number, marker, body):
            if "Failed to post PR review" in body:
                # What a daemon that starts again at this moment would find.
                saved.append((svc.load_state(state_path), list(statuses)))
            return upsert(number, marker, body)

        client.upsert_issue_comment = progress
        def set_status(sha, state, description, url="", context=""):
            statuses.append((context, state))
            if len(saved_first) == 0 and state != "pending":
                saved_first.append(svc.load_state(state_path))
                unsent = svc.ServiceError("GitHub API POST failed: gaierror")
                unsent.request_sent = False
                raise unsent

        saved_first: list = []
        client.create_commit_status = set_status
        pr = {"number": 3, "head": {"sha": "abc123456789"}, "title": "t", "body": "", "user": {"login": "x"}}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
             mock.patch.object(svc, "run_agent", lambda agent, *a, **k: {"agent": agent["id"], "summary": "", "findings": []}):
            state_path = Path(tmp) / "state.json"
            config = _make_config(Path(tmp) / "work")
            config["agents"][0]["required"] = True
            with self.assertRaises(svc.ServiceError):
                svc.review_pr(client, config, ROOT / "config" / "reviewer.json", pr, state, state_path=state_path, full_state=state)
        ((ledger, shown),) = saved
        self.assertTrue(ledger["reviewed"]["3"]["post_outcome_unknown"], "on disk before anything else goes over the network")
        self.assertTrue(saved_first[0]["reviewed"]["3"]["post_outcome_unknown"], "before the first status too")
        required = [state for context, state in statuses if "required" in context]
        self.assertEqual(required, ["pending", "error"])
        self.assertEqual([context.split("/")[1] for context, state in shown if state != "pending"][:2], ["required", "reviewed"],
                         "first what a merge waits for: nothing sets it later")
        self.assertTrue(svc.head_already_reviewed(state, 3, "abc123456789"), "the poll loop leaves this commit alone")

    def attempt(self, state: dict, set_status, base: str = "main", **patches) -> _FakeClient:
        """A review of PR 3 whose first agent is a required one; ``set_status(state_name)`` may raise."""
        client = _FakeClient()
        client.repo = "owner/repo"
        client.create_commit_status = lambda sha, name, description, url="", context="": set_status(name) if "required" in context else None
        pr = {"number": 3, "head": {"sha": "abc123456789"}, "base": {"ref": base}, "title": "t", "body": "", "user": {"login": "x"}}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
             mock.patch.object(svc, "run_agent", lambda agent, *a, **k: {"agent": agent["id"], "summary": "", "findings": []}):
            self.state_path = Path(tmp) / "state.json"
            config = _make_config(Path(tmp) / "work")
            config["agents"][0]["required"] = True
            svc.review_pr(client, config, ROOT / "config" / "reviewer.json", pr, state, state_path=self.state_path, full_state=state)
        return client

    def test_what_a_merge_waits_for_is_on_disk_with_the_review_until_github_has_it(self) -> None:
        state: dict = {"reviewed": {}}
        on_disk: list = []

        def set_status(name: str) -> None:
            if name != "pending":
                on_disk.append(svc.load_state(self.state_path)["reviewed"]["3"].get(svc.VERDICT))
                raise TimeoutError("timed out")

        self.attempt(state, set_status)
        (kept,) = on_disk
        self.assertEqual((kept["context"], kept["state"]), ("review-of-legends/required/main", "success"), "a stop at this moment leaves it to the watcher")
        self.assertEqual(state["reviewed"]["3"][svc.VERDICT], kept, "and so does a lost connection")
        with mock.patch.object(svc, "head_already_reviewed", return_value=False):
            self.attempt(state, lambda name: None)
        self.assertNotIn(svc.VERDICT, state["reviewed"]["3"])

    def test_an_attempt_takes_back_what_an_earlier_one_could_not_say(self) -> None:
        state: dict = {"reviewed": {"3": {"head_sha": "abc123456789", svc.VERDICT: {"state": "success"}}}}
        seen: list = []

        def set_status(name: str) -> None:
            seen.append((name, dict(state["reviewed"]["3"])))
            raise TimeoutError("timed out")

        with mock.patch.object(svc, "list_files_of_base", side_effect=svc.ServiceError("away")), mock.patch.object(svc, "head_already_reviewed", return_value=False), \
             self.assertRaises(svc.ServiceError):
            self.attempt(state, set_status)
        self.assertEqual(seen[0], ("pending", {"head_sha": "abc123456789"}), "an old success must not go out over this attempt's check")


class CloneTest(unittest.TestCase):
    def setUp(self) -> None:
        self.logged: list = []

    def clone(self, codes: list, timeout: int = 900, took: float = 0.0):
        """Clone with ``gh`` ending in ``codes``; every other command works. ``(error, clones, pauses, was the rest removed)``."""
        clones: list = []
        pauses: list = []

        self.allowed = []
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

    def test_what_cannot_be_removed_ends_the_tries(self) -> None:
        with mock.patch.object(svc, "_remove_tree", return_value=0):
            error, clones, _ = self.clone([1, 128])
        self.assertIn("unexpected EOF", str(error))
        self.assertEqual(len(clones), 1, "git would only say that the directory is not empty")

    def test_the_third_failure_is_the_attempts(self) -> None:
        error, clones, _ = self.clone([1, 1, 1])
        self.assertIn("failed to clone o/r: unexpected EOF", str(error))
        self.assertEqual(len(clones), 3)

    def test_no_time_left_is_no_second_try(self) -> None:
        error, clones, _ = self.clone([1, 0], timeout=1)
        self.assertEqual((type(error), len(clones)), (svc.ServiceError, 1))

    def test_all_tries_share_one_time_limit(self) -> None:
        self.clone([1, 1, 0], timeout=200, took=40)
        self.assertEqual(self.allowed, [200, 159.0, 114.0])
        self.clone([1, 1, 0], timeout=100, took=40)
        self.assertEqual(self.allowed, [100], "one with less than a minute left would only be cut off")

    def test_a_fetch_the_network_broke_is_made_again_the_same_way(self) -> None:
        for wanted in ("refs/pull/9/head", "b" * 40):
            fetches: list = []

            def run(args, timeout, cwd=None, env=None):
                if args[-1] == wanted:
                    fetches.append((args, env))
                    return mock.Mock(returncode=0 if len(fetches) == 3 else 1, stdout="", stderr="early EOF")
                return mock.Mock(returncode=1 if "cat-file" in args else 0, stdout="abc123456789\n" if "rev-parse" in args else "", stderr="")

            with self.subTest(wanted), tempfile.TemporaryDirectory() as tmp, mock.patch.object(svc, "run_command", run), \
                 mock.patch.object(svc.time, "sleep"), mock.patch.object(svc, "log"):
                svc.clone_pr_source("o/r", 9, "abc123456789", Path(tmp) / "src", base_sha="b" * 40, env={"GIT": "auth"})
                self.assertEqual(len(fetches), 3)
                self.assertEqual(fetches, [fetches[0]] * 3)
                self.assertEqual(fetches[0][1], {"GIT": "auth"})

        def slow_removal(path):
            shutil.rmtree(path)
            self.clock += 200
            return 0

        with mock.patch.object(svc, "_remove_tree", slow_removal):
            error, clones, _ = self.clone([1, 0], timeout=200)
        self.assertIn("unexpected EOF", str(error), "the error is the clone's, not that of one begun with no time left")
        self.assertEqual(len(clones), 1)


if __name__ == "__main__":
    unittest.main()
