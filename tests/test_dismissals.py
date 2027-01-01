"""Findings people dismiss with a checkbox (code_review_service/dismissals.py).

Who ticked what is read from the comment's edit history, so the fake GitHub
here keeps one as GitHub does: the first edit adds the text as posted and the
edit, each later one adds itself, and every version has its editor.
``DismissalLoopTest`` drives the whole way with the real review: a P1 is
posted, somebody ticks it, the pull request is approved without a new commit,
and the next review raises the same issue in other words on another line.
"""

from __future__ import annotations

import dataclasses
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
        self.accounts: Dict[str, int] = {"x": 5002}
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

    def collaborator(self, login: str) -> tuple:
        self.asked.append(login)
        return self.permissions.get(login, "write"), self.accounts.get(login, 0)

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

    def test_a_path_is_the_one_the_finding_names_in_either_format(self) -> None:
        located = {key: value for key, value in raw(title="[P1] 주소 규칙이 사라집니다").items() if key != "path"}
        located["code_location"] = {"absolute_file_path": "/run/source/src/a.py"}
        dismissed = dismissals.Dismissed(
            lambda: [item(3)], svc.titles_match, lambda found: svc.inside_checkout(svc.extract_finding_path(found), ["/run/source"]))
        self.assertEqual(dismissed.why_not(located, "D3"), "")

    def test_a_file_of_the_same_name_elsewhere_is_another_file(self) -> None:
        self.assertEqual(seen([item(3, path="index.ts")]).unnamed(raw(path="web/index.ts")), "")

    def test_each_reviewers_wording_counts_by_itself(self) -> None:
        also = [dismissals.wording("src/b.py", "The cache never expires", dismissals.code_lines("cache[key] = value"))]
        dismissed = seen([{**item(3), "also": also}])
        self.assertEqual(dismissed.unnamed(raw(path="src/b.py", title="[P1] The cache never expires", existing_code="cache[key] = value")), "D3")
        # The file of one and the code of the other make a finding nobody reported.
        self.assertIn("only the", dismissed.why_not(raw(path="src/b.py", title="[P1] Something else", existing_code="nothing_like(it)"), "D3"))
        self.assertEqual(dismissed.unnamed(raw(path="src/b.py")), "")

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

    def test_one_beyond_doubt_is_closed_whatever_else_the_report_says_of_it(self) -> None:
        by_design = {"id": "correctness#1", "why": "by_design", "reason": "It is documented.", "evidence": [{"path": "x.py", "quote": "documented here"}]}
        found, problems = self.read(not_posted=[by_design])
        self.assertEqual((problems, found.left, found.softened(), len(found.dismissed)), ([], [], False, 1))

    def test_the_reports_own_words_never_close_another_reviewers_finding(self) -> None:
        # Same file and line of code as the dismissed one, another problem; only the report's title is the old one.
        other = raw(title="[P1] The country lookup can hang")
        reads_like = {**KEEP, "path": "src/a.py", "title": "Rules are lost on save", "existing_code": "payload = country(rules)"}
        found, problems = self.read([reads_like], raised=other)
        self.assertEqual(([one["title"] for one in found.findings], found.dismissed), (["[P1] The country lookup can hang"], []))
        self.assertIn("reads like D3", problems[0])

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
                "body": "<!-- rol-list:aa -->\n" + "\n".join("- [%s] <!-- rol:%d --> x" % ("x" if n in ticked else " ", n) for n in range(1, of + 1))}

    def test_each_box_goes_to_the_one_who_ticked_it(self) -> None:
        edits = [self.version("1", "review-of-legends", bot=True), self.version("2", "kim", 1), self.version("3", "lee", 1, 3),
                 self.version("4", "kim", 3)]
        ticks = dismissals.read_ticks(edits, None, "aa", BOT)
        self.assertEqual([(tick.id, tick.ticked, tick.login) for tick in ticks], [(1, True, "kim"), (3, True, "lee"), (1, False, "kim")])

    def test_a_tick_the_service_wrote_over_is_still_found(self) -> None:
        # kim ticked in the second between the service's reading and its writing.
        edits = [self.version("2", "kim", 2), self.version("3", "review-of-legends", bot=True)]
        last = self.version("1", "review-of-legends", bot=True)["body"]
        self.assertEqual([(tick.id, tick.login) for tick in dismissals.read_ticks(edits, last, "aa", BOT)], [(2, "kim")])

    def test_another_bot_is_not_this_one(self) -> None:
        last = self.version("0", "review-of-legends", bot=True)["body"]
        self.assertEqual([(tick.id, tick.bot) for tick in dismissals.read_ticks([self.version("1", "zhuge-bot", 1, bot=True)], last, "aa", BOT)], [(1, True)])

    def test_nobody_is_credited_with_a_change_across_a_gap(self) -> None:
        posted, gone = self.version("1", "review-of-legends", bot=True), {**self.version("2", "author", 1), "body": None}
        # lee only edited text; the box was ticked in the version that is missing.
        edits = [posted, gone, self.version("3", "lee", 1), self.version("4", "kim", 1, 2)]
        self.assertEqual([(tick.id, tick.login) for tick in dismissals.read_ticks(edits, None, "aa", BOT)], [(2, "kim")])
        # Nor when the history does not reach back to what was read last, nor for the boxes of another list.
        self.assertEqual(dismissals.read_ticks([self.version("3", "lee", 1)], None, "aa", BOT), [])
        self.assertEqual(dismissals.read_ticks([posted, self.version("3", "lee", 1)], posted["body"], "bb", BOT), [])

    def test_who_may(self) -> None:
        def why(login="kim", bot=False, access="write", author_may=True, account=0):
            return dismissals.why_refused(
                dismissals.Tick(1, True, login, bot, NOW), lambda _: (access, account), {"login": "Dev", "id": 7}, author_may)
        self.assertEqual([why(), why(access="admin"), why("dev")], ["", "", ""])
        # Whoever lost the write access since, or an account GitHub does not know.
        self.assertEqual([why(access="read"), why(access=None)], [dismissals.NO_ACCESS] * 2)
        self.assertEqual(why("dev", author_may=False), dismissals.AUTHOR)
        self.assertEqual(why("renamed-since", author_may=False, account=7), dismissals.AUTHOR)
        self.assertEqual(why("lee", author_may=False, account=8), "")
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

    def review(self, *items: Dict[str, Any], known=(), given=()) -> Optional[Dict[str, Any]]:
        return dismissals.record_review(
            self.bucket, 3, head="a" * 40, items=items, approval={"reasons": []}, review_id=5, author={"login": "dev", "id": 7}, known=known,
            given=given, language="en", titles_match=svc.titles_match)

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

    def test_one_reopened_before_the_report_was_handed_in_is_open_too(self) -> None:
        # The reviewers were told to leave it out, and the last look at the list no longer had it.
        entry = self.review(item())
        dismissals.apply_ticks(entry, [(dismissals.Tick(1, True, "kim", False, NOW), ""), (dismissals.Tick(1, False, "lee", False, NOW), "")], NOW)
        entry = self.review(known=[], given=[1])
        self.assertEqual(([one["id"] for one in entry["open"]], entry["reopened"]), ([1], True))

    def test_the_wordings_of_earlier_reviews_are_kept(self) -> None:
        self.review(item())
        entry = self.review(item(title="Rules are lost when one saves"))
        self.assertEqual([one["title"] for one in dismissals.wordings(entry["open"][0])], ["Rules are lost when one saves", "Rules are lost on save"])

    def test_the_clock_for_forgetting_starts_when_github_says_it_is_closed(self) -> None:
        self.review(item())
        start = dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc)

        def day(days: int) -> dt.datetime:
            return start + dt.timedelta(days=days)
        self.assertEqual(dismissals.forget_closed(self.bucket, day(400)), [], "never seen closed, however long ago anybody ticked")
        self.assertTrue(dismissals.note_listing(self.bucket, [1, 2], day(100).isoformat(timespec="seconds")))
        self.assertFalse(dismissals.note_listing(self.bucket, [1, 2], day(101).isoformat(timespec="seconds")), "the clock runs already")
        self.assertEqual(dismissals.forget_closed(self.bucket, day(180)), [])
        self.assertTrue(dismissals.note_listing(self.bucket, [3], day(181).isoformat(timespec="seconds")), "opened again")
        self.assertEqual(dismissals.forget_closed(self.bucket, day(400)), [])
        dismissals.note_listing(self.bucket, [], day(400).isoformat(timespec="seconds"))
        self.assertFalse(dismissals.due({**self.bucket[dismissals.KEY]["3"], "unwritten": True}, reviewing=False))
        self.assertEqual(dismissals.forget_closed(self.bucket, day(491)), ["3"])


class CommentTest(unittest.TestCase):
    def entry(self, **more: Any) -> Dict[str, Any]:
        return {**dismissals.new_entry(), "head": "abcdef0123456789", "approval": {"reasons": []}, **more}

    def test_what_it_shows(self) -> None:
        body = dismissals.render(self.entry(
            open=[item(2, lowered=True, title="Maybe slow"), item(1, link="https://github.invalid/x#r1")],
            dismissed=[item(4, title="Old one", by="kim", at=NOW)]), approves=True)
        self.assertTrue(body.startswith(dismissals.MARKER + "\n<!-- rol-list:"))
        self.assertIn("\n## Blocking findings\n", body)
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
        few = dismissals.render(self.entry(dismissed=[{**one, "by": "kim"} for one in many]), approves=True)
        self.assertIn("older ones, which stay dismissed.", few)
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

    before = {path: text for path, text in BEFORE.items() if path != "README.md"}
    after = {path: text for path, text in AFTER.items() if path != "README.md"}

    def setUp(self) -> None:
        super().setUp()
        self.bucket: Dict[str, Any] = {"reviewed": {}}
        self.approver = Approver()
        self.same_commit = False
        self.__dict__.pop("client", None)
        # The same files give the same commit in every review of a test.
        dates = mock.patch.dict("os.environ", {"GIT_AUTHOR_DATE": "2026-12-31T10:00:00Z", "GIT_COMMITTER_DATE": "2026-12-31T10:00:00Z"})
        dates.start()
        self.addCleanup(dates.stop)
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

    def work_on(self, client: LoopClient, times: int, **more) -> bool:
        """The checklist thread's work, ``times`` in a row, without a review."""
        config = {"repositories": ["owner/repo"], "auto_approve": {"enabled": True, "token_path": str(self.key)}, **more}
        path = self.key.parent / "config" / "reviewer.json"
        state = {"repositories": {"owner/repo": self.bucket}}
        return all([svc.work_on_checklist(client, config, path, 3, state, self.key.parent / "state.json", self.store) for _ in range(times)])

    def run_review(self, *steps, posted: bool = True, raises: Any = None, **more) -> None:
        """A review, then ``steps`` with the checklist worked on after each. The timeline goes on from the last review."""
        earlier = getattr(self, "client", None)

        def then(config, config_path):
            for step in (lambda: None, *steps):
                step()
                self.work_on(self.client, 1, **{key: config[key] for key in ("dismissals", "approval") if key in config})

        def next_client():
            client = LoopClient()
            if earlier is not None:
                client.timeline, client.versions = earlier.timeline, earlier.versions
            return client
        self.new_client = next_client
        self.assertEqual(self.review(
            bucket=self.bucket, then=then, force=self.same_commit, raises=raises, auto_approve={"enabled": True, "token_path": str(self.key)},
            mentions={"default_reply_language": "en"}, **more), None if raises else posted)
        self.same_commit = False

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
        self.assertIn("kim", self.client.asked)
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
            self.assertIn("- [ ] <!-- rol:1 -->", self.client.checklist["body"])
            self.assertIn("a bot cannot dismiss a finding", self.client.checklist["body"])
            self.client.permissions["park"] = "read"
            self.client.tick(1, "park")
        self.post_p1(lambda: self.client.tick(1, "zhuge-liang-bot", bot=True), lost_access)
        body = self.client.checklist["body"]
        self.assertIn("- [ ] <!-- rol:1 -->", body)
        self.assertIn("The tick by `park` does not count: no write access to the repository.", body)
        self.assertEqual((self.approver.standing, self.bucket[dismissals.KEY]["3"]["dismissed"]), ([], []))
        self.assertNotIn("zhuge-liang-bot", self.client.asked, "a bot is not even asked for")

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

    # ------------------------------------------------- what the review of this feature found
    def test_a_rereview_that_is_not_posted_leaves_no_word_to_approve_on(self) -> None:
        self.post_p1()
        before = dict(self.bucket["reviewed"]["3"])
        self.lead = [[call("correctness")]]  # no report: the attempt fails

        def tick():
            self.assertIn("did not end with a posted review", self.client.checklist["body"])
            self.client.tick(1, "kim")
        self.same_commit = True  # as the dashboard's Retrigger reviews it
        self.run_review(tick, posted=False)
        self.assertEqual(self.approver.standing, [])
        self.assertNotIn(svc.VERDICT, self.bucket["reviewed"]["3"], "the check stays as the failed attempt left it")
        self.assertEqual(before["head_sha"], self.bucket["reviewed"]["3"]["head_sha"])
        # The tick is kept: the next review that is posted counts it.
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report()]]
        self.same_commit = True
        self.run_review()
        self.assertEqual(len(self.approver.standing), 1)

    def test_a_review_whose_post_was_not_confirmed_is_listed_and_approves_nothing(self) -> None:
        lost = svc.ServiceError("connection reset")
        lost.transport_error = True  # type: ignore[attr-defined]
        self.lead = [[call("correctness")], [report([KEEP])]]
        with mock.patch.object(LoopClient, "create_review", side_effect=lost):
            self.run_review(lambda: self.client.tick(1, "kim"), raises=svc.ServiceError)
        self.assertIn("- [x] <!-- rol:1 -->", self.client.checklist["body"])
        self.assertEqual(self.approver.standing, [])

    def test_an_approval_that_could_not_be_taken_back_is_tried_again(self) -> None:
        def untick():
            self.approver.fail["dismissals"] = "Bad gateway (HTTP 502)"
            self.client.tick(1, "lee", on=False)

        def github_is_back():
            entry = self.bucket[dismissals.KEY]["3"]
            self.assertEqual((len(self.approver.standing), entry["unsettled"], entry["reopened"]), (1, True, True))
            self.approver.fail.clear()
        self.post_p1(lambda: self.client.tick(1, "kim"), untick, github_is_back)
        self.assertEqual(self.approver.standing, [])
        self.assertFalse(self.bucket[dismissals.KEY]["3"]["unsettled"])

    def test_a_tick_on_an_optional_reviewers_finding_never_fails_the_check(self) -> None:
        other = {**LOST, "title": "[P1] The limit has no unit", "path": "src/extra.py", "line": 1, "existing_code": "LIMIT = 10"}
        self.reviewers.update(correctness=[], security=[LOST, other])
        kept = [{**KEEP, "sources": ["security#1"]}, {**KEEP, "sources": ["security#2"], "path": "src/extra.py", "line": 1,
                                                      "existing_code": "LIMIT = 10", "title": "The limit has no unit"}]
        self.lead = [[call("correctness", "security")], [report(kept)]]
        self.run_review(lambda: self.client.tick(1, "kim"))
        self.assertEqual(self.status(), "success")
        self.assertEqual(len(self.bucket[dismissals.KEY]["3"]["open"]), 1)
        self.assertNotIn(svc.VERDICT, self.bucket["reviewed"]["3"], "nothing else is queued for the check")

    def test_a_tick_on_a_comment_the_ledger_did_not_know_yet(self) -> None:
        create = LoopClient.create_issue_comment

        def answer_is_lost(client, number, body):
            create(client, number, body)
            raise svc.ServiceError("connection reset")
        with mock.patch.object(LoopClient, "create_issue_comment", answer_is_lost), self.assertRaises(svc.ServiceError):
            self.post_p1()
        # kim ticks it before the service tries again and finds its own comment.
        self.client.tick(1, "kim")
        self.work_on(self.client, 2)
        self.assertEqual([one["by"] for one in self.bucket[dismissals.KEY]["3"]["dismissed"]], ["kim"])
        self.assertEqual(len(self.client.timeline), 1, "no second comment")

    def test_a_new_comment_is_read_once_without_another_edit(self) -> None:
        self.post_p1()
        # The watcher passed this tick by: it came before the ledger knew the comment's number.
        self.client.tick(1, "kim")
        self.assertTrue(dismissals.due(self.bucket[dismissals.KEY]["3"], reviewing=False))
        self.work_on(self.client, 1)
        self.assertEqual(len(self.bucket[dismissals.KEY]["3"]["dismissed"]), 1)

    def test_every_save_says_an_edit_is_unread_until_it_was_read(self) -> None:
        self.post_p1()
        entry = self.bucket[dismissals.KEY]["3"]
        self.work_on(self.client, 1)
        dismissals.note_comment(self.bucket, {"id": entry["comment_id"]})
        seen_while_reading = []
        history = LoopClient.comment_history

        def reading(client, node_id, after=""):
            seen_while_reading.append(dismissals.due(json.loads(json.dumps(entry)), reviewing=True))
            return history(client, node_id, after)
        with mock.patch.object(LoopClient, "comment_history", reading):
            self.work_on(self.client, 1)
        self.assertEqual((seen_while_reading, dismissals.due(entry, reviewing=True)), ([True], False))

    def test_the_app_itself_never_approves_on_a_dismissal(self) -> None:
        trusted = {"approval": {"enabled": True, "trusted_authors": ["x"]}}
        self.post_p1(lambda: self.client.tick(1, "kim"))
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report()]]
        self.run_review(**trusted)
        self.assertEqual(self.client.posted[-1][2], "COMMENT")
        self.bucket.clear()  # the control: a pull request with no dismissal
        self.bucket["reviewed"] = {}
        self.run_review(**trusted)
        self.assertEqual(self.client.posted[-1][2], "APPROVE")

    def test_a_moved_base_is_compared_with_the_scope_that_was_reviewed(self) -> None:
        self.post_p1()
        record = self.bucket[dismissals.KEY]["3"]["approval"]
        for changed, standing in ((True, 0), (False, 1)):
            self.client.pr = {**self.client.pr, "base": {**self.client.pr["base"], "sha": "f" * 40}}
            self.bucket[dismissals.KEY]["3"].update(approval=dict(record), unsettled=True)
            dismissals.apply_ticks(self.bucket[dismissals.KEY]["3"], [(dismissals.Tick(1, True, "kim", False, NOW), "")], NOW)
            self.work_on(self.client, 1, **({"review_scope": {"exclude_comments": True}} if changed else {}))
            self.assertEqual(len(self.approver.standing), standing)

    def test_the_check_does_not_turn_green_for_another_diff(self) -> None:
        def parent_landed():
            self.client.list_files = lambda number: [{"filename": "src/other.py", "patch": "@@ -0,0 +1 @@\n+x = 1"}]
            self.client.tick(1, "kim")
        self.post_p1(parent_landed)
        self.assertEqual((self.approver.standing, self.status()), ([], "failure"))
        self.assertNotIn(svc.VERDICT, self.bucket["reviewed"]["3"])
        self.assertIn("The required check stays as it is", self.client.checklist["body"])

    def test_a_reviewer_that_was_told_of_a_reopened_dismissal_runs_again_on_a_retry(self) -> None:
        kept = {"agent": "a", "summary": "fine", "findings": [], svc.REVIEWED_BASE_KEY: "b", svc.REVIEWED_DIFF_KEY: "d", svc.TOLD_DISMISSED_KEY: [1]}
        reuse = {"head_sha": "h", "results": {"a": kept}}
        self.assertEqual(list(svc.reused_agent_results(reuse, [{"id": "a"}], "h", "b", "d", dismissed=[1, 2])[0]), ["a"])
        found, why = svc.reused_agent_results(reuse, [{"id": "a"}], "h", "b", "d", dismissed=[2])
        self.assertEqual(found, {})
        self.assertIn("open again", why)

    def test_a_late_tick_reaches_a_report_that_posts_nothing(self) -> None:
        self.post_p1()
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = [REWORDED]
        by_design = {"id": "correctness#1", "why": "by_design", "reason": "It is documented.", "observation": True, "evidence": DROP["evidence"]}
        named = {"id": "correctness#1", "why": "dismissed", "dismissed": "D1", "reason": ""}

        def tick_then_report(request):
            entry = dismissals.entry_of(self.bucket, 3)
            dismissals.apply_ticks(entry, [(dismissals.Tick(1, True, "kim", False, NOW), "")], NOW)
            return [report([], [by_design])]
        self.lead = [[call("correctness")], tick_then_report, [report([], [named])]]
        self.run_review()
        self.assertEqual((self.bucket[dismissals.KEY]["3"]["open"], len(self.approver.standing)), ([], 1))

    def test_a_new_problem_is_not_held_back_by_the_open_thread_of_a_dismissed_one(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "kim"))
        first = self.comments[0]["body"]
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = [{**LOST, "title": "[P1] The country lookup can hang"}]
        self.lead = [[call("correctness")], [report([{**KEEP, "title": "The country lookup can hang"}])]]

        def still_open(client, number):
            pull = {"headRefOid": client.pr["head"]["sha"], "baseRefOid": client.pr["base"]["sha"]}
            return [{**thread_node("T1", "src/rules.py", 3, body=first), "pullRequest": pull}]
        with mock.patch.object(LoopClient, "list_review_threads", still_open):
            self.run_review()
        self.assertIn("The country lookup can hang", self.comments[0]["body"])
        self.assertEqual(self.bucket[dismissals.KEY]["3"]["open"][0]["link"], "")

    def test_a_failed_attempt_does_not_count_it_in_the_progress_either(self) -> None:
        self.post_p1(lambda: self.client.tick(1, "kim"))
        self.bucket["reviewed"]["3"]["head_sha"] = "0" * 40
        self.reviewers["correctness"] = [{**LOST, "title": "[P1] Address rules are lost on save"}]
        self.lead = [[call("correctness")]]
        self.run_review(posted=False)
        self.assertNotIn("P1 x 1", self.client.progress_bodies[-1])

    def test_a_shared_thread_keeps_what_is_said_about_the_other_finding(self) -> None:
        node = thread_node("T1", "src/a.py", 3, replies=("lee",))
        both = dataclasses.replace(svc.parse_bot_thread(node, BOT), titles=frozenset({"rules are lost on save", "name the limit"}), title="Rules are lost on save")
        left = svc.without_dismissed(both, [item(1)])
        self.assertEqual((left.titles, left.title), (frozenset({"name the limit"}), "name the limit"))
        self.assertIsNone(svc.without_dismissed(left, [item(2, title="Name the limit")]))
        self.assertIs(svc.without_dismissed(both, [item(1, path="src/z.py")]), both)

    def test_two_findings_of_one_name_get_their_own_links(self) -> None:
        entry = {**dismissals.new_entry(), "review_id": 5, "open": [item(1), {**item(2), "line": 90}, {**item(3), "line": 7}]}
        meta = svc.thread_meta_line([svc.Finding("a", "src/a.py", 3, "high", "Rules are lost on save", "b")])
        client = LoopClient()
        client.line_comments = [{"path": "src/a.py", "line": line, "body": "x\n" + meta, "html_url": "u%d-%d" % (line, at)}
                                for at, line in enumerate((3, 90, 7, 7))]
        svc.link_checklist(client, 3, entry)
        self.assertEqual([one["link"] for one in entry["open"]], ["u3-0", "u90-1", ""])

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

    def state_entry(self) -> Dict[str, Any]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))["repositories"][REPO][dismissals.KEY]["7"]

    def test_an_edited_checklist_is_marked_and_the_mark_is_saved_with_the_cursor(self) -> None:
        scheduler = self.make(state=self.ledger(), store=DashboardStore(self.tmp / "dashboard.sqlite3"))
        self.listing.server_time = self.now
        scheduler.control()
        self.listing.prs[REPO] = [pr(7, "a" * 40)]
        scheduler.tick()
        self.listing.comments[(REPO, "issue")] = [comment(77, dismissals.MARKER, login=BOT, user_type="Bot"), comment(78, "hello")]
        before = self.state_entry()["edits_seen"]
        scheduler._poll_mentions(REPO, 10)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))["repositories"][REPO]
        self.assertEqual(saved[dismissals.KEY]["7"]["edits_seen"], before + 1)
        self.assertEqual(saved["mentions"]["issue"]["since"], LATER)

    def test_the_thread_works_on_what_is_due_and_rests_after_a_failure(self) -> None:
        clock = {"t": 1000.0}
        scheduler = self.make(state=self.ledger(edits_seen=1), monotonic=lambda: clock["t"])
        scheduler.control()
        with mock.patch.object(svc, "work_on_checklist", side_effect=[svc.ServiceError("502"), False, True]) as work:
            self.assertTrue(scheduler._work_on_checklists())
            self.assertFalse(scheduler._work_on_checklists(), "it rests")
            clock["t"] += sched_mod.CHECKLIST_REST_SECONDS + 1
            self.assertTrue(scheduler._work_on_checklists())
            clock["t"] += sched_mod.CHECKLIST_REST_SECONDS + 1
            self.assertFalse(scheduler._work_on_checklists(), "twice as long after the second time")
            clock["t"] += sched_mod.CHECKLIST_REST_SECONDS
            self.assertTrue(scheduler._work_on_checklists())
        self.assertEqual((work.call_count, scheduler._checklist_rests), (3, {}))
        self.assertEqual(scheduler._leases, 0)

    def test_a_paused_service_leaves_the_checklist_for_later(self) -> None:
        scheduler = self.make(state=self.ledger(edits_seen=1))
        scheduler.control()
        self.paused = True
        with mock.patch.object(svc, "work_on_checklist") as work:
            self.assertFalse(scheduler._work_on_checklists())
        work.assert_not_called()

    def test_the_approval_waits_for_a_review_under_way_but_the_tick_does_not(self) -> None:
        self.assertFalse(dismissals.due({"unsettled": True}, reviewing=True))
        self.assertTrue(dismissals.due({"unsettled": True}, reviewing=False))
        self.assertTrue(dismissals.due({"edits_seen": 2, "edits_read": 1}, reviewing=True))

    def test_no_review_starts_while_an_approval_is_settled_and_the_other_way_round(self) -> None:
        scheduler = self.make(state=self.ledger())
        scheduler.control()
        self.listing.prs[REPO] = [pr(7, "b" * 40)]
        scheduler.tick()
        key = (REPO.lower(), 7)
        with scheduler._reserve(key) as free:
            self.assertTrue(free)
            with scheduler._cond:
                self.assertIsNone(scheduler._next_candidate_locked())
            with scheduler._reserve(key) as again:
                self.assertFalse(again)
        with scheduler._cond:
            self.assertEqual(scheduler._next_candidate_locked().key, key)
            scheduler._in_flight[key] = "update"
        with scheduler._reserve(key) as free:
            self.assertFalse(free, "the review settles it when it ends")

    def test_a_check_that_was_replaced_meanwhile_is_not_sent(self) -> None:
        verdict = {"context": "review-of-legends/required/main", "state": "success", "description": "d", "url": "u"}
        state = self.ledger()
        state["repositories"][REPO]["reviewed"]["7"][svc.VERDICT] = verdict
        scheduler = self.make(state=state)
        scheduler.control()
        listed = [pr(7, "a" * 40)]
        self.listing.prs[REPO] = listed
        scheduler._list_open_prs(REPO)
        due = scheduler._statuses_due

        def a_retrigger_starts_after_the_batch_was_made(*args):
            found = due(*args)
            svc.repo_state(scheduler.state, REPO)["reviewed"]["7"].pop(svc.VERDICT, None)
            return found
        with mock.patch.object(scheduler, "_statuses_due", a_retrigger_starts_after_the_batch_was_made):
            scheduler._post_statuses(REPO, listed, 10)
        self.assertNotIn("success", [state for _, _, state, _, _, context in self.listing.statuses if context == verdict["context"]])

    def test_a_listing_says_which_checklists_are_of_closed_pull_requests(self) -> None:
        scheduler = self.make(state=self.ledger())
        scheduler.control()
        self.listing.prs[REPO] = [pr(8, "b" * 40)]
        scheduler.tick()
        self.assertTrue(self.state_entry()["closed_at"])
        self.listing.prs[REPO] = [pr(7, "a" * 40)]
        scheduler.tick()
        self.assertEqual(self.state_entry()["closed_at"], "")
        self.listing.list_error = svc.ServiceError("502")
        scheduler.tick()
        self.assertEqual(self.state_entry()["closed_at"], "", "a listing that failed closes nothing")

    def test_the_running_service_finds_a_tick_by_itself(self) -> None:
        scheduler = self.make(state=self.ledger(edits_seen=1))
        seen_by: List[int] = []

        def work(client, config, config_path, number, state, *args):
            seen_by.append(number)
            dismissals.entry_of(svc.repo_state(state, REPO), number)["edits_read"] = 1
            return True
        with mock.patch.object(svc, "work_on_checklist", side_effect=work):
            scheduler.control()
            scheduler.start()
            self.addCleanup(scheduler.stop)
            self.assertTrue(wait_for(lambda: seen_by == [7]))


class OnceTest(unittest.TestCase):
    def test_once_reads_the_ticks_before_a_review_and_posts_the_list_after_it(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            entry = {**dismissals.new_entry(), "head": "a" * 40, "open": [item(1)], "comment_id": 77, "node_id": "C", "edits_seen": 3, "edits_read": 3}
            path.write_text(json.dumps({"repositories": {"o/r": {
                "reviewed": {"7": {"head_sha": "a" * 40}}, "baseline_initialized": True, dismissals.KEY: {"7": entry}}}}), encoding="utf-8")
            did: List[str] = []

            def work(client, config, config_path, number, state, state_path, store):
                did.append("checklist")
                svc.repo_state(state, "o/r")[dismissals.KEY]["7"].update(edits_read=4, unwritten=False)
                return True

            def review(client, config, config_path, listed, repository, bucket, *args, **kwargs):
                did.append("review")
                bucket[dismissals.KEY]["7"]["unwritten"] = True
                return True
            client = mock.Mock(repo="o/r", list_open_prs=lambda: [pr(7, "b" * 40), pr(8, "c" * 40)])
            config = {"repositories": ["o/r"], "work_dir": folder, "agents": []}
            args = mock.Mock(dry_run=False, repo=None, pr=None, force=False)
            with mock.patch.object(svc, "make_github_client", return_value=client), mock.patch.object(svc, "run_poll_review", review), \
                 mock.patch.object(svc, "work_on_checklist", work), mock.patch.object(svc, "log"), \
                 mock.patch.object(svc, "review_repositories", return_value=["o/r"]), \
                 mock.patch.object(svc.dashboard_execution, "open_store", return_value=mock.Mock()), \
                 mock.patch.object(svc.dashboard_execution, "drain_retry_requests"):
                ended = svc._run_once_locked(args, config, Path(folder) / "reviewer.json", path, mock.Mock())
        self.assertEqual((ended, did), (0, ["checklist", "review", "checklist", "review"]), "the second pull request has no list")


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
