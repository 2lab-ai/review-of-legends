"""Who is told about a review, on which channel, in which words, and that each message goes out once."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import contributors, gate, mentions, notify, ui_diff
from code_review_service import dashboard_execution as dx
from code_review_service import service as svc
from code_review_service.dashboard_store import DashboardStore
from tests.test_orchestrated_review import KEEP, Review, call, report
from tests.test_review_tools import commit, git, make_change

TOKEN = "xoxb-" + "1" * 24
OCTO, HUB = 5001, 5002  # the numbers of their accounts
BOT_PR = {"number": 7, "title": "Fix <b> & @channel", "html_url": "https://github.com/acme-corp/app/pull/7",
          "user": {"login": "helper[bot]", "type": "Bot"}}
PERSON_PR = {**BOT_PR, "user": {"login": "Octo", "type": "User", "id": OCTO}}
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

    def verified(self, login: str, email: str, user_id: int = OCTO) -> None:
        code = contributors.new_verify_code()
        self.store.create_contributor_code(email, contributors.code_hash(code), login)
        self.assertEqual(self.store.consume_contributor_code(contributors.code_hash(code), login, user_id=user_id), email)


class RecipientsTest(Stored):
    def found(self, pr: dict, trailers: str = "", **block) -> list:
        config = {"notifications": {**self.config["notifications"], **block}}
        found = notify.recipients(pr, notify.everyone(config, self.store), notify.settings(config)["bot_authors"], notify.co_authors(trailers))
        return [(person.user_id, person.login) for person in found]

    def test_a_persons_pull_request_is_theirs(self) -> None:
        self.verified("else", "else@company.example", HUB)
        self.assertEqual(self.found(PERSON_PR, "Else <else@company.example>"), [(OCTO, "Octo")])

    def test_a_bots_pull_request_belongs_to_the_people_behind_it(self) -> None:
        self.verified("octo", "octo@company.example")
        trailers = "Octo Cat <Octo@Company.example>\nModel <noreply@vendor.example>\n"
        self.assertEqual(self.found(BOT_PR, trailers * 2), [(OCTO, "octo")])
        assigned = {**BOT_PR, "assignees": [{"login": "hub", "id": HUB}, {"login": "other[bot]", "type": "Bot", "id": 9}, {"login": "Octo", "id": OCTO}]}
        self.assertEqual(self.found(assigned, trailers), [(HUB, "hub"), (OCTO, "Octo")])

    def test_an_address_nobody_here_has_is_no_recipient(self) -> None:
        self.assertEqual(self.found(BOT_PR, "Victim <victim@company.example>"), [])

    def test_the_people_configured_for_a_bot_are_the_last_resort(self) -> None:
        block = {"bot_authors": {"Helper[bot]": ["Octo"]}, "people": [{"github": "octo", "id": OCTO}]}
        self.assertEqual(self.found(BOT_PR, **block), [(OCTO, "octo")])
        self.verified("hub", "hub@company.example", HUB)
        self.assertEqual(self.found(BOT_PR, "H <hub@company.example>", **block), [(HUB, "hub")])

    def test_a_choice_beats_the_config_and_a_proved_address_comes_first(self) -> None:
        config = {"notifications": {"people": [
            {"github": "Octo", "id": OCTO, "emails": ["Old@company.example"], "slack": "U0123ABCD", "channels": ["github"], "events": []},
            {"github": "hub", "id": HUB}]}}
        person = notify.everyone(config, self.store)[OCTO]
        self.assertEqual([person.wants(event) for event in notify.EVENTS], [False] * 3, "an empty list is a choice too")
        self.store.set_notify_choice(OCTO, "octo", {"channels": ["slack"], "events": ["started", "done"]})
        self.verified("octo", "octo@company.example")
        person = notify.everyone(config, self.store)[OCTO]
        self.assertEqual((person.channels, person.events, person.slack_id), (("slack",), ("started", "done"), "U0123ABCD"))
        self.assertEqual(person.emails, ("octo@company.example", "old@company.example"))
        self.assertIsNone(notify.everyone(config, self.store)[HUB].channels)

    def test_a_login_that_changed_hands_takes_nothing_along(self) -> None:
        self.verified("octo", "octo@company.example")
        self.store.set_notify_choice(OCTO, "octo", {"channels": ["slack"]})
        config = {"notifications": {"people": [{"github": "octo", "id": OCTO, "slack": "U0123ABCD"}]}}

        def person(number: int, login: str = "octo") -> notify.Person:
            (found,) = notify.recipients({**PERSON_PR, "user": {"login": login, "type": "User", "id": number}}, notify.everyone(config, self.store), {})
            return found

        self.assertEqual(person(9999), notify.Person(9999, "octo"))
        self.assertEqual((person(OCTO, "renamed").login, person(OCTO, "renamed").slack_id), ("renamed", "U0123ABCD"), "the account keeps it all under a new name")
        # The new holder chooses for themselves, and that takes nothing from the one before.
        self.store.set_notify_choice(9999, "octo", {"channels": ["github"]})
        self.assertEqual((person(9999).channels, person(OCTO).channels), (("github",), ("slack",)))

    def test_nobody_is_told_without_the_number_of_their_account(self) -> None:
        self.assertEqual(self.found({**PERSON_PR, "user": {"login": "Octo", "type": "User"}}), [])
        self.verified("old", "old@company.example", 0)
        self.assertEqual(notify.everyone(self.config, self.store), {}, "linked before the number was kept: it has to be linked again")

    def test_an_account_linked_again_has_its_newest_address(self) -> None:
        with mock.patch("code_review_service.dashboard_store._now", lambda: "2026-01-01T00:00:00+00:00"):
            self.verified("octo", "old@company.example")
        self.verified("renamed", "new@company.example")
        self.assertEqual(notify.everyone(self.config, self.store)[OCTO].emails, ("new@company.example",))
        self.verified("renamed", "hub@company.example", HUB)  # the login has a new holder
        self.assertEqual({number: person.emails for number, person in notify.everyone(self.config, self.store).items()}, {HUB: ("hub@company.example",)},
                         "the address before the last one does not come back")

    def test_a_store_of_an_earlier_version_keeps_only_the_newest_address_and_can_go_back(self) -> None:
        with self.store._write() as conn:
            conn.executemany(
                "INSERT INTO contributor_identities (login, display_login, email, user_id, verified_at) VALUES (?, ?, ?, ?, ?)",
                [("a", "a", "old@company.example", OCTO, "2026-01-01T00:00:00+00:00"), ("b", "b", "new@company.example", OCTO, "2026-02-01T00:00:00+00:00"),
                 ("c", "c", "c@company.example", 0, "2026-01-01T00:00:00+00:00"), ("d", "d", "d@company.example", 0, "2026-02-01T00:00:00+00:00")])
        store = DashboardStore(self.store.path)
        with store._connect() as conn:
            self.assertEqual([row["login"] for row in conn.execute("SELECT login FROM contributor_identities ORDER BY login")], ["b", "c", "d"],
                             "without a number nobody knows whose it is")
        # v1.9.0 asked GitHub about a message only when this said 1.
        store.add_notice("r1", OCTO, "b", "done", "slack", "acme-corp/app", 1, "hello")
        store.add_test_notice(OCTO, "b", "slack", "hello", 60)
        with store._connect() as conn:
            self.assertEqual([row["private"] for row in conn.execute("SELECT private FROM notices ORDER BY id")], [1, 0])


class ChoiceTest(Stored):
    def test_who_never_chose_gets_slack_when_they_can_be_found_there(self) -> None:
        known, unknown = notify.Person(1, "a", emails=("a@company.example",)), notify.Person(2, "b")
        self.assertEqual([person.reached_on(ready) for person in (known, unknown) for ready in (True, False)], [("slack",), (), (), ()])
        self.assertEqual(notify.Person(1, "a", channels=(), slack_id="U0123ABCD").reached_on(True), ())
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

    def ask(self, line: str, login: str = "Octo", updated: str = "2026-12-30T10:00:00Z", number: int = 1, user_id: int = OCTO, **config) -> str:
        request = mentions.Request("issue", number, 7, login, "", mentions.parse_command(line), line, updated=updated, user_id=user_id)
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
        # Of another repository, and about something else: it is no older choice of the channel.
        self.assertIn("저장했습니다", self.ask("notify start on", updated="2026-12-30T10:02:00Z"))
        self.assertEqual(self.store.notify_people()[0]["events"], ["started", "done", "failed"])

    def test_a_comment_read_once_more_does_not_undo_what_was_chosen_on_the_dashboard(self) -> None:
        self.ask("notify github", updated="2026-12-30T10:00:00Z")
        self.store.set_notify_choice(OCTO, "octo", {"channels": []}, at=time.time() + 10 ** 9)  # later, on the page
        self.assertIn("더 최근에 남긴 알림 설정", self.ask("notify github", updated="2026-12-30T10:00:00Z"))
        self.assertEqual(self.store.notify_people()[0]["channels"], [])

    def test_two_comments_of_one_second_end_the_same_in_whatever_order_they_are_read(self) -> None:
        for order in ((3, 4), (4, 3), (3, 4, 3)):
            with self.subTest(order=order):
                for number in order:
                    self.ask({3: "notify github", 4: "notify off"}[number], number=number)
                self.assertEqual(self.store.notify_people()[0]["channels"], [])
                self.store.set_notify_choice(OCTO, "octo", {"channels": None}, at=0)

    def test_a_full_table_makes_room_for_somebody_who_wants_nothing(self) -> None:
        self.verified("octo", "octo@company.example")
        with mock.patch("code_review_service.dashboard_store.MAX_NOTIFY_PEOPLE", 3):
            for number, login in ((OCTO, "octo"), (1, "a"), (2, "b"), (3, "c"), (HUB, "hub")):
                self.assertTrue(self.store.set_notify_choice(number, login, {"channels": []}, at=float(number if number < 9 else 10 ** 6)))
        self.assertEqual([row["user_id"] for row in self.store.notify_people()], [3, OCTO, HUB], "whoever is linked keeps their choice")

    def test_switched_off_it_says_so_and_saves_nothing(self) -> None:
        self.assertIn("알림이 꺼져 있습니다", self.ask("notify slack", notifications={"enabled": False}))
        self.assertEqual(self.store.notify_people(), [])

    def test_the_link_is_made_without_a_contributor_gate_too(self) -> None:
        code = contributors.new_verify_code()
        self.store.create_contributor_code("octo@company.example", contributors.code_hash(code), "octo")
        line = f"verify {code}"
        request = mentions.Request("issue", 1, 7, "octo", "u", mentions.parse_command(line), line, user_id=OCTO)
        keeper = gate.Gatekeeper()
        keeper._decisions[("acme-corp/gated", "octo", 1)] = (contributors.Decision(True, "verified"), 1e12)
        self.assertIn("연결했습니다", keeper.handle_command(None, self.store, self.config, "acme-corp/app", request))
        self.assertEqual(keeper._decisions, {}, "a repository with a gate decides again, on the new address")
        self.assertEqual(notify.everyone(self.config, self.store)[OCTO].emails, ("octo@company.example",))
        without = request._replace(command=mentions.parse_command("verify"), line="verify")
        self.assertIn("사용법", keeper.handle_command(None, self.store, self.config, "acme-corp/app", without))
        other = request._replace(login="thief", url="v")
        self.assertIn("만료된 코드", gate.Gatekeeper().handle_command(None, self.store, self.config, "acme-corp/app", other))

    def test_what_cannot_be_saved(self) -> None:
        for fields in ({"channels": ["pager"]}, {"channels": "slack"}, {"events": ["test"]}, {"slack_id": "octo"}, {"slack_id": None},
                       {"emails": ["no address"]}, {"emails": ["a@b.example"] * 9}, {"password": "x"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                notify.check_fields(fields)
        for fields in ({}, {"slack_id": "U0123ABCD"}, {"channels": [], "emails": ["a@b.example"]}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                notify.check_choice(fields)
        self.assertEqual(notify.check_fields({"channels": None, "events": ["failed", "done"], "emails": ["A@b.example", "a@b.example"], "slack_id": ""}),
                         {"channels": None, "events": ["done", "failed"], "emails": ["a@b.example"], "slack_id": ""})

    def test_the_config_is_checked_when_it_is_loaded(self) -> None:
        shipped = json.loads((ROOT / "config" / "reviewer.json").read_text(encoding="utf-8"))
        path = self.folder / "reviewer.json"
        for block in ([], {"enabled": 1}, {"slack": "x"}, {"slack": {"token": "xoxb"}, "token": 1}, {"bot_authors": {"b": "octo"}}, {"people": [{"github": "a b", "id": 1}]},
                      {"people": [{"github": "octo", "id": 1, "slack": "nope"}]}, {"people": [{"github": "octo"}]}, {"people": [{"github": "octo", "id": True}]},
                      {"bot_authors": {"b": ["octo"]}, "people": [{"github": "hub", "id": 1}]}):
            with self.subTest(block=block):
                path.write_text(json.dumps({**shipped, "notifications": block}), encoding="utf-8")
                with self.assertRaisesRegex(svc.ServiceError, "config.notifications"):
                    svc.load_config(path)

    def test_the_token_is_beside_the_config_itself_however_it_is_reached(self) -> None:
        shipped = json.loads((ROOT / "config" / "reviewer.json").read_text(encoding="utf-8"))
        (self.folder / "tree").mkdir()
        path = self.folder / "reviewer.json"
        path.write_text(json.dumps({**shipped, "notifications": {"slack": {"token_file": "slack.token"}}}), encoding="utf-8")
        (self.folder / "tree" / "reviewer.json").symlink_to(path)
        self.token()
        for way in (path, self.folder / "tree" / "reviewer.json"):
            self.assertTrue(notify.slack_ready(svc.load_config(way), way.parent), way)


class MessageTest(unittest.TestCase):
    def test_a_finished_review(self) -> None:
        text = notify.message("done", "slack", "en", {
            **FACTS, "review_url": "https://github.com/acme-corp/app/pull/7#r1", "counts": {2: 6, 1: 1}, "blocking": True, "time": TIME,
            "explained": "Security followed twelve callers."})
        self.assertEqual(text.split("\n"), [
            "*Review finished*: <https://github.com/acme-corp/app/pull/7|acme-corp/app #7 Fix &lt;b&gt; &amp; @\u200bchannel>",
            "1 × P1, 6 × P2. Some of it has to be fixed before you merge.",
            "It took 29 min (usually 18 to 30 min), after 8 min in the queue.",
            "*Why it took that long*: Security followed twelve callers.",
            "<https://github.com/acme-corp/app/pull/7#r1|Open the review>"])

    def test_the_result_is_that_of_the_review(self) -> None:
        def second(**facts) -> str:
            return notify.message("done", "slack", "en", {**FACTS, **facts}).split("\n", 1)[1]

        self.assertEqual(second(counts={None: 1}, blocking=True), "1 without a priority. Some of it has to be fixed before you merge.")
        self.assertEqual(second(counts={}, blocking=True), "Something has to be fixed before you merge.")
        self.assertEqual(second(counts={1: 1}, blocking=False), "1 × P1. Nothing that blocks merging.")
        self.assertEqual(second(counts={}, unread=1, files=2), "No findings.\nOnly a part was reviewed: nobody read 1 of the 2 files it covers.")

    def test_on_github_the_markup_is_markdown_and_nobody_else_is_mentioned(self) -> None:
        text = notify.message("done", "github", "en", {**FACTS, "title": "[x](http://e.example) @team `code`", "counts": {2: 1}, "time": {**TIME, "total": 60}})
        self.assertIn(r"\[x\](http:" + "\u200b" + "//e.example) @" + "\u200b" + r"team \`code\`](https://github.com/acme-corp/app/pull/7)", text)
        self.assertIn("1 × P2. Nothing that blocks merging.", text)
        self.assertNotIn("Why it took", text, "a short review needs no reason")

    def test_an_address_in_somebody_elses_words_is_no_link(self) -> None:
        for channel in notify.CHANNELS:
            text = notify.message("done", channel, "en", {**FACTS, "counts": {}, "time": TIME, "explained": "See HTTPS://evil.example/x or www.evil.example, as in other/repo#12."})
            self.assertIn("HTTPS:\u200b//evil.example/x or www\u200b.evil.example, as in other/repo#\u200b12.", text)

    def test_started_failed_and_a_test(self) -> None:
        self.assertIn("It should be done at 19:20 to 19:32 KST.", notify.message("started", "slack", "en", {**FACTS, "until": "19:20 to 19:32 KST", "time": TIME}))
        self.assertIn("필수 리뷰어가 끝내지 못했습니다. 대시보드에서", notify.message("failed", "slack", "ko", {**FACTS, "stage": "required"}))
        self.assertIn("The service ran into an error. Retry it", notify.message("failed", "slack", "en", {**FACTS, "stage": "/Users/me/key.pem"}))
        unknown = notify.message("failed", "slack", "en", {**FACTS, "stage": "unconfirmed"})
        self.assertIn("It is not known whether GitHub took the review.", unknown)
        self.assertNotIn("Retry", unknown, "that could post it twice")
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
        self.config["notifications"]["people"] = [{"github": "octo", "id": OCTO, "emails": ["octo@company.example"]}]

    def notifier(self, answers: list, client=None, **more) -> notify.Notifier:
        self.slack = SlackServer(answers)
        self.addCleanup(self.slack.close)
        client = client or self.github(chosen=False)
        return notify.Notifier(lambda: self.config, self.folder, lambda: self.store, lambda repo: client, self.log.append,
                               slack=lambda token: notify.Slack(token, self.slack.url), clock=lambda: self.now, **more)

    def queue(self, run: str = "r1", channel: str = "slack", event: str = "done", user_id: int = OCTO, pr: int = 7) -> bool:
        with mock.patch("code_review_service.dashboard_store.time.time", lambda: self.now):
            return self.store.add_notice(run, user_id, "octo", event, channel, "acme-corp/app", pr, "hello")

    def state(self) -> tuple:
        row = self.store.last_notices()[OCTO]
        return row["status"], row["error"]

    def statuses(self) -> list:
        with self.store._connect() as conn:
            return [row["status"] for row in conn.execute("SELECT status FROM notices ORDER BY id")]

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
        client = self.github()
        self.store.set_notify_choice(OCTO, "octo", {"channels": ["slack", "github"]})
        notifier = self.notifier([FOUND, (429, {}, {"Retry-After": "70"}), OK, OK], client)
        self.queue()
        self.queue("r2", pr=8)
        self.queue("r3", pr=9, channel="github")
        notifier.drain()
        self.assertEqual((self.statuses(), len(self.slack.calls)), (["queued", "queued", "sent"], 2), "nobody else asks Slack meanwhile; GitHub goes on")
        self.now += 60
        self.assertEqual(notifier.drain(), 0)
        self.now += 11
        self.assertEqual((notifier.drain(), self.statuses()), (2, ["sent"] * 3))
        with self.store._connect() as conn:
            self.assertEqual([row["attempts"] for row in conn.execute("SELECT attempts FROM notices")], [1, 1, 1], "waiting is no try")

    def test_it_gives_up_after_five_tries(self) -> None:
        notifier = self.notifier([(500, {}, {})] * 9)
        self.queue()
        for _ in range(9):
            notifier.drain()
            self.now += 3600 / 2
        self.assertEqual((self.state()[0], len(self.slack.calls)), ("failed", 5))

    def test_what_may_have_arrived_is_not_sent_again(self) -> None:
        for number, lost in enumerate(((500, {}, {}), (0, {}, {}), (200, {"ok": False, "error": "internal_error"}, {}),
                                       (200, {"ok": False, "error": "fatal_error"}, {}))):
            with self.subTest(lost=lost):
                notifier = self.notifier([FOUND, lost, OK])
                self.queue(f"r{number}")
                notifier.drain()
                self.now += 9999
                self.assertEqual((self.state()[0], notifier.drain()), ("unknown", 0))

    def test_one_being_sent_when_the_daemon_stopped_is_not_sent_again(self) -> None:
        self.queue()
        self.assertEqual(self.store.claim_notice(self.now, 999, notify.CHANNELS)["attempts"], 1)
        self.assertEqual((self.notifier([]).drain(), self.state()[0]), (0, "unknown"))

    def test_one_process_sends_at_a_time_and_leaves_alone_what_the_other_one_sends(self) -> None:
        self.queue()
        self.queue("r2", pr=8)
        other = DashboardStore(self.store.path)
        with other.turn_to_send() as mine:
            self.assertTrue(mine)
            other.claim_notice(self.now, 999, notify.CHANNELS)
            self.assertEqual((self.notifier([]).drain(), self.statuses()), (0, ["sending", "queued"]))
        self.notifier([FOUND, OK]).drain()
        self.assertEqual(self.statuses(), ["unknown", "sent"], "the other one has stopped before it knew")

    def test_nothing_new_begins_once_the_service_is_halted(self) -> None:
        for run in ("r1", "r2"):
            self.queue(run, pr=len(run) + int(run[1]))
        notifier = self.notifier([FOUND, OK], halted=lambda: len(self.slack.calls) > 0)
        self.assertEqual((notifier.drain(), self.statuses()), (1, ["sent", "queued"]))

    def test_what_fails_before_anything_was_sent_is_tried_again(self) -> None:
        self.queue()
        notifier = self.notifier([FOUND, OK])
        with mock.patch.object(self.store, "verified_addresses", side_effect=sqlite3.OperationalError("locked")):
            notifier.drain()
        self.assertEqual(self.state(), ("queued", "it could not be prepared: OperationalError"))
        self.now += notify.RETRY_SECONDS
        notifier.drain()
        self.assertEqual(self.state()[0], "sent")

    def test_an_older_result_does_not_come_after_a_newer_one(self) -> None:
        self.queue("a", event="failed")
        self.queue("b")
        self.queue("c", event="started")
        self.queue("other", pr=8)
        self.store.set_notify_choice(OCTO, "octo", {"events": ["started", "done", "failed"]})
        self.notifier([FOUND, OK, OK, OK]).drain()
        self.assertEqual(self.statuses(), ["dropped", "sent", "sent", "sent"])

    def test_a_store_that_comes_late_is_cleaned_up_as_well(self) -> None:
        self.queue()
        self.store.claim_notice(self.now, 999, notify.CHANNELS)
        notifier = self.notifier([])
        with mock.patch.object(notifier, "_store", lambda: None):
            self.assertEqual(notifier.drain(), 0)
        self.assertEqual(notifier.drain(), 0)
        self.assertEqual(self.state()[0], "unknown")

    def test_an_outcome_the_store_could_not_take_is_written_later_and_nothing_is_sent_twice(self) -> None:
        notifier = self.notifier([FOUND, OK])
        self.queue()
        with mock.patch.object(self.store, "finish_notice", side_effect=sqlite3.OperationalError("disk full")), self.assertRaises(sqlite3.Error):
            notifier.drain()
        self.assertEqual(self.state()[0], "sending")
        self.assertEqual(notifier.drain(), 0)
        self.assertEqual((self.state()[0], len(self.slack.calls)), ("sent", 2))

    def test_what_nobody_wants_any_more_is_not_sent(self) -> None:
        run = self.store.start_run("acme-corp/app", 7, "a" * 40)["id"]
        self.store.update_run(run, "succeeded")

        def off() -> None:
            self.store.set_notify_choice(OCTO, "octo", {"channels": []})

        def on_github() -> None:
            self.store.set_notify_choice(OCTO, "octo", {"channels": ["github"], "events": ["done", "started"]})

        def switched_off() -> None:
            self.config["notifications"]["enabled"] = False

        for name, change, event, why in (("one", off, "done", "not wanted"), ("two", on_github, "failed", "not wanted"),
                                         (run, on_github, "started", "has ended"), ("four", switched_off, "done", "switched off")):
            with self.subTest(why=why, event=event):
                self.queue(name, channel="github" if event == "started" else "slack", event=event, pr=len(name))
                change()
                self.assertEqual(self.notifier([]).drain(), 1)
                self.assertEqual(self.state()[0], "dropped")
                self.assertIn(why, self.state()[1])

    def test_a_review_goes_only_to_the_account_that_may_read_the_repository_now(self) -> None:
        """Whether the repository was public when the message was written says nothing about now."""
        for number, (answer, status) in enumerate((
                (("none", OCTO), "dropped"), (("read", OCTO), "sent"), ((None, 0), "dropped"), (("write", 9999), "dropped"), (svc.ServiceError("down"), "queued"))):
            client = self.github(chosen=False)
            client.collaborator.side_effect = [answer]
            client.login_of.side_effect = {OCTO: "octo-renamed"}.get
            with self.subTest(answer=answer):
                self.queue(f"r{number}", pr=number + 1)
                self.notifier([FOUND, OK], client).drain()
                self.assertEqual(self.state()[0], status)
                client.collaborator.assert_called_once_with("octo-renamed")

    def test_a_pause_github_asks_for_before_a_slack_message_is_no_try(self) -> None:
        limit = svc.ServiceError("429")
        limit.status_code = 429
        client = self.github(chosen=False)
        client.collaborator.side_effect = [limit, ("read", OCTO)]
        self.queue()
        notifier = self.notifier([FOUND, OK], client)
        notifier.drain()
        with self.store._connect() as conn:
            self.assertEqual([(row["status"], row["attempts"]) for row in conn.execute("SELECT * FROM notices")], [("queued", 0)])
        self.now += notify.GITHUB_LIMIT_SECONDS + 1
        notifier.drain()
        self.assertEqual(self.state()[0], "sent")

    def test_a_test_message_asks_nobody(self) -> None:
        client = self.github(chosen=False)
        self.store.add_test_notice(OCTO, "octo", "slack", "hello", 60)
        self.notifier([FOUND, OK], client).drain()
        self.assertEqual(self.state()[0], "sent")
        client.collaborator.assert_not_called()

    def test_a_mention_names_the_account_as_it_is_called_now(self) -> None:
        client = self.github()
        client.login_of.side_effect = {OCTO: "octo-renamed"}.get
        self.queue(channel="github")
        self.notifier([], client).drain()
        self.assertEqual(client.comments[-1]["body"], notify.NOTICE_MARKER % OCTO + "\n@octo-renamed hello")

    def test_what_an_account_is_called_is_the_word_of_that_account(self) -> None:
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="t" * 20):
            client = svc.GitHubClient("acme-corp/app")
        with mock.patch.object(client, "request", return_value={"id": OCTO, "login": "octo"}) as request:
            self.assertEqual(client.login_of(OCTO), "octo")
            request.assert_called_once_with("GET", f"user/{OCTO}")
        for answer in ({"id": OCTO + 1, "login": "other"}, {"id": OCTO}, None):
            with mock.patch.object(client, "request", return_value=answer), self.assertRaises(svc.ServiceError):
                client.login_of(OCTO)

    def test_whose_permission_github_answered_for(self) -> None:
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="t" * 20):
            client = svc.GitHubClient("acme-corp/app")
        with mock.patch.object(client, "request", return_value={"permission": "read", "user": {"login": "octo", "id": OCTO}}):
            self.assertEqual((client.collaborator("octo"), client.collaborator_permission("octo")), (("read", OCTO), "read"))
        gone = svc.ServiceError("404")
        gone.status_code = 404
        with mock.patch.object(client, "request", side_effect=gone):
            self.assertEqual(client.collaborator("octo"), (None, 0))

    def test_an_address_that_moves_to_somebody_else_is_looked_up_again(self) -> None:
        other = (200, {"ok": True, "user": {"id": "U0999WXYZ"}}, {})
        notifier = self.notifier([FOUND, OK, OK, other, OK])
        for number in range(3):
            self.queue(f"r{number}")
            notifier.drain()
            self.now += 40 * 60
        self.assertEqual([fields["channel"] for path, fields, _ in self.slack.calls if path.endswith("postMessage")], ["U0123ABCD", "U0123ABCD", "U0999WXYZ"])

    def test_one_test_message_at_a_time(self) -> None:
        def test() -> bool:
            with mock.patch("code_review_service.dashboard_store.time.time", lambda: self.now):
                return self.store.add_test_notice(OCTO, "octo", "slack", "hello", 60)

        self.assertEqual((test(), test()), (True, False))
        self.notifier([FOUND, OK]).drain()
        self.now += 30
        self.assertFalse(test())
        self.now += 31
        self.assertTrue(test())

    def test_old_news_is_not_sent(self) -> None:
        self.queue()
        self.now += notify.MAX_AGE_SECONDS + 1
        self.assertEqual((self.notifier([]).drain(), self.state()[0]), (0, "expired"))

    def test_a_token_others_can_read_is_not_used(self) -> None:
        self.assertTrue(notify.slack_ready(self.config, self.folder))
        for text, mode in ((TOKEN, 0o644), (TOKEN.replace("xoxb", "xoxp"), 0o600), ("hunter2", 0o600)):
            self.token(text, mode)
            self.assertFalse(notify.slack_ready(self.config, self.folder))
        self.token()
        (self.folder / "slack.token").rename(self.folder / "elsewhere")
        (self.folder / "slack.token").symlink_to(self.folder / "elsewhere")
        self.assertFalse(notify.slack_ready(self.config, self.folder), "where a link points can change while a sandbox is closed for the old place")
        (self.folder / "slack.token").unlink()
        self.token("hunter2")
        self.queue()
        self.notifier([]).drain()
        self.assertIn("does not hold a bot token", self.state()[1])
        self.assertNotIn("hunter2", self.state()[1])

    def github(self, chosen: bool = True) -> mock.Mock:
        if chosen:
            self.store.set_notify_choice(OCTO, "octo", {"channels": ["github"]})
        client = mock.Mock(comments=[], deleted=[])
        client.bot_login.return_value = "rol[bot]"
        client.login_of.return_value = "octo"
        client.collaborator.return_value = ("read", OCTO)
        client.create_issue_comment.side_effect = lambda number, body: client.comments.append(
            {"id": 9, "user": {"login": "rol[bot]"}, "body": body}) or client.comments[-1]
        client.list_issue_comments.side_effect = lambda number: client.comments
        client.delete_issue_comment.side_effect = client.deleted.append
        return client

    def test_a_mention_replaces_the_one_before(self) -> None:
        client = self.github()
        mine = notify.NOTICE_MARKER % OCTO
        client.comments = [{"id": 1, "user": {"login": "rol[bot]"}, "body": mine + "\n@octo old"},
                           {"id": 2, "user": {"login": "rol[bot]"}, "body": notify.NOTICE_MARKER % HUB + "\n@hub theirs"},
                           {"id": 3, "user": {"login": "someone"}, "body": mine + "\ncopied"},
                           {"id": 12, "user": {"login": "rol[bot]"}, "body": mine + "\n@octo newer, from another process"}]
        self.queue(channel="github")
        self.notifier([], client).drain()
        self.assertEqual((client.comments[-1]["body"], client.deleted, self.state()[0]), (mine + "\n@octo hello", [1], "sent"),
                         "never a newer one: two at once would remove each other")

    def test_a_mention_that_is_there_counts_whatever_happens_to_the_old_one(self) -> None:
        client = self.github()
        client.list_issue_comments.side_effect = svc.ServiceError("GitHub is away")
        self.queue(channel="github")
        self.notifier([], client).drain()
        self.assertEqual(self.state()[0], "sent")

    def test_a_rate_limit_at_github_is_waited_for(self) -> None:
        client = self.github()
        limit = svc.ServiceError("GitHub API POST failed: 403 You have exceeded a secondary rate limit")
        limit.status_code = 403
        client.create_issue_comment.side_effect = limit
        self.queue(channel="github")
        notifier = self.notifier([], client)
        notifier.drain()
        self.now += notify.GITHUB_LIMIT_SECONDS - 1
        self.assertEqual((self.state()[0], notifier.drain()), ("queued", 0))
        self.now += 2
        for headers, seconds in (({"Retry-After": "900"}, 900), ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(self.now) + 2400)}, 2400)):
            limit.__cause__ = urllib.error.HTTPError("https://api.github.com", 403, "slow down", headers, None)
            with self.subTest(headers=headers):
                self.assertEqual(notifier.drain(), 1)
                self.assertAlmostEqual(notifier._rests["github"] - self.now, seconds, delta=1)
                notifier._rests.clear()
                with self.store._write() as conn:
                    conn.execute("UPDATE notices SET due_at = 0")

    def test_mentions_leave_room_for_the_reviews(self) -> None:
        client = self.github()
        for number in range(1, 6):
            self.queue(f"r{number}", channel="github", pr=number)
        rests: list = []
        notifier = self.notifier([], client, github_rests=lambda: bool(rests))
        self.assertEqual((notifier.drain(), len(client.comments)), (3, 3))
        rests.append("the watcher was refused a moment ago")
        self.assertEqual(notifier.drain(), 0)
        rests.clear()
        self.assertEqual(notifier.drain(), 2)


class InTheReviewTest(Review):
    """What a review puts into the outbox; the fake store of the harness gets a real one beside it."""

    BLOCK = {"people": [{"github": "x", "id": HUB, "slack": "U0123ABCD", "events": ["started", "done", "failed"]}], "slack": {"token_file": "/slack.token"}}

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.outbox = DashboardStore(Path(folder.name) / "d.sqlite3")
        original = dx.DashboardRecorder.tell

        def tell(recorder, *args, **kwargs):
            with mock.patch.object(recorder, "_store", self.outbox):
                return original(recorder, *args, **kwargs)

        for patch in (mock.patch.object(dx.DashboardRecorder, "tell", tell), mock.patch.object(notify, "slack_ready", lambda *args: True)):
            patch.start()
            self.addCleanup(patch.stop)

    def told(self) -> list:
        with self.outbox._connect() as conn:
            return [(row["event"], row["login"], row["text"]) for row in conn.execute("SELECT * FROM notices ORDER BY id")]

    def review(self, **config):
        return super().review(**{"notifications": self.BLOCK, "mentions": {"default_reply_language": "en"}, **config})

    def test_started_and_done(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        self.assertTrue(self.review())
        (started, login, first), (done, _, last) = self.told()
        self.assertEqual((started, login, done), ("started", "x", "done"))
        self.assertIn("cannot be said yet", first)
        self.assertIn("1 × P1. Some of it has to be fixed before you merge.", last)
        self.assertNotIn("Only a part", last)

    def test_a_file_nobody_read_is_said(self) -> None:
        self.reads = [("diff", {"paths": ["src/rules.py"]})]
        self.lead = [[("diff", {"paths": ["src/rules.py"]})], [call("correctness")], [report([KEEP])], [report([KEEP])]]
        self.assertTrue(self.review())
        self.assertIn("Only a part was reviewed: nobody read 1 of the 2 files it covers.", self.told()[-1][2])

    def test_the_co_authors_of_a_bots_commits_are_read_from_the_reviewed_commits(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        seen = []
        original = notify.recipients
        with mock.patch.object(notify, "recipients", lambda pr, known, bots, addresses=(): seen.append(addresses) or original(pr, known, bots, addresses)), \
             mock.patch.object(svc.mentions, "pr_author", lambda pr: ("helper[bot]", True)), \
             mock.patch.object(svc, "commit_co_authors", side_effect=lambda *args: "X <x@company.example>\n") as read:
            block = {**self.BLOCK, "people": [{**self.BLOCK["people"][0], "emails": ["x@company.example"]}]}
            self.review(notifications=block)
            self.assertEqual(seen, [("x@company.example",)] * 2)
            with self.outbox._connect() as conn:
                self.assertEqual([row["user_id"] for row in conn.execute("SELECT * FROM notices")], [HUB] * 2)
            read.reset_mock()
            self.review(notifications={**block, "enabled": False})
            read.assert_not_called()

    def test_the_trailers_of_the_commits_under_review(self) -> None:
        """As git reads them: an example in the text is none, and a message in another encoding ends nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base, _ = make_change(repo, {"a": "1\n"}, {"a": "2\n"})
            git(repo, "config", "i18n.logOutputEncoding", "ISO-8859-1")
            commit(repo, {"a": "3\n"}, "fix\n\nWrite it like this:\n\nCo-Authored-By: Example <victim@company.example>\n\nand push.")
            head = commit(repo, {"a": "4\n"}, "caf\u00e9\n\nCo-authored-by: Ren\u00e9 <Octo@company.example>\nCo-Authored-By: Hub <hub@company.example>")
            self.assertEqual(notify.co_authors(svc.commit_co_authors(repo, base, head)), ("octo@company.example", "hub@company.example"))
            self.assertEqual(svc.commit_co_authors(repo, head, head).strip(), "")
            self.assertEqual(svc.commit_co_authors(repo / "nowhere", base, head), "")

    def test_a_failure_is_told_once_nothing_is_tried_again(self) -> None:
        self.lead = [[("diff", {})]]
        self.assertFalse(self.review())
        self.assertEqual([event for event, _, _ in self.told()], ["started"], "it is tried again by itself")
        self.assertFalse(self.review(auto_retry_attempts=1))
        event, _, text = self.told()[-1]
        self.assertEqual(event, "failed")
        self.assertIn("The orchestrator handed in no report. Retry it", text)
        self.assertNotIn("llm_runner", text)

    def test_a_review_nobody_knows_about_is_told_as_that(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        lost = svc.ServiceError("GitHub API POST failed: 502")
        lost.status_code = 502
        with mock.patch("tests.test_orchestrated_review._Client.create_review", side_effect=lost), self.assertRaises(svc.ServiceError):
            self.review()
        self.assertEqual([event for event, _, _ in self.told()], ["started", "failed"])
        self.assertIn("It is not known whether GitHub took the review.", self.told()[-1][2])

    def test_a_store_that_fails_never_costs_the_review(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        with mock.patch.object(self.outbox, "add_notice", side_effect=RuntimeError("down")):
            self.assertTrue(self.review())


class RaisedTest(Stored):
    """An attempt that raised, through the poll and through a request (service.attempt_raised)."""

    PR = {**PERSON_PR, "number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main"}}

    def setUp(self) -> None:
        super().setUp()
        self.config["notifications"]["people"] = [{"github": "octo", "id": OCTO, "channels": ["github"]}]
        self.config["mentions"] = {"default_reply_language": "en"}
        self.state: dict = {"repositories": {}}
        self.client = mock.Mock(repo="acme-corp/app")

    def told(self) -> list:
        with self.store._connect() as conn:
            return [(row["event"], row["text"].split("  \n")[1]) for row in conn.execute("SELECT * FROM notices ORDER BY id")]

    def attempt(self, error: Exception, before=lambda recorder: None) -> None:
        def raising(client, config, path, pr, state, recorder=None, **kwargs):
            recorder.begin("acme-corp/app", 7, "a" * 40)
            recorder.stage("cloning")
            before(recorder)
            raise error

        with mock.patch.object(svc, "review_pr", raising), mock.patch.object(svc, "log"):
            self.assertFalse(svc.run_poll_review(
                self.client, self.config, self.folder / "reviewer.json", self.PR, "acme-corp/app", svc.repo_state(self.state, "acme-corp/app"),
                self.state, self.folder / "state.json", self.store))

    def test_only_the_last_automatic_attempt_is_told(self) -> None:
        secret = svc.ServiceError("failed to clone: could not read /Users/me/keys/private")
        for _ in range(2):
            self.attempt(secret)
        self.assertEqual(self.told(), [])
        self.attempt(secret)
        self.assertEqual(self.told(), [("failed", "The change could not be fetched from GitHub. Retry it on the dashboard, or push a commit: that is reviewed as usual.")])

    def test_what_breaks_after_the_review_is_posted_is_no_failure(self) -> None:
        def posted(recorder) -> None:
            svc.repo_state(self.state, "acme-corp/app")["reviewed"]["7"] = {"head_sha": "a" * 40}
            recorder.end_told = True

        self.attempt(RuntimeError("boom"), posted)
        self.assertEqual(self.told(), [])

    def test_a_requested_review_of_a_reviewed_commit_is_told_too(self) -> None:
        """The poll loop never comes back to such a commit, however many attempts are left."""
        bucket = svc.repo_state(self.state, "acme-corp/app")
        bucket["reviewed"]["7"] = {"head_sha": "a" * 40}
        recorder = dx.DashboardRecorder(self.store, logger=lambda message: None)
        recorder.begin("acme-corp/app", 7, "a" * 40)
        with mock.patch.object(svc, "review_pr", side_effect=svc.ServiceError("down")), self.assertRaises(svc.ServiceError):
            svc.review_requested(self.client, self.config, self.folder / "reviewer.json", self.PR, bucket, recorder=recorder)
        self.assertEqual([event for event, _ in self.told()], ["failed"])

    def test_a_requested_review_whose_commit_the_poll_takes_next_is_no_failure_yet(self) -> None:
        for pr, told in ((self.PR, []), ({**self.PR, "draft": True}, ["failed"])):
            recorder = dx.DashboardRecorder(self.store, logger=lambda message: None)
            recorder.begin("acme-corp/app", 7, "a" * 40)
            recorder.open_comment = "en"
            with self.subTest(told=told), mock.patch.object(svc, "review_pr", side_effect=svc.ServiceError("down")), self.assertRaises(svc.ServiceError):
                svc.review_requested(self.client, self.config, self.folder / "reviewer.json", pr, svc.repo_state(self.state, "acme-corp/app"), recorder=recorder)
            self.assertEqual([event for event, _ in self.told()], told)
            said = self.client.upsert_issue_comment.call_args.args[2]
            self.assertIn("not tried again" if told else "tried again automatically", said)

    def test_once_sends_everything_it_has(self) -> None:
        rounds = iter([20, 20, 3, 0])
        with mock.patch.object(notify.Notifier, "drain", lambda self: next(rounds)), mock.patch.object(dx, "open_store"):
            svc.send_notices(self.config, self.folder / "reviewer.json", self.folder / "state.json")
        self.assertEqual(list(rounds), [])


class TokenOutOfReachTest(unittest.TestCase):
    def test_code_of_a_pull_request_cannot_read_the_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(os.path.realpath(tmp))
            (folder / "secrets").mkdir()
            (folder / "link").symlink_to(folder / "secrets")
            paths = ui_diff._secret_paths({"notifications": {"slack": {"token_file": str(folder / "link" / "slack.token")}}}, folder / "config", {})
        self.assertIn(folder / "link" / "slack.token", paths)
        self.assertIn(folder / "secrets" / "slack.token", paths)


if __name__ == "__main__":
    unittest.main()
