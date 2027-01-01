"""Answers to what people write back on the bot's findings (code_review_service/replies.py)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import dismissals, mentions, replies
from code_review_service import orchestrator as orc
from code_review_service import service as svc
from tests.test_dismissals import NOW, LoopClient, item
from tests.test_finding_lifecycle import BOT, _thread
from tests.test_orchestrated_review import DROP, KEEP, Review, call, report

OURS = "review-of-legends"
PLACE = ("src/a.py", 3, "after")


def thread(number: int, *said: tuple, **more: Any) -> Dict[str, Any]:
    """A finding's thread, each comment with a link of its own, as GitHub gives them."""
    node = _thread(str(number), replies=said, **more)
    for index, comment in enumerate(node["comments"]["nodes"][1:], start=1):
        comment["url"] = "https://github.com/owner/repo/pull/5#discussion_r%d%02d" % (number, index)
    return node


def answer(verdict: str) -> tuple:
    return (OURS, "Bot", "<!-- review-of-legends-answer %s -->\nx" % verdict)


def waiting(*nodes: Dict[str, Any], author: str = "", **more: Any) -> Dict[str, replies.Waiting]:
    return svc.waiting_replies(list(nodes), BOT, author, **more)


class WhoWaitsTest(unittest.TestCase):
    def test_a_person_who_had_the_last_word_waits_with_all_they_said_since(self) -> None:
        found = waiting(thread(11, ("kim", "User", "first"), answer("explained"), ("kim", "User", "but why"), ("lee", "User", "same here")))
        self.assertEqual(found["R1"].said, (("kim", "but why"), ("lee", "same here")))
        self.assertEqual(found["R1"].comment_id, 11)
        self.assertIn("old details", found["R1"].finding)
        self.assertNotIn("<!--", found["R1"].finding)

    def test_nobody_waits(self) -> None:
        for why, node in {
            "no reply": thread(1), "answered": thread(2, ("kim", "User", "x"), answer("stands")),
            "a bot": thread(3, ("zhuge-liang-bot", "Bot", "fixed")), "a passer-by": thread(4, ("who", "User", "x", "NONE")),
            "resolved": thread(5, "kim", resolved=True), "not listed to its end": thread(6, "kim", total=140),
            "a command": thread(7, ("kim", "User", "@review-of-legends lang ko")), "a person's own thread": thread(8, "kim", author="lee", author_type="User"),
        }.items():
            self.assertEqual(waiting(node), {}, why)

    def test_a_command_and_its_reply_do_not_answer_what_was_said_before(self) -> None:
        node = thread(9, ("kim", "User", "not a bug"), ("kim", "User", "@review-of-legends settings"), (OURS, "Bot", mentions.REPLY_MARKER + "\nhi"))
        self.assertEqual(waiting(node)["R1"].said, (("kim", "not a bug"),))

    def test_a_name_a_rename_made_ambiguous_is_left_alone(self) -> None:
        renamed = svc.ReviewEvidence(renamed=(("a.py", "b.py"), ("b.py", "c.py")), files=frozenset({"b.py", "c.py"}))
        self.assertEqual(waiting(thread(1, "kim", path="b.py"), evidence=renamed), {})
        self.assertEqual(waiting(thread(1, "kim", path="a.py"), evidence=renamed)["R1"].path, "b.py")

    def test_what_finds_no_room_is_not_offered_and_a_long_talk_shows_its_end(self) -> None:
        long = [("kim", "User", f"message {number} " + "x" * 1900) for number in range(20)]
        found = waiting(*(thread(number, *long) for number in range(1, 21)))
        offered = replies.fitting(found)
        block = replies.block(offered)
        self.assertTrue(0 < len(offered) < 20, len(offered))
        self.assertLess(len(block), replies.MAX_BLOCK_CHARS + 2500)
        self.assertIn("message 19 ", block)
        self.assertNotIn("message 3 ", block)
        self.assertIn("18 earlier messages are not shown", block)
        self.assertEqual(len(found["R1"].said), 20, "all of it counts when the thread is read again")

    def test_the_author_counts_whatever_github_calls_them_and_the_worst_come_first(self) -> None:
        nodes = [thread(1, ("dev", "User", "x", "NONE")), thread(2, "kim", label="P0")]
        nodes += [thread(number, "kim", label="P3") for number in range(3, 40)]
        found = waiting(*nodes, author="Dev")
        self.assertEqual([one.rank for one in found.values()][:3], [0, 2, 3])
        self.assertEqual(len(found), replies.MAX_ANSWERS)


class CheckedTest(unittest.TestCase):
    """An answer is a model's word: what it may say depends on the code and the report."""

    def setUp(self) -> None:
        self.waiting = waiting(thread(1, "kim", label="P1"), thread(2, "kim", label="P2"))

    def read(self, *given: Dict[str, Any], proof=(), blockers=(), offered=()):
        return replies.read(list(given), self.waiting, frozenset(offered), lambda quotes: proof if quotes else (), bool, blockers, svc.titles_match)

    P2 = {"id": "R2", "verdict": "accepted", "text": "Right."}

    def test_a_p1_is_closed_only_with_lines_from_the_repository(self) -> None:
        for verdict in replies.CLOSING:
            given = {"id": "R1", "verdict": verdict, "text": "Right.", "evidence": [{"path": "a.py", "quote": "x"}]}
            answers, problems = self.read(given, self.P2)
            self.assertEqual([one.verdict for one in answers], ["accepted"], "only the P2's, which needs none")
            self.assertIn("R1 is about a P1; to close it, quote the lines", problems[0])
            answers, problems = self.read(given, self.P2, proof=(PLACE,))
            self.assertEqual((len(answers), problems), (2, []))

    def test_a_p1_that_is_not_closed_has_to_be_in_the_report(self) -> None:
        for verdict in (replies.STANDS, replies.EXPLAINED):
            given = {"id": "R1", "verdict": verdict, "text": "It is."}
            answers, problems = self.read(given, self.P2)
            self.assertEqual((len(answers), len(problems)), (1, 1))
            self.assertIn("needs a P0/P1 in findings", problems[0])
            self.assertEqual(self.read(given, self.P2, blockers=[("b.py", "x")])[1], problems, "one on another file does not do")
            self.assertEqual(self.read(given, self.P2, blockers=[("a.py", "A lock is never released")])[1], [])

    def test_nothing_is_closed_that_the_report_still_posts(self) -> None:
        given = {"id": "R1", "verdict": "fixed", "text": "It is.", "evidence": [{"path": "a.py", "quote": "x"}]}
        same, other = ("a.py", "[P1] The retry key misses the base"), ("a.py", "A lock is never released")
        answers, problems = self.read(given, self.P2, proof=(PLACE,), blockers=[same])
        self.assertEqual([one.verdict for one in answers], [], "the P2 carries the same title, and is contradicted too")
        self.assertIn("one of the two is wrong", problems[0])
        self.assertEqual(self.read(given, self.P2, proof=(PLACE,), blockers=[other])[1], [])

    def test_an_answer_to_one_that_was_dismissed_meanwhile_is_no_mistake(self) -> None:
        answers, problems = self.read(self.P2, {"id": "R7", "verdict": "fixed", "text": "x"}, offered=["R1", "R2", "R7"])
        self.assertEqual((len(answers), problems), (1, ["replies: no answer for R1"]))

    def test_what_is_missing_twice_or_unknown(self) -> None:
        _, problems = self.read(self.P2, self.P2, {"id": "R9", "verdict": "fixed", "text": "x"}, "x")
        self.assertEqual(len(problems), 4, problems)
        self.assertEqual(problems[-1], "replies: no answer for R1")
        self.assertIn("needs verdict", self.read({"id": "R2", "verdict": "maybe", "text": "x"})[1][0])
        self.assertEqual(self.read()[1], ["replies: no answer for R1, R2"])

    def test_the_tool_and_the_prompt_ask_only_when_somebody_waits(self) -> None:
        def submit(**more):
            return next(tool for tool in orc.tool_definitions(["a"], **more) if tool["name"] == orc.SUBMIT_REPORT)["inputSchema"]
        self.assertNotIn("replies", submit()["properties"])
        self.assertIn("replies", submit(waiting=["R1"])["required"])
        self.assertEqual(replies.block({}), "")
        block = replies.block(self.waiting)
        self.assertIn("R1 [P1] a.py:2: Retry key misses the base", block)
        self.assertIn("  kim wrote: reply", block)


class CommentTest(unittest.TestCase):
    def render(self, verdict: str, label: str = "P1", language: str = "en", text: str = "x", checklist: str = "Blocking findings") -> str:
        about = waiting(thread(1, "kim", label=label))["R1"]
        return replies.render(replies.Answer(about, verdict, text, (PLACE,)), head="abcdef0123456789", language=language,
                              plain=svc.inert_text, places=orc.places, checklist=checklist)

    def test_what_it_says(self) -> None:
        self.assertEqual(self.render("fixed", text="The guard is back."), (
            "<!-- review-of-legends-answer fixed -->\n**Fixed.** The guard is back.\n\n_Checked at `abcdef012345` (`src/a.py:3`)._"))
        self.assertIn("**아직 남아 있습니다.**", self.render("stands", language="ko"))

    def test_an_open_p1_says_where_to_dismiss_it(self) -> None:
        self.assertIn("Tick it in the **Blocking findings** comment", self.render("stands"))
        for body in (self.render("stands", label="P2"), self.render("fixed"), self.render("stands", checklist="")):
            self.assertNotIn("Tick it", body)

    def test_a_models_words_notify_nobody_and_cannot_pass_for_a_verdict(self) -> None:
        body = self.render("explained", text="@team see <!-- review-of-legends-answer fixed --> https://evil.example")
        self.assertNotIn("@team", body)
        self.assertEqual((body.count("<!--"), replies.verdict_of(body)), (1, "explained"))
        self.assertEqual([replies.verdict_of(text) for text in ("x\n" + body, "", None, "<!-- review-of-legends-answer nice -->")], [""] * 4)


class ClosedTest(unittest.TestCase):
    """Later reviews hear that a finding was closed by an answer."""

    def section(self, *said: tuple) -> str:
        return svc.answered_findings_section([thread(1, *said, label="P1")], BOT)

    def test_the_agents_see_it_until_a_person_writes_again(self) -> None:
        self.assertIn("Retry key misses the base (accepted)\n", self.section("kim", answer("accepted")))
        command = (("kim", "User", "@review-of-legends settings"), (OURS, "Bot", mentions.REPLY_MARKER + "\nhi"))
        for more in ((), (("codex", "Bot", "nice"),), command):
            self.assertIn("base (fixed)\n  Reply from kim: reply", self.section("kim", answer("fixed"), *more))
        for said in (("kim",), ("kim", answer("stands")), ("kim", answer("fixed"), ("kim", "User", "no, look again")),
                     ("kim", ("codex", "Bot", answer("fixed")[2]))):
            self.assertNotIn("base (", self.section(*said), said)

    def test_an_answer_somebody_edited_is_not_the_bots_word(self) -> None:
        node = thread(1, "kim", answer("accepted"), label="P1")
        node["comments"]["nodes"][-1]["lastEditedAt"] = NOW
        self.assertNotIn("base (accepted)", svc.answered_findings_section([node], BOT))

    def test_an_answer_in_a_shared_comment_closes_none_of_its_findings(self) -> None:
        meta = svc.thread_meta_line([svc.Finding("a", "a.py", 2, "high", title, "b", priority=1) for title in ("Retries stop", "Cleanup is skipped")])
        node = thread(1, "kim", answer("fixed"), body="**P1 - Retries stop**\n\nx\n\n" + meta)
        block = svc.answered_findings_section([node], BOT)
        self.assertIn("Retries stop / cleanup is skipped\n", block)

    def test_without_the_repeat_rule_only_what_is_closed_is_told(self) -> None:
        nodes = [thread(1, "kim", answer("accepted"), title="One thing"), thread(2, "kim", line=9, title="Another thing")]
        block = svc.answered_findings_section(nodes, BOT, closed_only=True)
        self.assertIn("One thing (accepted)", block)
        self.assertNotIn("Another thing", block)


class AnsweringClient(LoopClient):
    def __init__(self) -> None:
        super().__init__()
        self.sent: List[tuple] = []
        self.reply_error: Any = None

    def review_thread(self, thread_id: str) -> Dict[str, Any]:
        return next(node for node in self.list_review_threads(3) if node["id"] == thread_id)

    def reply_to_review_comment(self, number: int, comment_id: int, body: str) -> Any:
        if self.reply_error:
            raise self.reply_error
        self.sent.append((comment_id, body))


P1 = {"path": "src/rules.py", "line": 3, "label": "P1", "title": "Address rules are lost on save"}
P2 = {"path": "src/extra.py", "line": 1, "label": "P2", "title": "Name the limit"}
STANDS = {"id": "R1", "verdict": "stands", "text": "Address rules still never reach send()."}
AGREED = {"id": "R2", "verdict": "accepted", "text": "One use, so the short name is fine, @kim."}


class ReviewAnswersTest(Review):
    """The whole way, with the real review."""

    new_client = AnsweringClient

    def run_review(self, nodes: List[Dict[str, Any]], *reports: tuple, **more: Any) -> str:
        """The orchestrator's prompt of a review on which these threads stand."""
        def listed(client, number):
            pull = {"headRefOid": client.pr["head"]["sha"], "baseRefOid": client.pr["base"]["sha"]}
            return [{**node, "pullRequest": pull} for node in nodes]
        self.lead = [[call("correctness")], *[[one] for one in reports]]
        with mock.patch.object(AnsweringClient, "list_review_threads", listed):
            self.assertTrue(self.review(**{"mentions": {"default_reply_language": "en"}, **more}))
        return self.lead_requests[0]["messages"][0]["content"]

    def test_each_reply_gets_one_answer_in_its_own_thread(self) -> None:
        nodes = [thread(22, ("kim", "User", "one use only"), **P2), thread(11, ("lee", "User", "they are sent on their own"), **P1)]
        prompt = self.run_review(nodes, report([KEEP], replies=[STANDS, AGREED]))
        self.assertIn("lee wrote: they are sent on their own", prompt)
        self.assertEqual([number for number, _ in self.client.sent], [11, 22])
        self.assertIn("**Still open.** Address rules still never reach send().", self.client.sent[0][1])
        self.assertIn("**Closed.** One use, so the short name is fine, @\u200bkim.", self.client.sent[1][1])
        self.assertIn("Answered 2/2 replies to earlier findings.", self.client.progress_bodies[-1])

    def test_open_is_not_said_on_a_report_that_does_not_hold_it(self) -> None:
        self.reviewers["correctness"] = []
        self.run_review([thread(11, "lee", **P1)], *[report([], replies=[STANDS])] * 3)
        self.assertEqual(self.client.sent, [], "the reply waits for the next review instead")
        self.assertEqual(len(self.client.posted), 1)

    def test_a_good_report_is_posted_when_the_run_ends_over_its_answers(self) -> None:
        # The model hands in a report that holds with an answer that does not, and never comes back.
        self.run_review([thread(11, "lee", **P1)], report([KEEP], replies=[{**STANDS, "verdict": "maybe"}]))
        self.assertIn("Address rules are lost on save", self.body)
        self.assertEqual((self.client.sent, self.status()), ([], "failure"))

    def test_a_lowered_finding_is_not_called_open(self) -> None:
        lowered = {**KEEP, "priority": 2, "lowered_because": "A retry sends them again.", "evidence": DROP["evidence"]}
        self.run_review([thread(11, "lee", **P1)], *[report([lowered], replies=[STANDS])] * 3)
        self.assertEqual(self.client.sent, [])

    def test_a_p1_closed_on_real_lines_stays_closed_in_the_next_review(self) -> None:
        self.reviewers["correctness"] = []

        def fixed(quote: str, side: str = "after") -> tuple:
            return report([], replies=[{"id": "R1", "verdict": "fixed", "text": "They are sent on their own now, see #12.",
                                        "evidence": [{"path": "src/rules.py", "side": side, "quote": quote}]}])
        nodes = [thread(11, "lee", **P1)]
        self.run_review(nodes, fixed("    send(mode, rules)", "before"), fixed("    nothing_like_this(rules)"),
                        fixed("    # address rules are sent on their own"))
        ((_, body),) = self.client.sent
        self.assertIn("**Fixed.** They are sent on their own now, see #\u200b12.", body)
        self.assertIn("(`src/rules.py:2`)", body)
        # What was posted, as GitHub gives it back.
        nodes[0]["comments"]["nodes"].append({"author": {"__typename": "Bot", "login": OURS}, "body": body, "url": "x", "lastEditedAt": None})
        nodes[0]["comments"]["totalCount"] += 1
        self.lead_requests.clear()
        prompt = self.run_review(nodes, report())
        self.assertIn("Address rules are lost on save (fixed)", prompt)
        self.assertEqual(self.client.sent, [], "nobody waits any more")

    def test_a_tick_after_the_report_silences_the_answer(self) -> None:
        bucket: Dict[str, Any] = {"reviewed": {}}
        create = AnsweringClient.create_review

        def ticked_meanwhile(client, *args, **kwargs):
            bucket[dismissals.KEY] = {"3": {**dismissals.new_entry(), "last": 1, "dismissed": [item(1, path=P1["path"], title=P1["title"], by="kim", at=NOW)]}}
            return create(client, *args, **kwargs)
        with mock.patch.object(AnsweringClient, "create_review", ticked_meanwhile):
            self.run_review([thread(11, "lee", **P1)], report([KEEP], replies=[STANDS]), bucket=bucket)
        self.assertEqual(self.client.sent, [])

    def test_a_model_that_forgets_them_is_asked_again(self) -> None:
        self.run_review([thread(11, "lee", **P1)], report([KEEP]), report([KEEP], replies=[STANDS]))
        self.assertEqual(len(self.client.sent), 1)

    def test_a_dismissed_finding_is_not_talked_about_in_its_thread_either(self) -> None:
        bucket = {"reviewed": {}, dismissals.KEY: {"3": {
            **dismissals.new_entry(), "dismissed": [item(1, path=P1["path"], title=P1["title"], by="kim", at=NOW)]}}}
        self.reviewers["correctness"] = []
        prompt = self.run_review([thread(11, "lee", **P1)], report(), bucket=bucket)
        for words in ("lee wrote", "Reply from lee"):  # neither to answer nor as an earlier answer
            self.assertNotIn(words, prompt)
        self.assertEqual(self.client.sent, [])

    def test_switched_off_nobody_is_answered(self) -> None:
        prompt = self.run_review([thread(11, "lee", **P1)], report([KEEP]), finding_lifecycle={"answer_replies": False})
        self.assertNotIn("Replies that wait for your answer", prompt)
        self.assertEqual(self.client.sent, [])


class PostingTest(unittest.TestCase):
    PULL = {"headRefOid": "a" * 40, "baseRefOid": "b" * 40}

    def post(self, client: Any, *numbers: int) -> str:
        answers = [replies.Answer(one, "explained", "x") for one in waiting(*(thread(number, "kim") for number in numbers)).values()]
        client.threads = [{"pullRequest": self.PULL, **node} for node in client.threads]
        with mock.patch.object(svc, "log"):
            return svc.answer_replies(client, 3, answers, head="a" * 40, base="b" * 40, language="en", pr_author="", checklist=True)

    def test_an_answer_is_about_the_reviewed_diff_only(self) -> None:
        for moved in ({**self.PULL, "headRefOid": "c" * 40}, {**self.PULL, "baseRefOid": "c" * 40}):
            client = AnsweringClient()
            client.threads = [{**thread(1, "kim"), "pullRequest": moved}]
            self.assertEqual((self.post(client, 1), client.sent), ("Answered 0/1 replies to earlier findings.", []))

    def test_one_github_took_counts_although_its_answer_was_lost(self) -> None:
        client = AnsweringClient()
        client.threads, client.reply_error = [thread(1, "kim")], svc.ServiceError("the body timed out")
        client.reply_error.succeeded = True
        self.assertEqual(self.post(client, 1), "Answered 1/1 replies to earlier findings.")

    def test_a_rate_limit_that_comes_with_http_200_is_one(self) -> None:
        with mock.patch.object(svc.GitHubClient, "_load_token", lambda self: "token"):
            real = svc.GitHubClient("o/r")
        answer = {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}
        with mock.patch.object(real, "request", return_value=answer) as request:
            self.post_with(real, 2)
        self.assertEqual(request.call_count, 1)

    def post_with(self, client: Any, count: int) -> str:
        answers = [replies.Answer(one, "explained", "x") for one in waiting(*(thread(number, "kim") for number in range(1, count + 1))).values()]
        with mock.patch.object(svc, "log"):
            return svc.answer_replies(client, 3, answers, head="a" * 40, base="b" * 40, language="en", pr_author="", checklist=True)

    def test_a_thread_that_went_on_is_left_for_the_next_review(self) -> None:
        for now in (thread(1, "kim", ("kim", "User", "wait, one more thing")), thread(1, "kim", answer("fixed")), thread(1, "kim", resolved=True),
                    thread(1, ("kim", "User", "edited since"))):
            client = AnsweringClient()
            client.threads = [now]
            self.assertEqual((self.post(client, 1), client.sent), ("Answered 0/1 replies to earlier findings.", []))

    def test_a_failure_costs_that_answer_only_and_a_rate_limit_ends_them(self) -> None:
        limited = svc.ServiceError("API rate limit")
        limited.status_code = 429  # type: ignore[attr-defined]
        for error, asked in ((svc.ServiceError("502"), 2), (limited, 1)):
            client = AnsweringClient()
            client.threads, client.reply_error = [thread(1, "kim"), thread(2, "kim")], error
            with mock.patch.object(client, "review_thread", side_effect=client.review_thread) as read:
                self.assertEqual(self.post(client, 1, 2), "Answered 0/2 replies to earlier findings.")
            self.assertEqual(read.call_count, asked)
        self.assertEqual(self.post(AnsweringClient()), "")


if __name__ == "__main__":
    unittest.main()
