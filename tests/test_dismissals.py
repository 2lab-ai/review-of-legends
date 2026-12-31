"""Findings people dismiss with a checkbox (code_review_service/dismissals.py).

Who ticked what is read from the comment's edit history, so the fake GitHub
here keeps one as GitHub does: the first edit adds the text as posted and the
edit, each later one adds itself, and every version has its editor.
``DismissalLoopTest`` drives the whole way with the real review: a P1 is
posted, somebody ticks it, the pull request is approved without a new commit,
and the next review raises the same issue in other words on another line.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import approver, dismissals
from code_review_service import orchestrator as orc
from code_review_service import scheduler as sched_mod
from code_review_service import service as svc
from code_review_service.dashboard_store import DashboardStore
from tests.test_approver import FINE, FakeGh
from tests.fake_model import say
from tests.test_finding_lifecycle import _thread as thread_node
from tests.test_mention_poller import LATER, comment
from tests.test_orchestrated_review import AFTER, BEFORE, DROP, KEEP, LOST, Review, _Client, call, report
from tests.test_scheduler import REPO, SchedulerTestCase, pr, wait_for

BOT = "review-of-legends[bot]"
NOW = "2026-12-31T10:00:00+00:00"


class GitHubComments:
    """The comment calls of GitHubClient over one pull request's timeline, and people who tick boxes in it."""

    def bot_login(self) -> str:
        return BOT

    def comments_begin(self) -> None:
        self.timeline: List[Dict[str, Any]] = []
        self.versions: Dict[str, List[Dict[str, Any]]] = {}
        self.permissions: Dict[str, Optional[str]] = {}
        self.asked: List[str] = []
        self.line_comments: List[Dict[str, Any]] = []
        self.before_update: Any = None

    # ------------------------------------------------ what the service calls
    def list_issue_comments(self, number: int) -> List[Dict[str, Any]]:
        return [dict(item) for item in self.timeline]

    def create_issue_comment(self, number: int, body: str) -> Dict[str, Any]:
        item = {"id": 900 + len(self.timeline), "node_id": "IC_%d" % len(self.timeline), "body": body, "user": {"login": BOT, "type": "Bot"},
                "html_url": "https://github.invalid/pr/3#issuecomment-%d" % (900 + len(self.timeline))}
        self.timeline.append(item)
        return dict(item)

    def update_issue_comment(self, comment_id: int, body: str) -> Dict[str, Any]:
        if self.before_update:
            act, self.before_update = self.before_update, None
            act()
        return self.edit(comment_id, body, BOT, True)

    def comment_history(self, node_id: str, after: str = "") -> Optional[Dict[str, Any]]:
        item = next((item for item in self.timeline if item["node_id"] == node_id), None)
        if item is None:
            return None
        versions = self.versions.get(node_id, [])
        at = next((index for index, version in enumerate(versions) if version["id"] == after), None)
        return {"body": item["body"], "before": None if at is None else versions[at]["body"],
                "edits": [dict(version) for version in versions[0 if at is None else at + 1:]]}

    def list_comments_of_review(self, number: int, review_id: int) -> List[Dict[str, Any]]:
        return self.line_comments

    def collaborator_permission(self, login: str) -> Optional[str]:
        self.asked.append(login)
        return self.permissions.get(login, "write")

    # -------------------------------------------------------- what people do
    def edit(self, comment_id: int, body: str, login: str, bot: bool = False) -> Dict[str, Any]:
        item = next(item for item in self.timeline if item["id"] == comment_id)
        versions = self.versions.setdefault(item["node_id"], [])
        if not versions:
            versions.append({"id": "E0", "at": NOW, "login": BOT.replace("[bot]", ""), "bot": True, "body": item["body"]})
        versions.append({"id": "E%d" % len(versions), "at": NOW, "login": login.replace("[bot]", ""), "bot": bot, "body": body})
        item["body"] = body
        return dict(item)

    @property
    def checklist(self) -> Dict[str, Any]:
        return next(item for item in self.timeline if item["body"].startswith(dismissals.MARKER))

    def tick(self, number: int, login: str, on: bool = True, bot: bool = False) -> None:
        """What a click on a checkbox does: the whole text again, with one mark changed."""
        item, old, new = self.checklist, "- [%s] <!-- rol:%d -->", "- [%s] <!-- rol:%d -->"
        assert old % (" " if on else "x", number) in item["body"], item["body"]
        self.edit(item["id"], item["body"].replace(old % (" " if on else "x", number), new % ("x" if on else " ", number)), login, bot)


def item(number: int = 0, path: str = "src/a.py", title: str = "Rules are lost on save", code: str = "payload = country(rules)",
         lowered: bool = False, **more: Any) -> Dict[str, Any]:
    made = dismissals.make_item(path=path, line=3, title=title, body="Other rules get dropped.", priority=1,
                                code=dismissals.code_lines(code), lowered=lowered)
    return {**made, "id": number, **more}


def seen(items: List[Dict[str, Any]]) -> dismissals.Dismissed:
    return dismissals.Dismissed(lambda: items, svc.titles_match)


def raw(**more: Any) -> Dict[str, Any]:
    return {"path": "src/a.py", "line": 40, "existing_code": "    payload = country(rules)", "priority": 1,
            "title": "[P1] Rules are lost on save", "body": "b", "failure_scenario": "s", **more}


class SameIssueTest(unittest.TestCase):
    """Which later finding is a dismissed one."""

    def test_another_line_is_the_same_issue_and_nobody_has_to_say_so(self) -> None:
        self.assertEqual(seen([item(3)]).unnamed(raw(line=412)), "D3")

    def test_in_other_words_it_takes_the_orchestrators_word_and_two_of_three(self) -> None:
        dismissed = seen([item(3)])
        reworded = raw(title="[P1] 주소 규칙이 사라집니다")
        self.assertEqual(dismissed.unnamed(reworded), "")
        self.assertEqual(dismissed.why_not(reworded, "d3 "), "")
        # The code was edited since, or it moved to another file: two still agree.
        self.assertEqual(dismissed.why_not(raw(existing_code="payload = by_country(rules, now)"), "D3"), "")
        self.assertEqual(dismissed.why_not(raw(path="src/b.py"), "D3"), "")

    def test_another_problem_in_the_same_place_is_not_dismissed_with_it(self) -> None:
        dismissed = seen([item(3)])
        other = raw(title="[P1] The token is written to the log", existing_code="log.info(token)")
        self.assertIn("only the file agrees", dismissed.why_not(other, "D3"))
        self.assertIn("none agrees", dismissed.why_not({**other, "path": "src/z.py"}, "D3"))
        # On the very same line the title still tells them apart, unless the orchestrator says they are one.
        self.assertEqual(dismissed.unnamed(raw(title="[P1] The token is written to the log")), "")
        self.assertIn("D3", dismissed.why_not(raw(), "D9"))

    def test_a_line_that_is_in_every_file_shows_nothing(self) -> None:
        self.assertEqual(dismissals.code_lines("}\n", "return x", "+    value  =  compute(1)\n"), ["value = compute(1)"])

    def test_the_prompt_names_them_as_data_and_the_orchestrator_hears_of_new_ones_once(self) -> None:
        items = [item(1)]
        dismissed = seen(items)
        self.assertIn("- D1 [P1] src/a.py:3: Rules are lost on save | Other rules get dropped.", dismissed.block())
        self.assertNotIn("not_posted", dismissed.block(), "a reviewer has no such list")
        self.assertIn('why "dismissed"', dismissed.block(lead=True))
        self.assertEqual(dismissed.news(), "")
        items.append(item(2, title="A lock is never released"))
        dismissed.refresh()
        news = dismissed.news()
        self.assertIn("D2", news)
        self.assertNotIn("D1", news)
        self.assertEqual(dismissed.news(), "")
        self.assertEqual(seen([]).block(lead=True), "")


class ReportTest(unittest.TestCase):
    """What the orchestrator's report does with a finding somebody dismissed (orchestrator.read_report)."""

    def read(self, findings=(), not_posted=(), raised=None, items=None):
        raised = {"correctness#1": orc.Raised("correctness#1", "correctness", raised or raw(), 1, True)}
        answer = {"summary": "s", "reviewer_choice": "c", "findings": list(findings), "not_posted": list(not_posted)}
        return orc.read_report(answer, raised, lambda path, side, quote: 1, seen([item(3)] if items is None else items))

    def test_the_same_finding_is_dropped_without_a_word_even_when_the_report_keeps_it(self) -> None:
        found, _ = self.read()
        self.assertEqual(([one.id for one in found.dismissed], found.findings, found.left), (["correctness#1"], [], []))
        self.assertFalse(found.softened(), "a person closed it: it does not keep the head from approval")
        kept = {**KEEP, "path": "src/a.py", "title": "Rules are lost on save"}
        found, problems = self.read([kept])
        self.assertEqual((found.findings, len(found.dismissed)), ([], 1))
        self.assertTrue(problems)

    def test_one_the_orchestrator_raises_itself_is_dropped_too(self) -> None:
        own = {**KEEP, "path": "src/a.py", "title": "Rules are lost on save", "sources": []}
        found, problems = self.read([own], raised=raw(title="[P1] Something else entirely", existing_code="other_code(1, 2)"),
                                    not_posted=[{**DROP}])
        self.assertEqual(found.findings, [])
        self.assertIn("findings[1] is D3, which a person dismissed: leave it out", problems)

    def test_a_reworded_one_is_left_out_on_a_word_that_is_checked(self) -> None:
        reworded = raw(title="[P1] 주소 규칙이 사라집니다", line=77)
        found, problems = self.read(not_posted=[{"id": "correctness#1", "why": "dismissed", "dismissed": "D3", "reason": ""}], raised=reworded)
        self.assertEqual((problems, found.findings, found.left, len(found.dismissed)), ([], [], [], 1))
        # Another problem called the same: it is posted as raised, whatever the model says.
        other = raw(title="[P1] The token is written to the log", existing_code="log.info(token)")
        found, problems = self.read(not_posted=[{"id": "correctness#1", "why": "dismissed", "dismissed": "D3", "reason": ""}], raised=other)
        self.assertEqual([finding["title"] for finding in found.findings], ["[P1] The token is written to the log"])
        self.assertIn("only the file agrees", problems[0])

    def test_nothing_can_be_called_dismissed_when_nothing_is(self) -> None:
        found, problems = self.read(not_posted=[{"id": "correctness#1", "why": "dismissed", "dismissed": "D3", "reason": "x"}], items=[])
        self.assertEqual(len(found.findings), 1)
        self.assertIn("nobody dismissed anything", problems[0])

    def test_the_tool_offers_the_reason_only_where_people_can_dismiss(self) -> None:
        def reasons(**more):
            tool = next(tool for tool in orc.tool_definitions(["a"], **more) if tool["name"] == orc.SUBMIT_REPORT)
            return tool["inputSchema"]["properties"]["not_posted"]["items"]["properties"]["why"]["enum"]
        self.assertNotIn("dismissed", reasons())
        self.assertIn("dismissed", reasons(dismissible=True))


class TickTest(unittest.TestCase):
    """Who did what to which box."""

    @staticmethod
    def version(ident: str, login: str, *ticked: int, bot: bool = False, of: int = 3) -> Dict[str, Any]:
        return {"id": ident, "at": NOW, "login": login, "bot": bot,
                "body": "\n".join("- [%s] <!-- rol:%d --> x" % ("x" if n in ticked else " ", n) for n in range(1, of + 1))}

    def test_each_box_goes_to_the_one_who_ticked_it(self) -> None:
        edits = [self.version("1", "review-of-legends", bot=True), self.version("2", "kim", 1), self.version("3", "lee", 1, 3),
                 self.version("4", "kim", 3)]
        ticks = dismissals.read_ticks(edits, {}, BOT)
        self.assertEqual([(tick.id, tick.ticked, tick.login) for tick in ticks], [(1, True, "kim"), (3, True, "lee"), (1, False, "kim")])

    def test_a_tick_the_service_wrote_over_is_still_found(self) -> None:
        # kim ticked in the second between the service's reading and its writing.
        edits = [self.version("2", "kim", 2), self.version("3", "review-of-legends", bot=True)]
        self.assertEqual([(tick.id, tick.login) for tick in dismissals.read_ticks(edits, {1: False, 2: False}, BOT)], [(2, "kim")])

    def test_another_bot_of_that_name_and_a_removed_version(self) -> None:
        edits = [self.version("1", "zhuge-bot", 1, bot=True), {**self.version("2", "kim", 1, 2), "body": None}]
        self.assertEqual([(tick.id, tick.bot) for tick in dismissals.read_ticks(edits, {}, BOT)], [(1, True)])

    def test_who_may(self) -> None:
        def why(login="kim", bot=False, access="write", author_may=True):
            return dismissals.why_refused(dismissals.Tick(1, True, login, bot, NOW), lambda _: access, "Dev", author_may)
        self.assertEqual([why(), why(access="admin"), why("dev")], ["", "", ""])
        # Whoever lost the write access since, or an account GitHub does not know.
        self.assertEqual([why(access="read"), why(access=None)], [dismissals.NO_ACCESS] * 2)
        self.assertEqual(why("dev", author_may=False), dismissals.AUTHOR)
        self.assertEqual([why(bot=True), why("")], [dismissals.BOT] * 2)

    def test_settings(self) -> None:
        self.assertEqual(dismissals.settings({}), {"enabled": True, "pr_author": True})
        self.assertFalse(dismissals.settings({"dismissals": {"_comment": "x", "pr_author": False}})["pr_author"])
        for bad in ([], {"enabled": "yes"}, {"pr_author": 1}):
            with self.assertRaises(ValueError):
                dismissals.settings({"dismissals": bad})


class LedgerTest(unittest.TestCase):
    """What a posted review does to the list (dismissals.record_review)."""

    def setUp(self) -> None:
        self.bucket: Dict[str, Any] = {}

    def review(self, *items: Dict[str, Any], known=()) -> Optional[Dict[str, Any]]:
        return dismissals.record_review(
            self.bucket, 3, head="a" * 40, items=items, approval={"reasons": []}, review_id=5, known=frozenset(known), language="en",
            now=NOW, titles_match=svc.titles_match)

    def test_a_clean_pull_request_gets_no_entry(self) -> None:
        self.assertIsNone(self.review())
        self.assertEqual(self.bucket, {})

    def test_the_same_issue_keeps_its_number_and_a_new_one_never_takes_a_used_one(self) -> None:
        self.review(item(), item(title="A lock is never released", code="lock.acquire()"))
        entry = self.review(item(title="A lock is never released", code="lock.acquire()"),
                            item(title="The token is written to the log", code="log.info(token)"))
        self.assertEqual({one["title"]: one["id"] for one in entry["open"]}, {"A lock is never released": 2, "The token is written to the log": 3})

    def test_a_tick_after_the_report_was_checked_still_counts(self) -> None:
        entry = self.review(item())
        dismissals.apply_ticks(entry, [(dismissals.Tick(1, True, "kim", False, NOW), "")], NOW)
        entry = self.review(item(title="Rules get lost"), known=())
        self.assertEqual((entry["open"], entry["unsettled"]), ([], True))

    def test_a_late_tick_never_closes_another_problem_on_the_same_line(self) -> None:
        entry = self.review(item())
        dismissals.apply_ticks(entry, [(dismissals.Tick(1, True, "kim", False, NOW), "")], NOW)
        entry = self.review(item(title="The token is written to the log"), known=())
        self.assertEqual([(one["id"], one["title"]) for one in entry["open"]], [(2, "The token is written to the log")])

    def test_a_tick_taken_back_after_the_report_was_checked_opens_it_again(self) -> None:
        entry = self.review(item())
        dismissals.apply_ticks(entry, [(dismissals.Tick(1, True, "kim", False, NOW), "")], NOW)
        dismissals.apply_ticks(entry, [(dismissals.Tick(1, False, "lee", False, NOW), "")], NOW)
        entry = self.review(known=[1])
        self.assertEqual(([one["id"] for one in entry["open"]], entry["reopened"]), ([1], True))

    def test_closed_pull_requests_are_forgotten_late(self) -> None:
        self.review(item())
        soon, late = (dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc) + dt.timedelta(days=days) for days in (80, 100))
        self.assertEqual(dismissals.forget_closed(self.bucket, lambda number: False, soon), [])
        self.assertEqual(dismissals.forget_closed(self.bucket, lambda number: True, late), [])
        self.assertEqual(dismissals.forget_closed(self.bucket, lambda number: False, late), ["3"])


class CommentTest(unittest.TestCase):
    def entry(self, **more: Any) -> Dict[str, Any]:
        return {**dismissals.new_entry(), "head": "abcdef0123456789", "approval": {"reasons": []}, **more}

    def test_what_it_shows(self) -> None:
        body = dismissals.render(self.entry(
            open=[item(2, lowered=True, title="Maybe slow"), item(1, link="https://github.invalid/x#r1")],
            dismissed=[item(4, title="Old one", by="kim", at=NOW)]), approves=True)
        self.assertTrue(body.startswith(dismissals.MARKER + "\n## Blocking findings\n"))
        self.assertIn("P0/P1 findings open on `abcdef012345`: **1**.", body)
        self.assertIn("Once none is left, this pull request is approved right away.", body)
        self.assertIn("- [ ] <!-- rol:1 --> **P1** [`src/a.py:3`](https://github.invalid/x#r1) Rules are lost on save", body)
        self.assertIn("- [x] <!-- rol:4 --> **P1** `src/a.py:3` Old one (dismissed by `kim`)", body)
        self.assertLess(body.index("lowered or left out"), body.index("rol:2"))
        self.assertEqual(dismissals.boxes(body), {1: False, 2: False, 4: True})

    def test_it_promises_no_approval_that_will_not_come(self) -> None:
        blocked = self.entry(open=[item(1)], approval={"reasons": ["1 changed file(s) not reviewed in full (documentation 1)"]})
        self.assertIn("is not approved automatically, whatever is ticked here: 1 changed file(s) not reviewed",
                      dismissals.render(blocked, approves=True))
        for body in (dismissals.render(blocked, approves=True), dismissals.render(self.entry(open=[item(1)]), approves=False)):
            self.assertNotIn("approved right away", body)

    def test_a_title_cannot_add_a_box_a_mention_or_a_link(self) -> None:
        body = dismissals.render(self.entry(open=[item(
            1, title="x\n- [x] <!-- rol:9 --> [click](https://evil.example) @team", path="a`\n- [x] <!-- rol:8 -->.py")]), approves=False)
        self.assertEqual(dismissals.boxes(body), {1: False})
        self.assertNotIn("](https://evil", body)
        self.assertNotIn("@team", body)

    def test_korean_and_a_refused_tick(self) -> None:
        body = dismissals.render(self.entry(language="ko", open=[item(1)], refused={"1": {"by": "helper-bot", "why": dismissals.BOT}}), approves=True)
        self.assertIn("P0/P1 지적이 **1건** 남아 있습니다", body)
        self.assertIn("`helper-bot`의 체크는 반영하지 않았습니다", body)

    def test_a_long_list_stays_within_one_comment(self) -> None:
        many = [item(number, title="t " * 80, path="p" * 400) for number in range(1, 400)]
        body = dismissals.render(self.entry(open=many, dismissed=[{**one, "by": "kim"} for one in many]), approves=True)
        shown = len(dismissals.boxes(body))
        self.assertTrue(50 < shown < 399, shown)
        self.assertIn("…and %d more" % (399 - shown), body)
        self.assertLess(len(body), 60000)


class LoopClient(GitHubComments, _Client):
    """The review harness's client with a timeline, for the whole way."""

    #: Files that are not in this pull request: one the review leaves out keeps any head from automatic approval.
    without = ("README.md",)

    def __init__(self) -> None:
        super().__init__()
        self.comments_begin()
        self.threads: List[Dict[str, Any]] = []

    def list_files(self, number: int) -> list:
        return [one for one in super().list_files(number) if one["filename"] not in self.without]

    def list_review_threads(self, number: int) -> list:
        return self.threads

    def upsert_issue_comment(self, number: int, marker: str, body: str, unless: Any = None) -> Any:
        return _Client.upsert_issue_comment(self, number, marker, body, unless)


class Approver(FakeGh):
    """FakeGh whose approvals are listed afterwards, as GitHub does."""

    def __call__(self, argv, input=None, env=None, **kwargs):  # noqa: A002
        done = super().__call__(argv, input=input, env=env, **kwargs)
        if "POST" in argv and not done.returncode:
            self.reviews.append({"id": 99, "state": "APPROVED", "commit_id": json.loads(input)["commit_id"], "login": self.login})
        return done

    @property
    def standing(self) -> List[str]:
        return [review["commit_id"] for review in self.reviews if review["state"] == "APPROVED"]


REWORDED = {**LOST, "line": 4, "title": "[P1] 주소 규칙이 저장에서 빠집니다", "body": "다른 규칙이 사라진다."}


class DismissalLoopTest(Review):
    """Review, tick, approval, next review: the real pieces, a scripted model and a fake GitHub."""

    new_client = LoopClient
    before = {path: text for path, text in BEFORE.items() if path != "README.md"}
    after = {path: text for path, text in AFTER.items() if path != "README.md"}

    def setUp(self) -> None:
        super().setUp()
        self.bucket: Dict[str, Any] = {"reviewed": {}}
        self.approver = Approver()
        keys = tempfile.TemporaryDirectory()
        self.addCleanup(keys.cleanup)
        self.key = Path(keys.name) / "approver.token"
        approver.write_token(self.key, FINE)
        real = approver.gh
        for patch in (
            mock.patch.object(approver, "gh", lambda *args, **kwargs: real(*args, **{**kwargs, "runner": self.approver})),
            mock.patch.object(svc, "approval_gate_problem", lambda client: None),
            mock.patch.object(svc, "read_repository_config", lambda client, base: (None, "")),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_review(self, *steps, **more) -> None:
        """A review, then ``steps`` with the checklist worked on after each."""
        def then(config, config_path):
            state = {"repositories": {"owner/repo": self.bucket}}
            for step in (lambda: None, *steps):
                step()
                svc.work_on_checklist(self.client, config, config_path, 3, state, config_path.parent / "state.json", self.store)
        self.assertTrue(self.review(
            bucket=self.bucket, then=then, auto_approve={"enabled": True, "token_path": str(self.key)},
            mentions={"default_reply_language": "en"}, **more))

    def verdict(self) -> str:
        """What the ledger has the watcher send for the required check."""
        return self.bucket["reviewed"]["3"][svc.VERDICT]["state"]

    def post_p1(self, *steps) -> None:
        self.lead = [[call("correctness")], [report([KEEP])]]
        self.run_review(*steps)

    def test_a_tick_approves_the_reviewed_head_without_a_new_commit(self) -> None:
        def nothing_yet():
            self.assertIn("rol:1", self.client.checklist["body"])
            self.assertIn("Address rules are lost on save", self.client.checklist["body"])
            self.assertEqual((self.approver.standing, self.status()), ([], "failure"))
        self.post_p1(nothing_yet, lambda: self.client.tick(1, "kim"))
        head = self.bucket["reviewed"]["3"]["head_sha"]
        self.assertEqual(self.approver.standing, [head])
        self.assertEqual(self.verdict(), "success")
        self.assertIn("dismissed on this pull request by `kim`", self.approver.posts()[0]["body"])
        body = self.client.checklist["body"]
        self.assertIn("- [x] <!-- rol:1 -->", body)
        self.assertIn("> Approved by approver-bot at %s." % head[:12], body)
        self.assertEqual(self.client.asked, ["kim"])
        self.assertIn(svc.DISMISS_HINT, self.comments[0]["body"])

    def test_the_next_review_says_nothing_of_it_in_other_words_and_approves(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "kim"))
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40  # the author pushed
        # The reviewer talks of it in every field it has.
        self.reviewers["correctness"] = (200, say(json.dumps({
            "summary": "주소 규칙이 빠집니다", "overall_correctness": "patch is incorrect", "overall_explanation": "주소 규칙 때문", "findings": [REWORDED]})))
        named = {"id": "correctness#1", "why": "dismissed", "dismissed": "D1", "reason": ""}
        self.lead = [[call("correctness")], [report([], [named])]]
        self.approver.reviews.clear()
        self.run_review()
        prompts = [request["messages"][0]["content"] for request in self.model.requests[-4:]]
        self.assertTrue(all("- D1 [P1] src/rules.py:3: Address rules are lost on save" in prompt for prompt in prompts), prompts)
        self.assertEqual((self.comments, self.status()), ([], "success"))
        for word in ("주소 규칙", "Address rules", "dismissed", "not posted", "patch is incorrect"):
            self.assertNotIn(word, self.body)
        self.assertNotIn("P1 x 1", self.client.progress_bodies[-1])
        self.assertEqual(self.approver.standing, [self.bucket["reviewed"]["3"]["head_sha"]])
        self.assertIn("dismissed on this pull request by `kim`", self.approver.posts()[-1]["body"])

    def test_its_old_thread_is_not_called_fixed_and_not_shown_to_the_models_as_open(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "kim"))
        first = self.comments[0]["body"]
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report()]]

        def outdated(client, number):
            pull = {"headRefOid": client.pr["head"]["sha"], "baseRefOid": client.pr["base"]["sha"]}
            return [{**thread_node("T1", "src/rules.py", outdated=True, body=first), "pullRequest": pull}]
        entry = self.bucket[dismissals.KEY]["3"]
        with mock.patch.object(LoopClient, "list_review_threads", outdated):
            self.run_review()
            self.assertNotIn("Address rules are lost on save", self.body)
            # Without the dismissal the same thread is named: the test looks at the right place.
            entry["dismissed"].clear()
            self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
            self.run_review()
            self.assertIn("Address rules are lost on save", self.body)

    def test_a_new_problem_on_the_same_line_is_posted_and_blocks(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "kim"))
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = [{**LOST, "title": "[P1] The country lookup can hang", "existing_code": "    send(mode, payload)"}]
        named = {"id": "correctness#1", "why": "dismissed", "dismissed": "D1", "reason": ""}
        self.lead = [[call("correctness")]] + [[report([], [named])]] * (orc.MAX_REPAIRS + 1)
        self.approver.reviews.clear()
        self.run_review()
        self.assertIn("The country lookup can hang", self.comments[0]["body"])
        self.assertEqual((self.approver.standing, self.status()), ([], "failure"))
        self.assertEqual([one["id"] for one in self.bucket[dismissals.KEY]["3"]["open"]], [2])

    def test_taking_the_tick_back_takes_the_approval_back(self) -> None:
        def standing():
            self.assertEqual(len(self.approver.standing), 1)
            self.client.tick(1, "lee", on=False)
        self.post_p1(lambda: self.client.tick(1, "kim"), standing)
        self.assertEqual((self.approver.standing, self.verdict()), ([], "failure"))
        self.assertIn("- [ ] <!-- rol:1 -->", self.client.checklist["body"])

    def test_ticks_that_do_not_count_are_undone_and_said(self) -> None:
        def lost_access():
            self.assertIn("a bot cannot dismiss a finding", self.client.checklist["body"])
            self.client.permissions["park"] = "read"
            self.client.tick(1, "park")
        self.post_p1(lambda: self.client.tick(1, "zhuge-liang-bot", bot=True), lost_access)
        body = self.client.checklist["body"]
        self.assertIn("- [ ] <!-- rol:1 -->", body)
        self.assertIn("The tick by `park` does not count: no write access to the repository.", body)
        self.assertEqual((self.approver.standing, self.bucket[dismissals.KEY]["3"]["dismissed"]), ([], []))
        self.assertEqual(self.client.asked, ["park"], "a bot is not even asked for")

    def test_the_author_may_unless_the_config_says_no(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "x"))  # "x" opened the pull request of this harness
        self.assertEqual(len(self.approver.standing), 1)
        self.setUp()
        self.lead = [[call("correctness")], [report([KEEP])]]
        self.run_review(lambda: self.client.tick(1, "x"), dismissals={"pr_author": False})
        self.assertEqual(self.approver.standing, [])
        self.assertIn("somebody else than the author has to dismiss", self.client.checklist["body"])

    def test_a_tick_while_the_service_writes_the_comment_is_not_lost(self) -> None:
        def race():
            # A refused tick makes the service write; kim ticks in the moment between its reading and its writing.
            self.client.before_update = lambda: self.client.tick(1, "kim")
            self.client.edit(self.client.checklist["id"], self.client.checklist["body"] + "\nedited", "lee")
        self.post_p1(race, lambda: None)
        self.assertEqual([one["by"] for one in self.bucket[dismissals.KEY]["3"]["dismissed"]], ["kim"])
        self.assertIn("- [x] <!-- rol:1 -->", self.client.checklist["body"])
        self.assertEqual(len(self.approver.standing), 1)

    def test_a_lowered_p1_is_on_the_list_and_its_tick_approves(self) -> None:
        lowered = {**KEEP, "priority": 2, "lowered_because": "A retry sends them again.", "evidence": DROP["evidence"]}
        self.lead = [[call("correctness")], [report([lowered])]]

        def listed():
            self.assertIn("Raised as P0/P1, then lowered or left out by the orchestrator.", self.client.checklist["body"])
            self.assertEqual((self.approver.standing, self.status()), ([], "success"))
            self.client.tick(1, "kim")
        self.run_review(listed)
        self.assertEqual(len(self.approver.standing), 1)

    def test_a_file_nobody_reviewed_still_keeps_the_head_from_approval(self) -> None:
        with mock.patch.object(type(self), "before", BEFORE), mock.patch.object(type(self), "after", AFTER), \
             mock.patch.object(LoopClient, "without", ()):
            self.post_p1(lambda: self.client.tick(1, "kim"))
        self.assertEqual((self.approver.standing, self.verdict()), ([], "success"))
        self.assertIn("not approved automatically, whatever is ticked here: 1 changed file(s) not reviewed in full (documentation 1)",
                      self.client.checklist["body"])

    def test_a_repository_that_allows_no_approval_is_named_before_anybody_ticks(self) -> None:
        def before():
            body = self.client.checklist["body"]
            self.assertIn("not approved automatically, whatever is ticked here: main has classic branch protection.", body)
            self.assertNotIn("approved right away", body)
            self.client.tick(1, "kim")
        with mock.patch.object(svc, "approval_gate_problem", lambda client: "main has classic branch protection"):
            self.post_p1(before)
        self.assertEqual((self.approver.standing, self.verdict()), ([], "success"))
        self.assertIn("> Not approved: main has classic branch protection.", self.client.checklist["body"])
        self.assertEqual(self.bucket[dismissals.KEY]["3"]["open"], [], "the finding is closed all the same")

    def test_no_approval_is_promised_when_nobody_knows(self) -> None:
        with mock.patch.object(svc, "approval_gate_problem", side_effect=svc.ServiceError("502")):
            self.post_p1()
        self.assertNotIn("approved", self.client.checklist["body"])
        self.assertIn("- [ ] <!-- rol:1 -->", self.client.checklist["body"])

    def test_a_tick_during_a_review_waits_for_its_end_and_reaches_its_report(self) -> None:
        self.post_p1()
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = [REWORDED]
        ticked = []

        def tick_then_report(request):
            if not ticked:
                ticked.append(True)
                entry = dismissals.entry_of(self.bucket, 3)
                dismissals.apply_ticks(entry, [(dismissals.Tick(1, True, "kim", False, NOW), "")], NOW)
            return [report([{**KEEP, "title": "주소 규칙이 저장에서 빠집니다"}])]
        named = {"id": "correctness#1", "why": "dismissed", "dismissed": "D1", "reason": ""}
        self.lead = [[call("correctness")], tick_then_report, [report([], [named])]]
        self.run_review()
        self.assertEqual((self.comments, len(self.approver.standing)), ([], 1))

    def test_a_text_edit_is_undone_even_when_github_fails_the_first_time(self) -> None:
        def scribble():
            def fail():
                raise svc.ServiceError("502")
            self.client.before_update = fail
            self.client.edit(self.client.checklist["id"], self.client.checklist["body"] + "\nscribble", "lee")
        with self.assertRaises(svc.ServiceError):
            self.post_p1(scribble)
        self.assertTrue(dismissals.due(self.bucket[dismissals.KEY]["3"], reviewing=False))

    def test_a_deleted_comment_comes_back_with_what_was_dismissed(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "kim"), lambda: self.client.timeline.clear())
        self.assertIn("- [x] <!-- rol:1 -->", self.client.checklist["body"])

    def test_a_github_that_does_not_answer_is_asked_again(self) -> None:
        self.approver.fail["api user"] = "Bad gateway (HTTP 502)"

        def answered():
            self.assertTrue(self.bucket[dismissals.KEY]["3"]["unsettled"])
            self.approver.fail.clear()
        self.post_p1(lambda: self.client.tick(1, "kim"), answered)
        self.assertEqual(len(self.approver.standing), 1)
        self.assertFalse(self.bucket[dismissals.KEY]["3"]["unsettled"])

    def test_a_clean_pull_request_gets_no_checklist(self) -> None:
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report()]]
        self.run_review()
        self.assertEqual((self.client.timeline, len(self.approver.standing)), ([], 1))
        self.assertNotIn(dismissals.KEY, self.bucket)

    def test_switched_off_nothing_of_it_shows(self) -> None:
        self.lead = [[call("correctness")], [report([KEEP])]]
        self.run_review(dismissals={"enabled": False})
        self.assertNotIn(dismissals.KEY, self.bucket)
        self.assertNotIn(svc.DISMISS_HINT, self.comments[0]["body"])


class WatcherTest(SchedulerTestCase):
    """The scheduler notices an edited checklist and hands it to its own thread."""

    def ledger(self, **more: Any) -> Dict[str, Any]:
        entry = {**dismissals.new_entry(), "head": "a" * 40, "open": [item(1)], "comment_id": 77, "node_id": "C_77", **more}
        return {"repositories": {REPO: {"reviewed": {"7": {"head_sha": "a" * 40}}, "baseline_initialized": True, dismissals.KEY: {"7": entry}}}}

    def test_an_edited_checklist_is_marked_and_the_mark_is_saved_with_the_cursor(self) -> None:
        scheduler = self.make(state=self.ledger(), store=DashboardStore(self.tmp / "dashboard.sqlite3"))
        self.listing.server_time = self.now
        scheduler.control()
        self.listing.prs[REPO] = [pr(7, "a" * 40)]
        scheduler.tick()
        self.listing.comments[(REPO, "issue")] = [comment(77, dismissals.MARKER, login=BOT, user_type="Bot"), comment(78, "hello")]
        scheduler._poll_mentions(REPO, 10)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))["repositories"][REPO]
        self.assertTrue(saved[dismissals.KEY]["7"]["unread"])
        self.assertEqual(saved["mentions"]["issue"]["since"], LATER)

    def test_the_thread_works_on_what_is_due_and_rests_after_a_failure(self) -> None:
        clock = {"t": 1000.0}
        scheduler = self.make(state=self.ledger(unread=True), monotonic=lambda: clock["t"])
        scheduler.control()
        with mock.patch.object(svc, "work_on_checklist", side_effect=[svc.ServiceError("502"), False, True]) as work:
            self.assertTrue(scheduler._work_on_checklists())
            self.assertFalse(scheduler._work_on_checklists(), "it rests")
            for _ in range(2):
                clock["t"] += sched_mod.CHECKLIST_REST_SECONDS + 1
                self.assertTrue(scheduler._work_on_checklists())
        self.assertEqual(work.call_count, 3)
        self.assertEqual(scheduler._leases, 0)

    def test_a_paused_service_leaves_the_checklist_for_later(self) -> None:
        scheduler = self.make(state=self.ledger(unread=True))
        scheduler.control()
        self.paused = True
        with mock.patch.object(svc, "work_on_checklist") as work:
            self.assertFalse(scheduler._work_on_checklists())
        work.assert_not_called()

    def test_the_approval_waits_for_a_review_under_way_but_the_tick_does_not(self) -> None:
        self.assertFalse(dismissals.due({"unsettled": True}, reviewing=True))
        self.assertTrue(dismissals.due({"unsettled": True}, reviewing=False))
        self.assertTrue(dismissals.due({"unread": True}, reviewing=True))

    def test_the_running_service_finds_a_tick_by_itself(self) -> None:
        scheduler = self.make(state=self.ledger(unread=True))
        seen_by: List[int] = []

        def work(client, config, config_path, number, state, *args):
            seen_by.append(number)
            dismissals.entry_of(svc.repo_state(state, REPO), number)["unread"] = False
            return True
        with mock.patch.object(svc, "work_on_checklist", side_effect=work):
            scheduler.control()
            scheduler.start()
            self.addCleanup(scheduler.stop)
            self.assertTrue(wait_for(lambda: seen_by == [7]))


class HistoryTest(unittest.TestCase):
    """GitHubClient.comment_history over GitHub's answer (measured on a live pull request, 31 Dec 2026)."""

    @staticmethod
    def answer(nodes: List[Dict[str, Any]], more: Optional[str] = None) -> Dict[str, Any]:
        return {"data": {"node": {"body": "now", "userContentEdits": {
            "pageInfo": {"hasNextPage": bool(more), "endCursor": more}, "nodes": nodes}}}}

    @staticmethod
    def node(ident: str, login: str = "kim", kind: str = "User", text: Optional[str] = "t") -> Dict[str, Any]:
        return {"id": ident, "createdAt": NOW, "diff": text, "editor": {"__typename": kind, "login": login}}

    def history(self, *answers: Dict[str, Any], after: str = "") -> Any:
        with mock.patch.object(svc.GitHubClient, "_load_token", lambda self: "token"):
            client = svc.GitHubClient("o/r")
        with mock.patch.object(client, "request", side_effect=list(answers)) as request:
            found = client.comment_history("IC_1", after)
        self.calls = request.call_args_list
        return found

    def test_newest_first_becomes_oldest_first_up_to_the_known_one(self) -> None:
        found = self.history(self.answer([self.node("3"), self.node("2", "review-of-legends", "Bot")], "c"), self.answer([self.node("1", text="old")]),
                             after="1")
        self.assertEqual([(edit["id"], edit["bot"]) for edit in found["edits"]], [("2", True), ("3", False)])
        self.assertEqual((found["before"], found["body"]), ("old", "now"))
        self.assertEqual(self.calls[1].args[2]["variables"]["cursor"], "c")

    def test_never_edited_deleted_and_unreadable(self) -> None:
        self.assertEqual(self.history(self.answer([])), {"body": "now", "before": None, "edits": []})
        self.assertIsNone(self.history({"data": {"node": None}, "errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}]}))
        with self.assertRaises(svc.ServiceError):
            self.history({"data": {"node": None}, "errors": [{"type": "INTERNAL", "message": "x"}]})


if __name__ == "__main__":
    unittest.main()
