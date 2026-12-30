"""The time account of a review: what is measured, what the orchestrator must explain, and what a reader sees."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import dashboard_execution as dx
from code_review_service import orchestrator as orc
from code_review_service import timing
from code_review_service.dashboard_store import MAX_TIMING_CHARS, DashboardStore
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

    def test_what_took_the_longest_is_named_with_the_reviewer_everybody_waited_for(self) -> None:
        self.assertEqual(timing.longest(account()), ("reviewers", ["reviewers", "security"]))
        self.assertEqual(timing.longest(account(checking=2000)), ("checking", ["checking", "orchestrator"]))
        # Two phases of about the same length: either explains it.
        self.assertEqual(timing.longest(account(checking=860))[1], ["reviewers", "security", "checking", "orchestrator"])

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
        # The runner's record at the end is the last word: it holds the final answer and the failed attempts too.
        meter.heard({"model": "m", "usage": {"input_tokens": 5}})
        meter.closed({"model": "m-2", "input_tokens": 9, "attempts": 3})
        self.assertEqual([meter.record()[key] for key in ("model", "input_tokens", "attempts")], ["m-2", 9, 3])

    def test_a_run_without_a_meter_is_read_from_its_runners_record(self) -> None:
        row = timing.of_run("executive-summary", {"elapsed_seconds": 42.04, "output_tokens": 700, "model": "m"})
        self.assertEqual((row["name"], row["seconds"], row["output_tokens"]), ("executive-summary", 42.0, 700))
        for nothing in ({}, None, {"elapsed_seconds": True}, {"elapsed_seconds": -1}):
            self.assertIsNone(timing.of_run("x", nothing))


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
        rows = [("o/r", 600, 10_000)] * 15 + [("o/other", 6000, 10_000)] * 15
        self.assertEqual(timing.usual(self.past(*rows), "O/R", 10_000).high, 600)

    def test_too_few_say_nothing(self) -> None:
        self.assertIsNone(timing.usual(self.past(*[("o/r", 600, 10_000)] * 4), "o/r", 10_000))
        self.assertIsNone(timing.usual(self.past(*[("o/r", 0, 10_000)] * 9), "o/r", 10_000))
        # A size nobody recorded still counts, only as less similar.
        self.assertEqual(timing.usual(self.past(*[("o/r", 600, None)] * 5), "o/r", None).samples, 5)


class SectionTest(unittest.TestCase):
    def test_a_reader_gets_the_total_the_words_the_bars_and_everybody(self) -> None:
        measured = account()
        text = "\n".join(timing.section(measured, timing.check(ExplainedTest.ANSWER, measured)[0]))
        self.assertIn("### How long this took, and why\n**25 min (usually 18 to 30 min), after 8 min in the queue.** The change moves", text)
        self.assertIn("- **security**: It followed twelve callers of save().", text)
        self.assertIn("Reviewers at work                     15 min  " + "█" * 20 + "  waited longest for security", text)
        self.assertIn("| orchestrator | 24 min, 15 min of it waiting for reviewers | 9 min | 0 s | — | 1 | — | — |", text)
        self.assertIn("| security | 10 min | 8 min | 90 s | 5 min | 2 | 50k read, 2.0M read again, 900 written | `m-1` |".replace("90 s", "2 min"), text)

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

    def test_the_orchestrator_reads_its_own_numbers_and_the_review_carries_its_words(self) -> None:
        seen = []
        self.lead = [
            [("diff", {})], [call("correctness")], [(orc.REVIEW_METRICS, {})],
            lambda request: (seen.append(request["messages"][-1]["content"][0]["content"]), [report([KEEP], **self.TIME)])[1],
        ]
        self.assertTrue(self.review())
        (metrics,) = seen
        for part in ("Phases:", "- orchestrator: ", "waiting for reviewers", "- correctness: ", "calls: diff 1", "tokens: 30 read, 0 read again, 6 written"):
            self.assertIn(part, metrics)
        self.assertIn("### How long this took, and why", self.body)
        self.assertIn("&lt;b&gt;every&lt;/b&gt; caller", self.body)
        self.assertRegex(self.body, r"Time: \d+ s")
        self.assertRegex(self.body, r"\| correctness \| \d+ s \| \d+ s \| \d+ s \| — \| 1 \| 20 read, 0 read again, 4 written \| `m-1` \|")
        kept = self.run_row["timing"]
        self.assertEqual((kept["explained"], kept["causes"]), (self.TIME["time_explained"], self.TIME["time_causes"]))
        self.assertGreater(kept["size"], 0)
        self.assertEqual(set(kept["phases"]) - {"writing"}, {"preparing", "reading", "reviewers", "checking"})

    def test_a_long_review_without_a_reason_is_asked_once_and_posted_all_the_same(self) -> None:
        answers = []
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])],
                     lambda request: (answers.append(request["messages"][-1]["content"][0]["content"]), [report([KEEP])])[1]]
        with mock.patch.object(timing, "LONG_SECONDS", 0):
            self.assertTrue(self.review())
        self.assertEqual(len(answers), 1)
        self.assertIn("time_explained is missing", answers[0])
        self.assertIn("What was measured:\nThis review has run for", answers[0])
        self.assertIn("### How long this took, and why", self.body)

    def test_a_review_that_is_not_posted_keeps_its_time_account(self) -> None:
        self.reviewers["correctness"] = say_nothing = (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}})
        self.assertTrue(say_nothing)
        self.lead = [[("diff", {})], [call("correctness")], [report()], [report()], [report()]]
        self.assertFalse(self.review())
        self.assertIn("reviewers", self.run_row["timing"]["phases"])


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
