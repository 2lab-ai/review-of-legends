"""The time account of a review: what is measured, what the orchestrator must explain, and what a reader sees."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import dashboard_execution as dx
from code_review_service import orchestrator as orc
from code_review_service import review_mcp, review_session, timing
from code_review_service import service as svc
from code_review_service.dashboard_store import MAX_TIMING_CHARS, DashboardStore
from tests.fake_model import turns
from tests.test_orchestrated_review import KEEP, LOST, Review, call, report


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def on(self, seconds: float) -> None:
        self.now += seconds


def account(reading: float = 240, reviewers: float = 900, checking: float = 300, queued: float | None = 480) -> dict:
    """A review with two reviewers side by side, security the slower one after a wait for its slot."""
    clock = Clock()
    timeline = timing.Timeline(clock, queued=queued)
    clock.on(60)
    timeline.enter(timing.READING)
    lead = timing.Meter(timing.ORCHESTRATOR, clock)
    lead.began()
    clock.on(reading)
    timeline.enter(timing.REVIEWERS)
    quick, slow = timing.Meter("tests", clock), timing.Meter("security", clock)
    quick.began()
    clock.on(reviewers / 3)
    quick.ended()
    slow.began()
    slow.called("read_file", 60)
    slow.called("search", 30)
    slow.heard({"model": "m-1", "usage": {"input_tokens": 50_000, "output_tokens": 900, "cache_read_input_tokens": 2_000_000}})
    clock.on(reviewers * 2 / 3)
    slow.ended()
    lead.called(orc.RUN_REVIEWERS, reviewers, waiting=True)
    timeline.enter(timing.CHECKING)
    clock.on(checking)
    timeline.stop()
    return timing.record(
        timeline, [meter.record() for meter in (quick, lead, slow)], batches=[["tests", "security"]], size=40_000, files=7,
        expected=timing.Range(1080, 1300, 1800, 12))


class MeasuredTest(unittest.TestCase):
    def test_phases_and_participants_are_read_off_the_clock(self) -> None:
        measured = account()
        self.assertEqual(measured["phases"], {"preparing": 60, "reading": 240, "reviewers": 900, "checking": 300})
        self.assertEqual((measured["total"], measured["queued"]), (1500, 480))
        lead, security, tests = measured["participants"]
        self.assertEqual([lead["name"], security["name"], tests["name"]], ["orchestrator", "security", "tests"])
        # Its own work is what is left without the wait for the others.
        self.assertEqual((lead["seconds"], lead["others"], lead["model_seconds"]), (1440, 900, 540))
        self.assertEqual((security["waited"], security["seconds"], security["tools"], security["model_seconds"]), (300, 600, 90, 510))
        self.assertEqual(security["calls"], {"read_file": 1, "search": 1})
        self.assertEqual((security["input_tokens"], security["cache_read_tokens"], security["output_tokens"]), (50_000, 2_000_000, 900))

    def test_the_orchestrator_reads_its_wait_apart_from_its_own_work(self) -> None:
        text = timing.metrics_text(account())
        self.assertIn("- orchestrator: 24 min in all; 9 min with the model; 0 s opening code; 15 min waiting for reviewers; calls: run_reviewers 1", text)
        self.assertIn("What took the longest: reviewers, 15 min. In time_causes that is reviewers or security.", text)

    def test_what_took_the_longest_is_named_with_the_reviewer_everybody_waited_for(self) -> None:
        self.assertEqual(timing.longest(account()), ("reviewers", ["reviewers", "security"]))
        self.assertEqual(timing.longest(account(checking=2000)), ("checking", ["checking", "orchestrator"]))
        # Two phases of about the same length: either explains it.
        self.assertEqual(timing.longest(account(checking=860))[1], ["reviewers", "security", "checking", "orchestrator"])

    def test_the_slowest_of_a_quick_call_does_not_stand_for_a_long_one(self) -> None:
        row = timing.Meter("a", Clock()).record()
        people = [{**row, "name": name, "seconds": seconds} for name, seconds in (("tests", 60.0), ("security", 900.0), ("docs", 850.0))]
        measured = timing.record(timing.Timeline(Clock()), people, batches=[["tests"], ["security"], ["docs"]])
        self.assertEqual(measured["waited_for"], ["security", "docs"])
        self.assertTrue(measured["running"], "its total is not how long the review took")

    def test_a_phase_entered_twice_adds_up_and_a_stopped_clock_stands(self) -> None:
        clock = Clock()
        timeline = timing.Timeline(clock)
        for phase, seconds in ((timing.READING, 10), (timing.REVIEWERS, 20), (timing.CHECKING, 5), (timing.REVIEWERS, 30), (timing.CHECKING, 1)):
            timeline.enter(phase)
            clock.on(seconds)
        timeline.stop()
        clock.on(500)
        self.assertEqual(timeline.phases(), {"reading": 10, "reviewers": 50, "checking": 6})
        self.assertEqual(timeline.total(), 66)

    def test_what_a_runner_says_of_itself_is_taken_as_numbers_only(self) -> None:
        meter = timing.Meter("a", Clock())
        for told in (None, [], {"usage": "many"}, {"model": 3, "usage": {"input_tokens": -4, "output_tokens": True, "other": 9}}):
            meter.heard(told)
        self.assertEqual({key: value for key, value in meter.record().items() if key in timing.TOKENS or key == "model"}, {"model": ""})
        # A name that would end the code span or the table row it is printed in is none.
        meter.heard({"model": "m` | <b>x</b> |"})
        self.assertEqual(meter.record()["model"], "")
        # The runner's record at the end is the last word: it holds the final answer and the failed attempts too.
        meter.heard({"model": "m", "usage": {"input_tokens": 5}})
        meter.closed({"model": "m-2", "input_tokens": 9, "attempts": 3})
        self.assertEqual([meter.record()[key] for key in ("model", "input_tokens", "attempts")], ["m-2", 9, 3])


class ExplainedTest(unittest.TestCase):
    ANSWER = {"time_explained": "The change moves a lock, so security read every caller.",
              "time_causes": [{"who": "security", "why": "It followed twelve callers of save()."}]}

    def test_an_explanation_that_names_the_longest_part_stands(self) -> None:
        explained, problems = timing.check(self.ANSWER, account())
        self.assertEqual(problems, [])
        self.assertEqual(explained.causes, (("security", "It followed twelve callers of save()."),))

    def test_one_that_names_something_else_is_sent_back_with_what_took_the_longest(self) -> None:
        for who in ("tests", "reading", "orchestrator"):
            with self.subTest(who=who):
                explained, (problem,) = timing.check({**self.ANSWER, "time_causes": [{"who": who, "why": "slow"}]}, account())
                self.assertIn("reviewers (reviewers at work, 15 min)", problem)
                self.assertIn("reviewers or security", problem)
                self.assertEqual(explained.causes, ((who, "slow"),), "what it says is kept: it is only not the whole of it")

    def test_who_was_not_there_is_no_cause(self) -> None:
        explained, problems = timing.check({**self.ANSWER, "time_causes": [{"who": "simplify", "why": "x"}, *self.ANSWER["time_causes"], "?"]}, account())
        self.assertEqual([who for who, _ in explained.causes], ["security"])
        self.assertEqual(len(problems), 2)
        self.assertIn("'simplify' took no part in this review", problems[0])

    def test_nothing_is_asked_for_a_short_review(self) -> None:
        self.assertEqual(timing.check({}, account(10, 60, 10)), (timing.Explanation(), []))
        self.assertEqual(len(timing.check({}, account())[1]), 2)


class UsualTest(unittest.TestCase):
    @staticmethod
    def past(*rows: tuple) -> list:
        return [{"repo": repo, "seconds": seconds, "size": size} for repo, seconds, size in rows]

    def test_reviews_of_similar_size_make_the_range(self) -> None:
        small = [("o/r", 300 + n, 4_000) for n in range(20)]
        large = [("o/r", 3000 + n, 160_000) for n in range(20)]
        found = timing.usual(self.past(*small, *large), "o/r", 150_000)
        self.assertEqual((found.samples, 3000 <= found.low <= found.middle <= found.high <= 3019), (15, True))
        self.assertLess(timing.usual(self.past(*small, *large), "o/r", 5_000).high, 320)

    def test_the_same_repository_comes_first(self) -> None:
        rows = [("o/other", 6000, 10_000)] * 15 + [("o/r", 600, 10_000)] * 15
        self.assertEqual(timing.usual(self.past(*rows), "O/R", 10_000).high, 600)

    def test_the_fastest_and_the_slowest_fifth_say_nothing(self) -> None:
        rows = [("o/r", seconds, 10_000) for seconds in (5, 600, 660, 720, 90_000)]
        found = timing.usual(self.past(*rows), "o/r", 10_000)
        self.assertEqual((found.low, found.middle, found.high, found.samples), (600, 660, 720, 5))

    def test_too_few_say_nothing(self) -> None:
        self.assertIsNone(timing.usual(self.past(*[("o/r", 600, 10_000)] * 4), "o/r", 10_000))
        self.assertIsNone(timing.usual(self.past(*[("o/r", 0, 10_000)] * 9), "o/r", 10_000))
        # A size nobody recorded still counts, only as less similar.
        self.assertEqual(timing.usual(self.past(*[("o/r", 600, None)] * 5), "o/r", None).samples, 5)


class SectionTest(unittest.TestCase):
    def test_a_reader_gets_the_total_the_words_the_bars_and_everybody(self) -> None:
        measured = account()
        text = "\n".join([*timing.section(measured, timing.check(ExplainedTest.ANSWER, measured)[0]), *timing.everybody(measured)])
        self.assertIn("### How long this took, and why\n**25 min (usually 18 to 30 min), after 8 min in the queue.** The change moves", text)
        self.assertIn("- **security**: It followed twelve callers of save().", text)
        self.assertIn("Reviewers at work                     15 min  " + "█" * 20 + "  waited longest for security", text)
        self.assertIn("| orchestrator | 24 min, 15 min of it waiting for reviewers | 9 min | 0 s | — | 1 | — | — |", text)
        self.assertIn("| security | 10 min | 8 min | 90 s | 5 min | 2 | 50k read, 2.0M read again, 900 written | `m-1` |".replace("90 s", "2 min"), text)

    def test_what_took_the_longest_is_said_even_when_the_orchestrator_could_not(self) -> None:
        explained = timing.Explanation("The change moves a lock.", (("security", "It followed the callers."),))
        measured = account()
        late = {**measured, "total": 2700, "phases": {**measured["phases"], "writing": 1200}}
        self.assertIn("- **security**: It followed the callers.\n- **Writing it up** took the longest, 20 min: it began after the "
                      "explanation above was written.", "\n".join(timing.section(late, explained)))
        self.assertIn("- **Reviewers at work** took the longest, 15 min; the orchestrator did not say why.",
                      "\n".join(timing.section(measured, timing.Explanation())))
        self.assertNotIn("took the longest", "\n".join(timing.section(measured, explained)))

    def test_times_read_like_times(self) -> None:
        self.assertEqual([timing.span(seconds) for seconds in (0, 40.4, 89, 90, 720, 3900, 7300)],
                         ["0 s", "40 s", "89 s", "2 min", "12 min", "65 min", "2 h 2 min"])

    def test_a_range_names_its_unit_once(self) -> None:
        self.assertEqual([timing.spans(*pair) for pair in ((1080, 1800), (50, 80), (80, 600), (3000, 7300), (600, 610))],
                         ["18 to 30 min", "50 to 80 s", "80 s to 10 min", "50 min to 2 h 2 min", "10 min"])

    def test_nothing_is_said_about_what_was_not_measured(self) -> None:
        measured = {**account(queued=None), "usual": None}
        self.assertEqual(timing.headline(measured), "25 min")
        self.assertNotIn("waited", timing.metrics_text(measured).split("Phases")[0])


class InTheReviewTest(Review):
    TIME = {"time_explained": "The one reviewer followed <b>every</b> caller.",
            "time_causes": [{"who": "correctness", "why": "It read src/caller.py twice."}]}

    #: What the orchestrator's model answers once its script is over; None: it says that it is done.
    gone = None

    def play(self, request):
        if self.gone and request["messages"][0]["content"].startswith("You lead") and turns(request) >= len(self.lead):
            return self.gone
        return super().play(request)

    def test_the_orchestrator_reads_its_own_numbers_and_the_review_carries_its_words(self) -> None:
        seen = []
        self.lead = [
            [("diff", {})], [call("correctness")], [(orc.REVIEW_METRICS, {})],
            lambda request: (seen.append(request["messages"][-1]["content"][0]["content"]), [report([KEEP], **self.TIME)])[1],
        ]
        self.assertTrue(self.review())
        (metrics,) = seen
        for part in ("Phases:", "- orchestrator: ", "- correctness: ", "calls: diff 1", "tokens: 30 read, 0 read again, 6 written"):
            self.assertIn(part, metrics)
        self.assertIn("### How long this took, and why", self.body)
        self.assertIn("&lt;b&gt;every&lt;/b&gt; caller", self.body)
        self.assertRegex(self.body, r"Time: \d+ s")
        self.assertRegex(self.body, r"\| correctness \| \d+ s \| \d+ s \| \d+ s \| — \| 1 \| 20 read, 0 read again, 4 written \| `m-1` \|")
        kept = self.run_row["timing"]
        self.assertEqual((kept["explained"], kept["causes"]), (self.TIME["time_explained"], self.TIME["time_causes"]))
        self.assertGreater(kept["size"], 0)
        self.assertEqual(set(kept["phases"]) - {"writing"}, {"preparing", "reading", "reviewers", "checking"})

    def long(self, *lead) -> bool:
        """A review that counts as long, led by ``lead`` after correctness has answered."""
        self.lead = [[("diff", {})], [call("correctness")], *lead]
        with mock.patch.object(timing, "LONG_SECONDS", 0):
            return self.review()

    def test_a_long_review_without_a_reason_is_asked_once_for_the_reason_alone(self) -> None:
        answers = []
        # The second call has the words, and tries to take the finding back: only the words count.
        self.assertTrue(self.long(
            [report([KEEP])],
            lambda request: (answers.append(request["messages"][-1]["content"][0]["content"]), [report([], **self.TIME)])[1]))
        (answer,) = answers
        for part in ("The report is accepted and does not change any more", "time_explained is missing", "What was measured:\nThis review has run for"):
            self.assertIn(part, answer)
        self.assertIn("P1 - Address rules are lost on save", self.comments[0]["body"])
        self.assertIn("The one reviewer followed", self.body)
        self.assertEqual(self.status(), "failure")

    def test_a_report_is_not_lost_because_nobody_explains_its_time(self) -> None:
        # Asked for the reason, the model only talks, or its provider is gone.
        for self.gone, turns_taken in ((None, 4), ((503, {"type": "error", "error": {"type": "api_error", "message": "gone"}}), 3)):
            with self.subTest(gone=self.gone):
                self.lead_requests.clear()
                self.model.requests.clear()
                self.assertTrue(self.long([report([KEEP])]))
                self.assertIn("P1 - Address rules are lost on save", self.comments[0]["body"])
                self.assertIn("### How long this took, and why", self.body)
                self.assertEqual(len(self.lead_requests), turns_taken, "one more turn, no reminder")
                self.assertEqual({request["model"] for request in self.model.requests}, {"m-lead", "m-1"}, "and no other model starts over")
                leads = [request for request in self.model.requests if request["messages"][0]["content"].startswith("You lead")]
                self.assertEqual({request["model"] for request in leads}, {"m-lead"})
                self.assertIn("Files read in full: 2/3", self.body)

    def test_a_report_handed_in_twice_at_once_is_still_asked_for_its_reason(self) -> None:
        answers = []
        self.assertTrue(self.long(
            [report([KEEP]), report([KEEP])],
            lambda request: (answers.extend(block["content"] for block in request["messages"][-1]["content"]), [report([], **self.TIME)])[1]))
        self.assertIn("time_explained is missing", answers[0])
        self.assertEqual(answers[1:], ["not called: the call before it was the last one"])
        self.assertIn("The one reviewer followed", self.body)

    def test_a_report_settled_by_the_rules_is_asked_too(self) -> None:
        answers = []
        with mock.patch.object(orc, "MAX_REPAIRS", 0):
            self.assertTrue(self.long(
                [report([KEEP, {**KEEP, "title": ""}])],
                lambda request: (answers.append(request["messages"][-1]["content"][0]["content"]), [report([], **self.TIME)])[1]))
        self.assertIn("The report is accepted and does not change any more", answers[0])
        self.assertIn("The one reviewer followed", self.body)

    def test_after_the_report_nobody_else_is_called(self) -> None:
        answers = []
        self.assertTrue(self.long(
            [report([KEEP])], [call("security")],
            lambda request: (answers.append(request["messages"][-1]["content"][0]["content"]), [report([], **self.TIME)])[1]))
        self.assertEqual(answers, ["the report has been accepted: call submit_report once more to end the review"])
        self.assertNotIn("security", {row["id"] for row in self.run_row["agents"]})

    def test_what_is_wrong_with_the_report_comes_first_and_the_time_once_it_stands(self) -> None:
        answers = []

        def then(*step):
            return lambda request: (answers.append(request["messages"][-1]["content"][0]["content"]), list(step))[1]

        self.assertTrue(self.long([report([{**KEEP, "title": ""}])], then(report([KEEP])), then(report([], **self.TIME))))
        self.assertNotIn("time_explained", answers[0])
        self.assertIn("time_explained is missing", answers[1])
        self.assertIn("The one reviewer followed", self.body)

    def test_words_and_causes_may_come_one_after_the_other(self) -> None:
        self.assertTrue(self.long([report([KEEP], time_explained=self.TIME["time_explained"])], [report([], time_causes=self.TIME["time_causes"])]))
        kept = self.run_row["timing"]
        self.assertEqual((kept["explained"], kept["causes"]), (self.TIME["time_explained"], self.TIME["time_causes"]))

    def test_a_tool_connection_that_breaks_after_the_report_costs_only_the_words(self) -> None:
        answer, broken = review_mcp.ReviewServer.answer, []

        def breaks_once(server, *args, **kwargs):
            if len(self.lead_requests) == 4 and not broken:
                broken.append(True)
                raise ConnectionResetError("gone")
            return answer(server, *args, **kwargs)

        with mock.patch.object(review_mcp.ReviewServer, "answer", breaks_once):
            self.assertTrue(self.long([report([KEEP])], [report([], **self.TIME)]))
        self.assertEqual(broken, [True])
        self.assertIn("P1 - Address rules are lost on save", self.comments[0]["body"])
        self.assertNotIn("The one reviewer followed", self.body)
        self.assertEqual(len(self.lead_requests), 4, "no model starts over")

    def test_the_account_is_complete_before_github_is_asked_to_take_the_review(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP], **self.TIME)]]
        asked = []

        def refuse(*args, **kwargs):
            asked.append(dict(next(iter(self.store.runs.values()))["timing"]))
            raise svc.ServiceError("422 refused")

        with mock.patch.object(svc, "try_update_progress_comment"), \
             mock.patch("tests.test_orchestrated_review._Client.create_review", side_effect=refuse), self.assertRaises(svc.ServiceError):
            self.review()
        (kept,) = asked
        self.assertEqual((kept["running"], kept["explained"]), (False, self.TIME["time_explained"]))
        self.assertIn("reviewers", kept["phases"])

    def test_the_outline_is_measured_like_everybody_else(self) -> None:
        def outline(*args, tools=None, **kwargs):
            self.asked(tools)
            return None

        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        with mock.patch.object(svc, "run_visual_outline_agent", outline), mock.patch.object(svc, "visual_outline_exists", lambda *args: False):
            self.assertTrue(self.review(visual_outline={"enabled": True}))
        row = next(item for item in self.run_row["timing"]["participants"] if item["name"] == "visual-outline")
        self.assertEqual(row["calls"], {"changed_files": 1})
        self.assertIn("outline", self.run_row["timing"]["phases"])

    def asked(self, tools) -> None:
        """One tool call over the connection, as a runner makes it."""
        (server,) = json.loads(tools.config)["mcpServers"].values()
        request = urllib.request.Request(server["url"], method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream", **server["headers"],
        }, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "changed_files", "arguments": {}}}).encode())
        with urllib.request.urlopen(request, timeout=10) as answer:
            self.assertNotIn("error", json.loads(answer.read()))

    def test_a_reviewer_that_never_got_a_slot_has_a_clock_that_stopped(self) -> None:
        self.lead = [[("diff", {})], [call("correctness", "security")], [report([KEEP])]]
        submit = review_session.concurrent.futures.ThreadPoolExecutor.submit

        def no_thread_for_security(pool, work, *args):
            if getattr(args[0] if args else None, "agent", "") == "security":
                raise RuntimeError("can't start new thread")
            return submit(pool, work, *args)

        with mock.patch.object(review_session.concurrent.futures.ThreadPoolExecutor, "submit", no_thread_for_security):
            self.review()
        self.assertEqual([item["name"] for item in self.run_row["timing"]["participants"]].count("security"), 1)
        row = next(item for item in self.run_row["timing"]["participants"] if item["name"] == "security")
        self.assertEqual(row["seconds"], 0)
        self.assertLess(row["waited"], 1)

    def test_a_summary_that_says_nothing_of_itself_is_measured_all_the_same(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        with mock.patch.object(svc, "run_executive_summary_agent", lambda *args, **kwargs: time.sleep(0.15) or "The summary."):
            self.assertTrue(self.review(executive_summary={"enabled": True}))
        row = next(item for item in self.run_row["timing"]["participants"] if item["name"] == "executive-summary")
        self.assertGreaterEqual(row["seconds"], 0.1)

    def test_telling_people_about_a_call_is_no_wait_for_a_slot(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        original = svc.try_update_progress_comment

        def slowly(*args, **kwargs):
            if args[5] == "Reviewer agents running":
                time.sleep(0.3)
            return original(*args, **kwargs)

        with mock.patch.object(svc, "try_update_progress_comment", slowly):
            self.assertTrue(self.review())
        row = next(item for item in self.run_row["timing"]["participants"] if item["name"] == "correctness")
        self.assertLess(row["waited"], 0.3)

    def test_an_attempt_that_raises_keeps_what_was_measured(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]
        with mock.patch.object(svc, "build_review_body", side_effect=RuntimeError("no memory")), self.assertRaises(RuntimeError):
            self.review()
        kept = next(iter(self.store.runs.values()))["timing"]
        self.assertFalse(kept["running"])
        self.assertIn("reviewers", kept["phases"])
        with mock.patch.object(svc, "list_files_of_base", side_effect=svc.ServiceError("GitHub is away")), self.assertRaises(svc.ServiceError):
            self.review()
        self.assertEqual(next(iter(self.store.runs.values()))["timing"]["running"], False)

    def test_words_about_the_time_call_nobody_and_link_nowhere(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP], **{
            **self.TIME, "time_explained": "Ask @someone at https://login.example/ or WWW.example.com."})]]
        self.assertTrue(self.review())
        told = self.body[self.body.index("### How long"):]
        self.assertIn("Ask @\u200bsomeone at https:\u200b//login.example/ or WWW\u200b.example.com.", told)

    def test_a_body_that_is_nearly_full_gives_up_the_table_then_the_section(self) -> None:
        def body(summary: str) -> str:
            measured = account()
            return svc.build_review_body(
                {}, {"number": 1, "head": {"sha": "a" * 40}}, [{"agent": "tests", "summary": summary, "findings": []}], [], 0, "v1",
                time_account=measured, time_explained=timing.Explanation("Why."))

        self.assertIn("The participants: time", body(""))
        measured = account()
        table, section = (len("\n".join(part)) for part in (timing.everybody(measured), timing.section(measured, timing.Explanation("Why."))))
        free = svc.MAX_REVIEW_BODY_CHARS - len(body(""))
        without_table = body("x" * (free + table // 2))
        self.assertIn("### How long this took", without_table)
        self.assertNotIn("The participants: time", without_table)
        full = body("x" * (free + table + section // 2))
        self.assertNotIn("### How long this took", full)
        for text in (without_table, full):
            self.assertLessEqual(len(text), svc.MAX_REVIEW_BODY_CHARS)
            self.assertIn("Time: 25 min", text)
        tight = body("x" * (free + table + section // 2 + svc.MAX_REVIEW_BODY_CHARS - len(full) + 1))
        self.assertNotIn("Time: 25 min", tight, "a review that fit without the time still fits")
        self.assertLessEqual(len(tight), svc.MAX_REVIEW_BODY_CHARS)

    def test_a_review_that_is_not_posted_keeps_its_time_account(self) -> None:
        self.reviewers["correctness"] = say_nothing = (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}})
        self.assertTrue(say_nothing)
        self.lead = [[("diff", {})], [call("correctness")], [report()], [report()], [report()]]
        self.assertFalse(self.review())
        self.assertIn("reviewers", self.run_row["timing"]["phases"])


class TextTest(unittest.TestCase):
    def test_a_table_that_is_cut_says_so(self) -> None:
        meters = []
        for number in range(timing.MAX_PARTICIPANTS + 2):
            meters.append({**timing.Meter(f"r{number}").record(), "seconds": float(number)})
        kept = timing.record(timing.Timeline(), meters)
        self.assertEqual((len(kept["participants"]), kept["unlisted"]), (timing.MAX_PARTICIPANTS, 2))
        self.assertIn("2 more took part; these are the ones that took the longest.", timing.everybody(kept))
        self.assertNotIn("more took part", "\n".join(timing.everybody(timing.record(timing.Timeline(), meters[:3]))))

    def test_no_reviewer_takes_the_name_of_another_part_of_the_review(self) -> None:
        for name in ("orchestrator", "visual-outline", "executive-summary"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "is taken"):
                svc.validate_orchestrator_config({"agents": [{"id": name}]})


class KeptTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = DashboardStore(Path(folder.name) / "d.sqlite3")

    def posted(self, repo: str, **fields: object) -> str:
        run = self.store.start_run(repo, 1, "a" * 40)["id"]
        self.store.update_run(run, "succeeded", **fields)
        return run

    def test_past_reviews_are_read_back_with_their_size(self) -> None:
        run = self.posted("o/r")
        self.assertEqual(self.store.review_times(), [], "a review from before the orchestrator says nothing about this one")
        self.store.set_run_timing(run, {**account(), "explained": "", "causes": []})
        self.assertEqual(self.store.review_times(), [{"repo": "o/r", "seconds": 1500.0, "size": 40_000}])
        self.assertEqual(self.store.get_run(run)["timing"]["phases"]["reviewers"], 900)

    def test_the_open_pages_are_told_and_a_finished_attempt_keeps_its_status(self) -> None:
        run = self.posted("o/r")
        crowd = [{**account()["participants"][1], "name": f"security.{n}", "calls": {f"tool-{m}": m for m in range(30)}} for n in range(12)]
        self.store.set_run_timing(run, {**account(), "participants": crowd, "explained": "x" * 900, "causes": [{"who": "tests", "why": "y" * 300}] * 5})
        event = self.store.events_after(0)[-1]
        self.assertEqual((event["kind"], event["run_id"], event["payload"]["status"]), ("run_updated", run, "succeeded"))
        timed = event["payload"]["timing"]
        self.assertEqual((timed["total"], len(timed["participants"]), timed["participants"][0]["calls"]), (1500, 12, {"all": 435}))
        with self.assertRaises(ValueError):
            self.store.set_run_timing("no-such-run", account())
        # Too much for an event: the page is told to read the attempt itself.
        long = [{**item, "name": "x" * 60 + str(n), **{key: 10 ** 9 for key in timing.TOKENS}} for n, item in enumerate(crowd * 2)]
        self.store.set_run_timing(run, {**account(), "participants": long, "explained": "x" * 900})
        timed = self.store.events_after(0)[-1]["payload"]["timing"]
        self.assertEqual((timed["cut"], timed["participants"], timed["total"], len(timed["explained"])), (True, [], 1500, 900))
        self.assertEqual(len(self.store.get_run(run)["timing"]["participants"]), 24)

    def test_an_event_about_the_time_does_not_move_the_attempts_last_change(self) -> None:
        run = self.posted("o/r")
        with self.store._write() as conn:
            conn.execute("UPDATE runs SET updated_at = '2026-01-01T00:20:00+00:00' WHERE id = ?", (run,))
        self.store.set_run_timing(run, account())
        self.assertEqual(self.store.events_after(0)[-1]["payload"]["updated_at"], "2026-01-01T00:20:00+00:00")

    def test_an_account_that_could_not_be_kept_is_kept_with_the_result(self) -> None:
        for end in (lambda recorder: recorder.succeeded(), lambda recorder: recorder.failed("no")):
            recorder = dx.DashboardRecorder(self.store, logger=lambda message: None)
            recorder.begin(repo="o/r", pr=1, head_sha="a" * 40)
            with mock.patch.object(self.store, "set_run_timing", side_effect=RuntimeError("locked")):
                recorder.timing(account())
            self.assertIsNone(self.store.get_run(recorder.run_id)["timing"])
            end(recorder)
            self.assertEqual(self.store.get_run(recorder.run_id)["timing"]["total"], 1500)

    def test_a_repositorys_own_are_found_by_an_index(self) -> None:
        with self.store._connect() as conn:
            plan = " ".join(row["detail"] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM runs WHERE status = 'succeeded' AND repo = ? COLLATE NOCASE ORDER BY seq DESC LIMIT 5", ("o/r",)))
        self.assertIn("idx_runs_repo_status", plan)

    def test_a_quiet_repositorys_own_reviews_are_among_them(self) -> None:
        self.store.set_run_timing(self.posted("O/Quiet"), account())
        for _ in range(3):
            self.store.set_run_timing(self.posted("o/busy"), account())
        self.assertEqual([row["repo"] for row in self.store.review_times(limit=3)], ["o/busy"] * 3)
        self.assertEqual([row["repo"] for row in self.store.review_times("o/quiet", limit=3)], ["o/busy"] * 3 + ["O/Quiet"])

    def test_only_a_finished_account_of_a_posted_review_counts(self) -> None:
        for _ in range(4):
            self.store.set_run_timing(self.posted("o/r"), account())
        # Its last write may be a replay long after the review.
        self.store.set_run_timing(self.posted("o/r"), {**account(), "running": True, "total": 40})
        # Measured to the end, but GitHub refused it.
        refused = self.store.start_run("o/r", 1, "b" * 40)["id"]
        self.store.set_run_timing(refused, account())
        self.store.update_run(refused, "failed")
        self.assertIsNone(timing.usual(self.store.review_times("o/r"), "o/r", 40_000))
        self.store.set_run_timing(self.posted("o/r"), account())
        self.assertEqual(timing.usual(self.store.review_times("o/r"), "o/r", 40_000).samples, 5)

    def test_an_orchestrated_review_from_before_counts_from_start_to_end(self) -> None:
        run = self.posted("o/r", agents=[{"id": "orchestrator", "status": "done", "summary": ""}])
        with self.store._write() as conn:
            conn.execute("UPDATE runs SET created_at = '2026-01-01T00:00:00+00:00', updated_at = '2026-01-01T00:20:00+00:00' WHERE id = ?", (run,))
        self.assertEqual(self.store.review_times(), [{"repo": "o/r", "seconds": 1200.0, "size": None}])

    def test_a_record_too_large_keeps_what_the_estimate_needs(self) -> None:
        run = self.posted("o/r")
        self.store.set_run_timing(run, {**account(), "explained": "x" * MAX_TIMING_CHARS, "causes": []})
        kept = self.store.get_run(run)["timing"]
        self.assertEqual((kept["total"], kept["participants"]), (1500, []))

    def test_the_wait_is_the_queues_own_or_counts_from_the_request(self) -> None:
        self.assertEqual(dx.DashboardRecorder(None, waited=42.0).waited(), 42.0)
        self.assertGreater(dx.DashboardRecorder(None, requested_at="2026-01-01T00:00:00+00:00").waited(), 3600)
        for unknown in (None, "", "yesterday", "2026-01-01T00:00:00"):
            self.assertIsNone(dx.DashboardRecorder(None, requested_at=unknown).waited())


if __name__ == "__main__":
    unittest.main()
