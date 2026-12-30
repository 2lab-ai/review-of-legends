"""When a review started, when it will be done, and the place in the queue: what a pull request says about it."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import orchestrator as orc
from code_review_service import service as svc
from code_review_service import timing
from tests.test_dashboard_integration import FakeStore
from tests.test_orchestrated_review import KEEP, Review, call, report
from tests.test_progress_comment import _FakeClient, _make_config
from tests.test_scheduler import OPENED_TS, REPO, SchedulerTestCase, pr, wait_for

SEOUL = timing.zone("Asia/Seoul")
START = dt.datetime(2026, 12, 30, 10, 2, tzinfo=dt.timezone.utc)
USUAL = timing.Range(1080, 1300, 1800, 12)


def after(minutes: float) -> dt.datetime:
    return START + dt.timedelta(minutes=minutes)


class ScheduleTextTest(unittest.TestCase):
    def test_a_running_review_says_when_it_started_and_when_it_will_be_done(self) -> None:
        self.assertEqual(timing.schedule_lines("en", START, USUAL, after(5), SEOUL), [
            "**Started** 12-30 19:02 KST · **Expected to finish** 19:20 to 19:32 KST", "",
            "Based on how long the last 12 reviews of a similar size took (18 to 30 min)."])
        self.assertIn("**시작** 12-30 19:02 KST · **예상 완료** 19:20 ~ 19:32 KST", timing.schedule_lines("ko", START, USUAL, after(5), SEOUL))

    def test_korean_text_has_korean_durations(self) -> None:
        self.assertIn("(18~30분)", timing.schedule_lines("ko", START, USUAL, after(5), SEOUL)[-1])
        self.assertIn("security (14분째)", timing.schedule_lines("ko", START, USUAL, after(31), SEOUL, working=[("security", 840)])[-1])
        self.assertIn("29분 걸렸습니다", timing.schedule_lines("ko", START, USUAL, after(29), SEOUL, finished=True)[0])
        self.assertEqual([timing.spans(*pair, "ko") for pair in ((50, 80), (80, 600), (3000, 7300))], ["50~80초", "80초~10분", "50분~2시간 2분"])

    def test_one_past_the_usual_time_says_so_and_who_is_still_at_work(self) -> None:
        lines = timing.schedule_lines("en", START, USUAL, after(31), SEOUL, working=[("security", 840)])
        self.assertEqual(lines[-1], "This is taking longer than usual. At work now: security (for 14 min).")
        self.assertEqual(timing.schedule_lines("en", START, USUAL, after(31), SEOUL)[-1], "This is taking longer than usual.")

    def test_a_finished_one_says_how_long_it_took_and_nothing_expected(self) -> None:
        self.assertEqual(timing.schedule_lines("en", START, USUAL, after(29), SEOUL, finished=True),
                         ["**Started** 12-30 19:02 KST · **Finished** 19:31 KST · took 29 min"])

    def test_without_past_reviews_it_does_not_pretend_to_know(self) -> None:
        self.assertIn("cannot be said yet", timing.schedule_lines("en", START, None, after(5), SEOUL)[-1])

    def test_a_range_over_midnight_or_a_clock_change_names_both_ends(self) -> None:
        def period(start: dt.datetime, zone: str) -> str:
            return timing.period(start, start + dt.timedelta(minutes=30), timing.zone(zone))

        self.assertEqual(period(dt.datetime(2026, 12, 30, 14, 45, tzinfo=dt.timezone.utc), "Asia/Seoul"), "12-30 23:45 to 12-31 00:15 KST")
        # 01:45 comes twice that night.
        self.assertEqual(period(dt.datetime(2026, 11, 1, 5, 45, tzinfo=dt.timezone.utc), "America/New_York"), "01:45 EDT to 01:15 EST")
        late = timing.schedule_lines("en", START, USUAL, after(60 * 6), SEOUL, finished=True)
        self.assertIn("**Finished** 12-31 01:02 KST", late[0])

    def test_the_default_zone_needs_no_time_zone_database(self) -> None:
        with mock.patch.object(timing, "ZoneInfo", side_effect=KeyError("no tzdata")):
            self.assertTrue(timing.is_zone("UTC"))
            self.assertFalse(timing.is_zone("Asia/Seoul"))

    def test_an_unknown_time_zone_is_utc(self) -> None:
        for name in (None, "", "Mars/Base", 9, "../../etc/passwd"):
            self.assertEqual(timing.clock(START, timing.zone(name)), "10:02 UTC")

    def test_the_config_refuses_a_zone_nobody_knows(self) -> None:
        shipped = json.loads((ROOT / "config" / "reviewer.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "reviewer.json"
            for name, fine in (("UTC", True), ("Asia/Seoul", True), ("", True), ("Seoul", False), (9, False)):
                path.write_text(json.dumps({**shipped, "display_time_zone": name}), encoding="utf-8")
                with self.subTest(name=name):
                    if fine:
                        svc.load_config(path)
                    else:
                        with self.assertRaisesRegex(svc.ServiceError, "display_time_zone"):
                            svc.load_config(path)

    def test_the_place_in_the_queue(self) -> None:
        self.assertEqual(timing.queue_lines("en", START, 2, 3, after(8), SEOUL)[0],
                         "**Queued** · 2 ahead of this one · 3 under review now · **Expected to start** about 19:10 KST")
        lines = timing.queue_lines("en", START, 0, 1, None, SEOUL)
        self.assertEqual(lines, ["**Queued** · this one is next · 1 under review now", "",
                                 "As of 19:02 KST. Once the review starts, this comment shows its progress."])
        self.assertEqual([timing.next_five(after(minutes)).minute for minutes in (0, 3, 3.01, 58)], [5, 5, 10, 0])


class StartsTest(unittest.TestCase):
    def starts(self, running: list, waiting: list, slots: int = 3, update_slots: int = 2) -> list:
        return timing.starts(running, waiting, slots=slots, update_slots=update_slots, each=1000)

    def test_those_who_wait_take_the_slots_as_they_come_free(self) -> None:
        self.assertEqual(self.starts([(300, False), (100, False), (200, False)], [False] * 4), [100, 200, 300, 1100])

    def test_an_update_waits_for_an_update_slot_and_lets_first_reviews_pass(self) -> None:
        self.assertEqual(self.starts([(500, True), (700, True)], [True, False]), [500, 0])

    def test_no_slot_at_all_is_never(self) -> None:
        self.assertEqual(self.starts([], [False], slots=0), [float("inf")])


class QueueNotesTest(SchedulerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notes: list = []
        self.refuse: dict = {}  # PR -> status its comment is refused with
        self.before: dict = {}  # PR -> what happens while its comments are read
        client = self.listing.client

        def with_comments(repo: str):
            made = client(repo)

            def upsert(number: int, marker: str, body: str, unless) -> None:
                self.assertEqual(marker, svc.PROGRESS_MARKER)
                self.before.get(number, lambda: None)()
                if number in self.refuse:
                    refusal = svc.ServiceError("refused")
                    refusal.status_code = self.refuse[number]
                    raise refusal
                if not unless():
                    self.notes.append((number, body))

            made.upsert_issue_comment = upsert
            return made

        self.listing.client = with_comments
        self.addCleanup(svc.RUNNING.done, REPO, 1)
        self.addCleanup(svc.RUNNING.done, REPO, 9)

    def waiting(self, *numbers: int, **config) -> None:
        """PRs 1 and 9 are under review and fill both slots; ``numbers`` wait behind them, for a minute already."""
        self.scheduler = self.started(self.make(hard_cap=2, update_cap=1, monotonic=lambda: self.now, **config))
        self.listing.prs[REPO] = [pr(1, "1" * 40), pr(9, "9" * 40)]
        self.scheduler.tick()
        self.assertTrue(wait_for(lambda: sorted(self.jobs.numbers()) == [1, 9]))
        self.listing.prs[REPO] += [pr(number, "%040d" % number) for number in numbers]
        self.scheduler.tick()
        self.assertEqual(self.told(), [], "one that starts within a minute gets no such comment")
        self.now += 60

    def told(self, tick: bool = False) -> list:
        """The PRs told so far, once the thread that tells them is done."""
        if tick:
            self.scheduler.tick()
        self.assertTrue(wait_for(lambda: not self.scheduler._noting))
        return [number for number, _ in self.notes]

    def test_a_commit_that_waits_is_told_its_place_once(self) -> None:
        self.waiting(2, 3)
        self.assertEqual(self.told(tick=True), [2, 3])
        self.assertIn("다음 차례입니다", self.notes[0][1])
        self.assertIn("앞에 1건이 기다리고 있습니다 · 지금 2건을 리뷰하고 있습니다", self.notes[1][1])
        self.assertNotIn("예상 시작", self.notes[1][1], "nobody knows how long the running one takes")
        self.listing.prs[REPO] = [item for item in self.listing.prs[REPO] if item["number"] != 2]
        self.now += 1000
        self.assertEqual(self.told(tick=True), [2, 3], "the queue moved: the comment says of when it is")
        self.listing.prs[REPO][-1] = pr(3, "3" * 40)
        self.scheduler.tick()
        self.now += 60
        self.assertEqual(self.told(tick=True), [2, 3, 3], "a new commit waits anew")

    def test_the_expected_start_follows_from_the_reviews_under_way(self) -> None:
        store = mock.Mock(review_times=lambda repo="": [{"repo": REPO, "seconds": 1200, "size": None}] * 6)
        self.waiting(2, 3, display_time_zone="Asia/Seoul", mentions={"default_reply_language": "en"})
        self.scheduler.store = store
        svc.RUNNING.expect(REPO, 1, self.now + 540)
        svc.RUNNING.expect(REPO, 9, self.now + 9000)
        with mock.patch.object(self.scheduler, "_poll_all_mentions", lambda *args: False):
            self.told(tick=True)
        # Now 19:11; the slot of PR 1 is free in 9 minutes, and again 20 minutes later.
        self.assertEqual(dt.datetime.fromtimestamp(OPENED_TS + 75, SEOUL).strftime("%H:%M"), "19:11")
        self.assertIn("**Expected to start** about 19:25 KST", self.notes[0][1])
        self.assertIn("As of 19:11 KST.", self.notes[0][1])
        self.assertIn("**Expected to start** about 19:45 KST", self.notes[1][1])

    def test_nothing_waits_for_a_comment_and_a_late_one_is_not_written(self) -> None:
        self.waiting(2, 3)
        reading, go_on = threading.Event(), threading.Event()
        self.before[2] = lambda: (reading.set(), go_on.wait(10))
        self.addCleanup(go_on.set)
        self.scheduler.tick()
        self.assertTrue(reading.wait(5))
        self.scheduler.tick()  # the watcher goes on, and so does the queue
        self.jobs.release(1)
        self.assertTrue(wait_for(lambda: 2 in self.jobs.numbers()))
        go_on.set()
        self.assertEqual(self.told(), [3], "PR 2 is under review: its comment is the review's now")

    def test_a_refusal_is_no_reason_not_to_review_and_does_not_keep_the_others_from_theirs(self) -> None:
        self.waiting(2, 3)
        self.refuse[2] = 403
        self.assertEqual(self.told(tick=True), [3])
        self.assertEqual(self.told(tick=True), [3])
        self.assertEqual(sum("writing its place in the queue failed" in line for line in self.logged), 1)
        self.jobs.release(1)
        self.assertTrue(wait_for(lambda: 2 in self.jobs.numbers()))

    def test_a_rate_limit_ends_the_round(self) -> None:
        self.waiting(2, 3)
        self.refuse[2] = 429
        self.assertEqual(self.told(tick=True), [])
        self.assertEqual(sum("writing its place in the queue failed" in line for line in self.logged), 1, "nobody else is tried")
        self.now += 30
        self.assertEqual(self.told(tick=True), [], "GitHub said to write less")
        self.now += self.scheduler.slow_interval
        self.assertEqual(self.told(tick=True), [3], "and who was not tried is not forgotten")

    def test_a_long_queue_is_told_in_parts(self) -> None:
        self.waiting(*range(2, 9))
        self.assertEqual(self.told(tick=True), [2, 3, 4, 5, 6])
        self.assertEqual(self.told(tick=True), [2, 3, 4, 5, 6, 7, 8])

    def test_what_changed_while_the_comments_were_read_stops_the_note(self) -> None:
        self.waiting(2, 3, 4)
        turns = []

        def push() -> None:
            turns.append(svc.comment_turn(REPO, 2).locked())
            self.scheduler._queue[(REPO, 2)].head = "e" * 40

        self.before[2] = push
        self.before[4] = lambda: self.scheduler.config.update(progress_comment={"enabled": False})
        self.assertEqual(self.told(tick=True), [3])
        self.assertEqual(turns, [True], "a review that starts now waits until this is written, and finds the comment")

    def test_nothing_is_written_after_github_refused_a_command(self) -> None:
        self.waiting(2)
        self.scheduler.store = mock.Mock(review_times=lambda repo="": [])
        with mock.patch.object(self.scheduler, "_poll_all_mentions", lambda *args: True):
            self.assertEqual(self.told(tick=True), [])

    def test_one_already_reviewed_is_neither_told_nor_counted(self) -> None:
        """A retry from the dashboard posts the head while the pool's own entry for it still waits."""
        self.waiting(2, 3)
        self.scheduler.state["repositories"][REPO]["reviewed"]["2"] = {"head_sha": "%040d" % 2}
        self.scheduler._note_waiting()
        self.assertEqual(self.told(), [3])
        self.assertIn("다음 차례입니다", self.notes[0][1])

    def test_a_comment_about_another_commit_is_left_alone(self) -> None:
        """The author went back to a commit that was reviewed: the queue learns of it later."""
        self.waiting(2, 3, 4)
        self.listing.live[(REPO, 2)] = pr(2, "e" * 40)
        self.listing.live[(REPO, 3)] = {**pr(3, "%040d" % 3), "state": "closed"}
        self.listing.live[(REPO, 4)] = pr(4, "%040d" % 4, draft=True)
        self.scheduler._note_waiting()
        self.assertEqual(self.told(), [])

    def test_a_repository_taken_off_the_list_is_told_nothing(self) -> None:
        self.waiting(2)
        with mock.patch.object(self.scheduler, "_repositories", lambda: ["owner/other"]):
            self.listing.prs["owner/other"] = []
            self.assertEqual(self.told(tick=True), [])

    def test_with_nothing_under_review_nobody_is_told(self) -> None:
        self.waiting(2)
        for name, value in (("_in_flight", {}), ("_paused", True)):
            with self.subTest(name), mock.patch.object(self.scheduler, name, value):
                self.scheduler._note_waiting()
                self.assertEqual(self.told(), [])

    def test_the_wait_counts_from_the_queue_not_from_the_pull_requests_age(self) -> None:
        self.waiting(2)
        self.now += 30
        with mock.patch.object(svc, "run_poll_review") as run:
            self.scheduler._run_review(self.scheduler._queue[(REPO, 2)])
        self.assertEqual(run.call_args.kwargs["waited"], 90)

    def test_with_the_progress_comment_off_nothing_is_written(self) -> None:
        self.waiting(2, progress_comment={"enabled": False})
        self.assertEqual(self.told(tick=True), [])


class InTheReviewTest(Review):
    def lead_once(self) -> None:
        self.lead = [[("diff", {})], [call("correctness")], [report([KEEP])]]

    def known(self, seconds: float) -> None:
        """Six past reviews took ``seconds``: the recorder of the review reads them."""
        patch = mock.patch.object(svc.dashboard_execution.DashboardRecorder, "review_times",
                                  lambda recorder, repo="": [{"repo": "owner/repo", "seconds": seconds, "size": 100}] * 6)
        patch.start()
        self.addCleanup(patch.stop)

    def test_every_state_of_the_comment_says_when(self) -> None:
        self.lead_once()
        self.known(1200)
        self.assertTrue(self.review(mentions={"default_reply_language": "en"}, display_time_zone="Asia/Seoul"))
        self.assertRegex(self.client.progress_bodies[0], r"\*\*Started\*\* \d\d-\d\d \d\d:\d\d KST\n\n[^*]", "from the first second, before anything is known")
        for body in self.client.progress_bodies[1:-1]:
            self.assertRegex(body, r"\*\*Started\*\* \d\d-\d\d \d\d:\d\d KST · \*\*Expected to finish\*\* ")
        self.assertRegex(self.client.progress_bodies[-1], r"\*\*Started\*\* .* KST · \*\*Finished\*\* \d\d:\d\d KST · took \d+ s")
        self.assertEqual(
            [body.split("\n")[2] for body in self.client.progress_bodies],
            ["## Auto Review In Progress"] * (len(self.client.progress_bodies) - 1) + ["## Auto Review Ended"])
        self.assertNotRegex("\n".join(self.client.progress_bodies), "[가-힣]")
        pending = [text for name, state, text in self.client.statuses if name.startswith("review-of-legends/required") and state == "pending"]
        self.assertRegex(pending[-1], r"^done about \d\d:\d\d to \d\d:\d\d KST; required reviewers running: correctness", "the time is not what gets cut")
        self.assertIsNone(svc.RUNNING.end_of("owner/repo", 3), "it does not count as running any more")
        self.assertEqual(self.run_row["timing"]["usual"]["samples"], 6)

    def test_one_that_outlasts_the_usual_time_says_who_is_at_work(self) -> None:
        self.known(0.2)
        waited = []

        def slow(request):
            before = len(self.client.progress_bodies)  # the usual time was over long ago: what counts is that somebody says so now
            waited.append(wait_for(lambda: any("longer than usual" in body for body in self.client.progress_bodies[before:]), 5))
            return [report([KEEP])]

        self.lead = [[("diff", {})], [call("correctness")], slow]
        with mock.patch.object(timing, "span", lambda *args: "a moment"), mock.patch.object(svc, "OVERDUE_NOTE_SECONDS", 0.05):
            self.assertTrue(self.review(mentions={"default_reply_language": "en"}))
        self.assertEqual(waited, [True])
        self.assertTrue(any("At work now: orchestrator (for a moment)." in body for body in self.client.progress_bodies))

    def test_who_waited_for_the_reviewers_has_not_worked_all_that_time(self) -> None:
        self.known(0.2)
        seen, run_agent, schedule_lines = [], svc.run_agent, timing.schedule_lines

        def slow_reviewer(*args, **kwargs):
            time.sleep(1.5)
            return run_agent(*args, **kwargs)

        def lines(*args, working=(), **more):
            if len(self.lead_requests) == 3:  # it checks what the reviewer said
                seen.extend(working)
            return schedule_lines(*args, working=working, **more)

        self.lead = [[("diff", {})], [call("correctness")], lambda request: (wait_for(lambda: bool(seen), 5), [report([KEEP])])[1]]
        with mock.patch.object(timing, "schedule_lines", lines), mock.patch.object(svc, "OVERDUE_NOTE_SECONDS", 0.05), \
             mock.patch.object(svc, "run_agent", slow_reviewer):
            self.assertTrue(self.review())
        self.assertEqual(seen[0][0], "orchestrator")
        self.assertLess(seen[0][1], 1.5, "it counts from when it went on")

    def test_who_waits_for_a_slot_is_not_at_work(self) -> None:
        self.known(0.01)
        bodies = []

        def look(request):
            wait_for(lambda: any("At work now" in body for body in self.client.progress_bodies), 5)
            bodies.extend(self.client.progress_bodies)
            return [report([KEEP])]

        self.lead = [[("diff", {})], [call("correctness", "security")], look]
        with mock.patch.object(svc, "OVERDUE_NOTE_SECONDS", 0.05):
            self.assertTrue(self.review(mentions={"default_reply_language": "en"}, max_parallel_agents=1))
        at_work = [body.split("At work now: ")[1].split("\n")[0] for body in bodies if "At work now: " in body]
        self.assertTrue(at_work)
        self.assertFalse([line for line in at_work if "correctness" in line and "security" in line], at_work)

    def test_nothing_is_written_after_an_attempt_that_broke_off_while_the_timer_wrote(self) -> None:
        self.known(0.2)
        writing, order = threading.Event(), []
        original = svc.try_update_progress_comment

        def slowly(*args, **kwargs):
            late = "longer than usual" in " ".join(kwargs["schedule"])
            if late and threading.current_thread() is not threading.main_thread() and not writing.is_set():
                writing.set()
                time.sleep(0.5)
                order.append("timer")
            original(*args, **kwargs)

        def breaks(*args, **kwargs):
            self.assertTrue(writing.wait(10))
            raise RuntimeError("out of memory")

        with mock.patch.object(svc, "try_update_progress_comment", slowly), mock.patch.object(svc, "load_repository_rules", breaks), \
             self.assertRaises(RuntimeError):
            self.review(mentions={"default_reply_language": "en"})
        self.assertEqual(order, ["timer"], "review_pr came back only after that write")


    def test_a_comment_that_breaks_in_any_way_costs_no_attempt(self) -> None:
        self.lead_once()
        with mock.patch.object(svc, "update_progress_comment", side_effect=TimeoutError("The read operation timed out")):
            self.assertTrue(self.review())
        self.assertEqual(self.run_row["status"], "succeeded")

    def test_the_last_word_is_said_again_when_github_did_not_take_it(self) -> None:
        self.lead_once()
        original, failed = svc.update_progress_comment, []

        def fails_once(client, config, pr, head, entries, phase, *args, **kwargs):
            if phase == "Complete" and not failed:
                failed.append(phase)
                raise svc.ServiceError("502")
            original(client, config, pr, head, entries, phase, *args, **kwargs)

        with mock.patch.object(svc, "update_progress_comment", fails_once), mock.patch.object(svc, "LAST_WORD_RETRY_SECONDS", 0):
            self.assertTrue(self.review())
        self.assertEqual(failed, ["Complete"])
        self.assertIn("**Phase:** Complete", self.client.progress_bodies[-1])

    def test_a_review_is_posted_while_a_comment_hangs(self) -> None:
        self.known(0.2)
        self.lead = [[("diff", {})], [call("correctness")], lambda request: (reading.wait(10), [report([KEEP])])[1]]
        reading, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        original = svc.try_update_progress_comment

        def hangs(*args, unless=None, **kwargs):
            if unless is None:
                return original(*args, **kwargs)
            reading.set()  # the overdue note, on a connection that hardly moves
            return go_on.wait(20)

        with mock.patch.object(svc, "try_update_progress_comment", hangs), mock.patch.object(svc, "COMMENT_WAIT_SECONDS", 0.1):
            self.assertTrue(self.review(mentions={"default_reply_language": "en"}))
        self.assertFalse(go_on.is_set())
        self.assertTrue(any("left out: Posting PR review" in line for line in self.logged))
        self.assertIn("**Phase:** Complete", self.client.progress_bodies[-1], "its last word is written all the same")

    def test_the_end_does_not_wait_for_a_comment_that_never_ends(self) -> None:
        self.known(0.2)
        reading, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        original = svc.try_update_progress_comment

        def hangs(*args, unless=None, **kwargs):
            if unless is not None:  # the overdue note
                reading.set()
                go_on.wait(20)
                self.late = unless()
            else:
                original(*args, **kwargs)

        def breaks(*args, **kwargs):
            self.assertTrue(reading.wait(10))
            raise RuntimeError("out of memory")

        with mock.patch.object(svc, "try_update_progress_comment", hangs), mock.patch.object(svc, "load_repository_rules", breaks), \
             mock.patch.object(svc, "COMMENT_WAIT_SECONDS", 0.1), self.assertRaises(RuntimeError):
            self.review(mentions={"default_reply_language": "en"})
        go_on.set()
        self.assertTrue(wait_for(lambda: getattr(self, "late", None) is True), "and what it still had to write is dropped")


class BrokenOffTest(unittest.TestCase):
    """What the pull request says after an attempt that raised (service.run_poll_review)."""

    PR = {"number": 3, "head": {"sha": "abc1234567890"}, "base": {"ref": "main"}, "user": {"login": "x"}}

    def attempt(self, state: dict, error: Exception = svc.ServiceError("GitHub is away"), **config) -> list:
        """The bodies of the comment after one poll review whose file listing raises."""
        client = _FakeClient()
        client.repo = "owner/repo"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(svc, "log"), \
             mock.patch.object(svc, "list_files_of_base", side_effect=error):
            self.assertFalse(svc.run_poll_review(
                client, {**_make_config(Path(tmp) / "work"), "mentions": {"default_reply_language": "en"}, **config},
                ROOT / "config" / "reviewer.json", self.PR, "owner/repo", svc.repo_state(state, "owner/repo"), state, Path(tmp) / "state.json",
                FakeStore()))
        return client.progress_bodies

    def test_it_says_that_it_broke_off_and_when_it_is_tried_again(self) -> None:
        state: dict = {"repositories": {}}
        bodies = self.attempt(state, dashboard={"public_url": "https://rol.company.example"}, display_time_zone="Asia/Seoul")
        self.assertIn("## Auto Review In Progress", bodies[0], "no longer queued from the first second")
        self.assertIn("## Auto Review Interrupted\n\nThe review of commit `abc123456789` broke off before it was finished. No review was posted.", bodies[-1])
        self.assertRegex(bodies[-1], r"tried again automatically, not before \d\d-\d\d \d\d:\d\d KST")
        self.assertRegex(bodies[-1], r"\[The dashboard has the reason\]\(https://rol\.company\.example/#run/")
        self.attempt(state)
        self.assertIn("This commit is not tried again automatically.", self.attempt(state)[-1], "the third of three")

    def test_one_whose_end_was_said_keeps_that(self) -> None:
        recorder = mock.Mock(open_comment=None)
        client = mock.Mock(repo="owner/repo")
        svc.attempt_raised(client, {}, Path("reviewer.json"), self.PR, recorder, {})
        svc.attempt_raised(client, {}, Path("reviewer.json"), self.PR, None, {})
        client.upsert_issue_comment.assert_not_called()

    def test_it_is_said_again_once_when_github_did_not_take_it(self) -> None:
        for answers, tries in (([svc.ServiceError("502"), None], 2), ([svc.ServiceError("502")] * 3, 2), ([None], 1)):
            client = mock.Mock(repo="o/r")
            client.upsert_issue_comment.side_effect = answers
            with self.subTest(tries=tries), mock.patch.object(svc.time, "sleep") as pause, mock.patch.object(svc, "log"):
                svc.attempt_raised(client, {}, Path("reviewer.json"), self.PR, mock.Mock(open_comment="en", run_id="r"), {})
                self.assertEqual((client.upsert_issue_comment.call_count, pause.call_count), (tries, tries - 1))

    def test_only_a_comment_that_begins_with_the_marker_is_edited(self) -> None:
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="t" * 20):
            client = svc.GitHubClient("o/r")
        client._bot_login = "bot"
        quoting = {"id": 1, "user": {"login": "bot"}, "body": f"Thank you for `{svc.PROGRESS_MARKER} hello`"}
        own = {"id": 2, "user": {"login": "bot"}, "body": f"{svc.PROGRESS_MARKER}\n\nQueued"}
        for there, expected in (([quoting], ("POST", "repos/o/r/issues/7/comments")), ([quoting, own], ("PATCH", "repos/o/r/issues/comments/2"))):
            with mock.patch.object(client, "request", side_effect=[there, {}]) as request:
                client.upsert_issue_comment(7, svc.PROGRESS_MARKER, "body")
            self.assertEqual(request.call_args.args[:2], expected)


if __name__ == "__main__":
    unittest.main()
