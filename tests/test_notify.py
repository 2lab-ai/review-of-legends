"""Who is told about a review, on which channel, in which words, and that each message goes out once."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import contributors, gate, mentions, notify
from code_review_service import dashboard_execution as dx
from code_review_service import service as svc
from code_review_service.dashboard_store import DashboardStore
from tests.test_orchestrated_review import KEEP, Review, call, report

TOKEN = "xoxb-" + "1" * 24
BOT_PR = {"number": 7, "title": "Fix <b> & @channel", "html_url": "https://github.com/acme-corp/app/pull/7",
          "user": {"login": "helper[bot]", "type": "Bot"}}
PERSON_PR = {**BOT_PR, "user": {"login": "Octo", "type": "User"}}
TIME = {"total": 1740, "queued": 480, "usual": {"low": 1080, "middle": 1300, "high": 1800, "samples": 9}}
FACTS = {"repo": "acme-corp/app", "number": 7, "title": BOT_PR["title"], "url": BOT_PR["html_url"]}


class Stored(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.store = DashboardStore(self.folder / "d.sqlite3")
        self.config = {"notifications": {"slack": {"token_file": str(self.folder / "slack.token")}}}

    def token(self, text: str = TOKEN, mode: int = 0o600) -> None:
        path = self.folder / "slack.token"
        path.write_text(text + "\n", encoding="utf-8")
        os.chmod(path, mode)

    def verified(self, login: str, email: str) -> None:
        code = contributors.new_verify_code()
        self.store.create_contributor_code(email, contributors.code_hash(code), login)
        self.assertEqual(self.store.consume_contributor_code(contributors.code_hash(code), login), email)


class RecipientsTest(Stored):
    def found(self, pr: dict, *messages: str, **block) -> list:
        config = {"notifications": {**self.config["notifications"], **block}}
        asked = []
        people = notify.recipients(pr, notify.everyone(config, self.store), notify.settings(config)["bot_authors"],
                                   lambda: asked.append(1) or messages)
        self.asked = bool(asked)
        return [person.login for person in people]

    def test_a_persons_pull_request_is_theirs(self) -> None:
        self.assertEqual(self.found(PERSON_PR, "Co-Authored-By: Else <else@company.example>"), ["Octo"])
        self.assertFalse(self.asked, "the commits are only read for a bot's")

    def test_a_bots_pull_request_belongs_to_the_people_behind_it(self) -> None:
        self.verified("octo", "octo@company.example")
        trailer = "fix\n\nCo-Authored-By: Octo Cat <Octo@Company.example>\nCo-authored-by: Model <noreply@vendor.example>"
        self.assertEqual(self.found(BOT_PR, trailer, trailer), ["octo"])
        self.assertEqual(self.found({**BOT_PR, "assignees": [{"login": "hub"}, {"login": "other[bot]", "type": "Bot"}]}), ["hub"])

    def test_an_address_nobody_here_has_is_no_recipient(self) -> None:
        self.assertEqual(self.found(BOT_PR, "Co-Authored-By: Victim <victim@company.example>"), [])

    def test_the_people_configured_for_a_bot_are_the_last_resort(self) -> None:
        self.assertEqual(self.found(BOT_PR, bot_authors={"Helper[bot]": ["octo"]}), ["octo"])
        self.verified("hub", "hub@company.example")
        self.assertEqual(self.found(BOT_PR, "Co-Authored-By: H <hub@company.example>", bot_authors={"helper[bot]": ["octo"]}), ["hub"])

    def test_what_was_saved_beats_the_config_and_a_proved_address_comes_first(self) -> None:
        config = {"notifications": {"people": [
            {"github": "Octo", "emails": ["Old@company.example"], "slack": "U0123ABCD", "channels": ["github"]}, {"github": "hub"}]}}
        self.store.set_notify_person("octo", {"channels": ["slack"], "events": ["started", "done"]}, "admin")
        self.verified("octo", "octo@company.example")
        person = notify.everyone(config, self.store)["octo"]
        self.assertEqual((person.channels, person.events, person.slack_id), (("slack",), ("started", "done"), "U0123ABCD"))
        self.assertEqual(person.emails, ("octo@company.example", "old@company.example"))
        self.assertIsNone(notify.everyone(config, self.store)["hub"].channels)


class ChoiceTest(Stored):
    def test_who_never_chose_gets_slack_when_they_can_be_found_there(self) -> None:
        known, unknown = notify.Person("a", emails=("a@company.example",)), notify.Person("b")
        self.assertEqual([person.reached_on(ready) for person in (known, unknown) for ready in (True, False)], [("slack",), (), (), ()])
        self.assertEqual(notify.Person("a", channels=(), slack_id="U0123ABCD").reached_on(True), ())
        self.assertEqual([known.wants(event) for event in notify.EVENTS], [False, True, True])

    def test_the_words_of_the_command(self) -> None:
        both = {"channels": ["slack", "github"]}
        for said, wanted in {
            "": {}, "slack": {"channels": ["slack"]}, "GitHub, Slack": both, "slack+github": both, "off": {"channels": []},
            "start on": {"events": ["started", "done", "failed"]}, "start off": {"events": ["done", "failed"]},
            "me": None, "slack please": None, "start": None, "start now": None, "off slack": None,
        }.items():
            with self.subTest(said=said):
                self.assertEqual(notify.parse(said, notify.DEFAULT_EVENTS), wanted)

    def test_a_long_line_about_notifications_is_feedback(self) -> None:
        self.assertEqual(mentions.parse_command("notify slack github").kind, mentions.NOTIFY)
        self.assertEqual(mentions.parse_command("notify people only once per push please").kind, mentions.FEEDBACK)

    def ask(self, line: str, login: str = "Octo", updated: str = "2026-12-30T10:00:00Z", number: int = 1, **config) -> str:
        request = mentions.Request("issue", number, 7, login, "", mentions.parse_command(line), line, updated=updated)
        return mentions.apply_command(self.store, "acme-corp/app", request, {**self.config, **config},
                                      notifications=lambda asked: notify.answer(self.store, {**self.config, **config}, "acme-corp/app", asked, self.ready))

    ready = True

    def test_a_person_sets_it_with_a_comment_and_reads_what_applies(self) -> None:
        english = {"mentions": {"default_reply_language": "en"}}
        reply = self.ask("notify slack", **english)
        self.assertTrue(reply.startswith(mentions.REPLY_MARKER + "\n@Octo"))
        self.assertIn("Saved. Notifications about reviews of your pull requests: **Slack direct message**. "
                      "Sent when a review is: finished, could not be finished. Your Slack account is not known yet.", reply)
        self.assertIn("[dashboard](https://rol.company.example/#notifications)",
                      self.ask("notify", dashboard={"public_url": "https://rol.company.example/"}, **english))
        self.verified("octo", "octo@company.example")
        self.assertIn("Your Slack account is known.", self.ask("notify", **english))
        self.assertIn("started, finished", self.ask("notify start on", updated="2026-12-30T10:01:00Z", **english))
        self.assertIn("`slack please` is no setting I know, so nothing changed.", self.ask("notify slack please", **english))
        self.assertIn("받지 않기", self.ask("notify off", updated="2026-12-30T10:02:00Z"))
        self.assertEqual(self.store.notify_people()[0]["channels"], [])

    def test_an_older_command_changes_nothing(self) -> None:
        self.ask("notify github", updated="2026-12-30T10:05:00Z")
        self.assertIn("더 최근에 남긴 알림 설정", self.ask("notify slack", updated="2026-12-30T10:00:00Z"))
        self.assertEqual(self.store.notify_people()[0]["channels"], ["github"])

    def test_switched_off_it_says_so_and_saves_nothing(self) -> None:
        self.assertIn("알림이 꺼져 있습니다", self.ask("notify slack", notifications={"enabled": False}))
        self.assertEqual(self.store.notify_people(), [])

    def test_the_link_is_made_without_a_contributor_gate_too(self) -> None:
        code = contributors.new_verify_code()
        self.store.create_contributor_code("octo@company.example", contributors.code_hash(code), "octo")
        line = f"verify {code}"
        request = mentions.Request("issue", 1, 7, "octo", "u", mentions.parse_command(line), line)
        self.assertIn("연결했습니다", gate.Gatekeeper().handle_command(None, self.store, self.config, "acme-corp/app", request))
        self.assertEqual(notify.everyone(self.config, self.store)["octo"].emails, ("octo@company.example",))
        other = request._replace(login="thief", url="v")
        self.assertIn("만료된 코드", gate.Gatekeeper().handle_command(None, self.store, self.config, "acme-corp/app", other))

    def test_what_cannot_be_saved(self) -> None:
        for fields in ({"channels": ["pager"]}, {"channels": "slack"}, {"events": ["test"]}, {"slack_id": "octo"}, {"slack_id": None},
                       {"emails": ["no address"]}, {"emails": ["a@b.example"] * 9}, {"password": "x"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                notify.check_fields(fields)
        self.assertEqual(notify.check_fields({"channels": None, "events": ["failed", "done"], "emails": ["A@b.example", "a@b.example"], "slack_id": ""}),
                         {"channels": None, "events": ["done", "failed"], "emails": ["a@b.example"], "slack_id": ""})

    def test_the_config_is_checked_when_it_is_loaded(self) -> None:
        shipped = json.loads((ROOT / "config" / "reviewer.json").read_text(encoding="utf-8"))
        path = self.folder / "reviewer.json"
        for block in ([], {"enabled": 1}, {"slack": "x"}, {"slack": {"token": "xoxb"}, "token": 1}, {"bot_authors": {"b": "octo"}}, {"people": [{"github": "a b"}]},
                      {"people": [{"github": "octo", "slack": "nope"}]}):
            with self.subTest(block=block):
                path.write_text(json.dumps({**shipped, "notifications": block}), encoding="utf-8")
                with self.assertRaisesRegex(svc.ServiceError, "config.notifications"):
                    svc.load_config(path)


class MessageTest(unittest.TestCase):
    def test_a_finished_review(self) -> None:
        text = notify.message("done", "slack", "en", {
            **FACTS, "review_url": "https://github.com/acme-corp/app/pull/7#r1", "counts": {2: 6, 1: 1}, "time": TIME, "explained": "Security followed twelve callers."})
        self.assertEqual(text.split("\n"), [
            "*Review finished*: <https://github.com/acme-corp/app/pull/7|acme-corp/app #7 Fix &lt;b&gt; &amp; @\u200bchannel>",
            "1 × P1, 6 × P2. Fix the P0/P1 before you merge.",
            "It took 29 min (usually 18 to 30 min), after 8 min in the queue.",
            "*Why it took that long*: Security followed twelve callers.",
            "<https://github.com/acme-corp/app/pull/7#r1|Open the review>"])

    def test_on_github_the_markup_is_markdown_and_nobody_else_is_mentioned(self) -> None:
        text = notify.message("done", "github", "en", {**FACTS, "title": "[x](http://e.example) @team `code`", "counts": {2: 1}, "time": {**TIME, "total": 60}})
        self.assertIn(r"\[x\](http://e.example) @" + "\u200b" + r"team \`code\`](https://github.com/acme-corp/app/pull/7)", text)
        self.assertIn("1 × P2. Nothing that blocks merging.", text)
        self.assertNotIn("Why it took", text, "a short review needs no reason")

    def test_started_failed_and_a_test(self) -> None:
        self.assertIn("It should be done at 19:20 to 19:32 KST.", notify.message("started", "slack", "en", {**FACTS, "until": "19:20 to 19:32 KST", "time": TIME}))
        failed = notify.message("failed", "slack", "ko", {**FACTS, "reason": "only 1/3 agents <b>succeeded"})
        self.assertIn("이유: only 1/3 agents &lt;b&gt;succeeded", failed)
        self.assertIn("This is a test message", notify.message("test", "slack", "en", {}))

    def test_an_address_that_is_none_is_no_link(self) -> None:
        self.assertNotIn("|", notify.message("done", "slack", "en", {**FACTS, "url": "https://x|<!channel>", "counts": {}}).split("\n")[0].split("*: ")[1])


class SlackServer:
    def __init__(self, answers: list) -> None:
        self.calls: list = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                fields = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                owner.calls.append((self.path, fields, self.headers["Authorization"]))
                status, body, headers = answers.pop(0)
                if status == 0:
                    return self.connection.close()
                raw = json.dumps(body).encode()
                self.send_response(status)
                for name, value in {**headers, "Content-Length": str(len(raw))}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(raw)

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}/api/"
        threading.Thread(target=self.http.serve_forever, args=(0.05,), daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()


OK = (200, {"ok": True}, {})
FOUND = (200, {"ok": True, "user": {"id": "U0123ABCD"}}, {})


class SendingTest(Stored):
    def setUp(self) -> None:
        super().setUp()
        self.token()
        self.now = 1_000_000.0
        self.log: list = []
        self.store.set_notify_person("octo", {"emails": ["octo@company.example"]}, "admin")

    def notifier(self, answers: list, client=None) -> notify.Notifier:
        self.slack = SlackServer(answers)
        self.addCleanup(self.slack.close)
        return notify.Notifier(lambda: self.config, self.folder, lambda: self.store, lambda repo: client, self.log.append,
                               slack=lambda token: notify.Slack(token, self.slack.url), clock=lambda: self.now)

    def queue(self, run: str = "r1", login: str = "octo", channel: str = "slack", event: str = "done") -> bool:
        with mock.patch("code_review_service.dashboard_store.time.time", lambda: self.now):
            return self.store.add_notice(run, login, event, channel, "acme-corp/app", 7, "hello")

    def state(self) -> tuple:
        row = self.store.last_notices()["octo"]
        return row["status"], row["error"]

    def test_a_message_goes_to_the_account_behind_the_address(self) -> None:
        notifier = self.notifier([FOUND, OK, OK])
        self.queue()
        self.assertFalse(self.queue(), "once per attempt, person, event and channel")
        self.assertEqual((notifier.drain(), notifier.drain()), (1, 0))
        self.queue("r2")
        notifier.drain()
        self.assertEqual([path for path, _, _ in self.slack.calls], ["/api/users.lookupByEmail", "/api/chat.postMessage", "/api/chat.postMessage"])
        self.assertEqual((self.slack.calls[1][1]["channel"], self.slack.calls[1][1]["text"], self.slack.calls[1][2]), ("U0123ABCD", "hello", f"Bearer {TOKEN}"))
        self.assertEqual(self.state(), ("sent", ""))
        self.assertNotIn(TOKEN, "".join(self.log))

    def test_a_refusal_is_final_and_says_why(self) -> None:
        for answers, said in (([(200, {"ok": False, "error": "users_not_found"}, {})], "no Slack account is known"),
                              ([FOUND, (200, {"ok": False, "error": "account_inactive"}, {})], "Slack: account_inactive")):
            with self.subTest(said=said):
                self.queue(said)
                self.assertEqual(self.notifier(answers).drain(), 1)
                self.assertEqual(self.state()[0], "failed")
                self.assertIn(said, self.state()[1])

    def test_when_slack_asks_to_wait_it_waits(self) -> None:
        notifier = self.notifier([FOUND, (429, {}, {"Retry-After": "70"}), OK])
        self.queue()
        notifier.drain()
        self.assertEqual(self.state()[0], "queued")
        self.now += 60
        self.assertEqual(notifier.drain(), 0)
        self.now += 11
        notifier.drain()
        self.assertEqual(self.state()[0], "sent")

    def test_it_gives_up_after_five_tries(self) -> None:
        notifier = self.notifier([(500, {}, {})] * 9)
        self.queue()
        for _ in range(9):
            notifier.drain()
            self.now += 3600 / 2
        self.assertEqual((self.state()[0], len(self.slack.calls)), ("failed", 5))

    def test_what_may_have_arrived_is_not_sent_again(self) -> None:
        for lost in ((500, {}, {}), (0, {}, {})):
            with self.subTest(lost=lost[0]):
                notifier = self.notifier([FOUND, lost, OK])
                self.queue(f"r{lost[0]}")
                notifier.drain()
                self.now += 9999
                self.assertEqual((self.state()[0], notifier.drain()), ("unknown", 0))

    def test_one_being_sent_when_the_daemon_stopped_is_not_sent_again(self) -> None:
        self.queue()
        self.assertEqual(self.store.claim_notice(self.now, 999)["attempts"], 1)
        notifier = self.notifier([])
        notifier.recover()
        self.assertEqual((self.state()[0], notifier.drain()), ("unknown", 0))

    def test_old_news_is_not_sent(self) -> None:
        self.queue()
        self.now += notify.MAX_AGE_SECONDS + 1
        self.assertEqual((self.notifier([]).drain(), self.state()[0]), (0, "expired"))

    def test_a_token_others_can_read_is_not_used(self) -> None:
        self.assertTrue(notify.slack_ready(self.config, self.folder))
        for text, mode in ((TOKEN, 0o644), ("hunter2", 0o600)):
            self.token(text, mode)
            self.assertFalse(notify.slack_ready(self.config, self.folder))
        self.queue()
        self.notifier([]).drain()
        self.assertIn("does not hold a bot token", self.state()[1])
        self.assertNotIn("hunter2", self.state()[1])

    def test_a_mention_replaces_the_one_before(self) -> None:
        class Client:
            comments = [{"id": 1, "user": {"login": "rol[bot]"}, "body": notify.NOTICE_MARKER % "octo" + "\n@octo old"},
                        {"id": 2, "user": {"login": "rol[bot]"}, "body": notify.NOTICE_MARKER % "hub" + "\n@hub theirs"},
                        {"id": 3, "user": {"login": "someone"}, "body": notify.NOTICE_MARKER % "octo" + "\ncopied"}]
            deleted: list = []

            def bot_login(self):
                return "rol[bot]"

            def create_issue_comment(self, number, body):
                self.comments.append({"id": 9, "user": {"login": "rol[bot]"}, "body": body})
                return self.comments[-1]

            def list_issue_comments(self, number):
                return self.comments

            def delete_issue_comment(self, comment_id):
                self.deleted.append(comment_id)

        client = Client()
        self.queue(channel="github")
        self.notifier([], client).drain()
        self.assertEqual((client.comments[-1]["body"], client.deleted, self.state()[0]), (notify.NOTICE_MARKER % "octo" + "\n@octo hello", [1], "sent"))


class InTheReviewTest(Review):
    """What a review puts into the outbox; the fake store of the harness gets a real one beside it."""

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.outbox = DashboardStore(Path(folder.name) / "d.sqlite3")
        self.outbox.set_notify_person("x", {"slack_id": "U0123ABCD", "events": ["started", "done", "failed"], "channels": ["slack"]}, "admin")
        original = dx.DashboardRecorder.tell

        def tell(recorder, *args, **kwargs):
            with mock.patch.object(recorder, "_store", self.outbox):
                return original(recorder, *args, **kwargs)

        patch = mock.patch.object(dx.DashboardRecorder, "tell", tell)
        patch.start()
        self.addCleanup(patch.stop)

    def told(self) -> list:
        with self.outbox._connect() as conn:
            return [(row["event"], row["login"], row["text"]) for row in conn.execute("SELECT * FROM notices ORDER BY id")]

    def test_started_and_done(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        self.assertTrue(self.review(mentions={"default_reply_language": "en"}))
        (started, login, first), (done, _, last) = self.told()
        self.assertEqual((started, login, done), ("started", "x", "done"))
        self.assertIn("cannot be said yet", first)
        self.assertIn("1 × P1. Fix the P0/P1 before you merge.", last)

    def test_a_failure_is_told_once_nothing_is_tried_again(self) -> None:
        self.lead = [[("diff", {})]]
        self.assertFalse(self.review())
        self.assertEqual([event for event, _, _ in self.told()], ["started"], "it is tried again by itself")
        self.assertFalse(self.review(auto_retry_attempts=1))
        event, _, text = self.told()[-1]
        self.assertEqual(event, "failed")
        self.assertIn("the orchestrator handed in no report", text)

    def test_a_store_that_fails_never_costs_the_review(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        with mock.patch.object(self.outbox, "add_notice", side_effect=RuntimeError("down")):
            self.assertTrue(self.review())


if __name__ == "__main__":
    unittest.main()
