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
        self.assertEqual(timing.queue_lines("en", 2, 3, after(8), SEOUL)[0],
                         "**Queued** · 2 ahead of this one · 3 under review now · **Expected to start** about 19:10 KST")
        self.assertEqual(timing.queue_lines("en", 0, 1, None, SEOUL)[0], "**Queued** · this one is next · 1 under review now")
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
        self.refuse: object = False  # every comment (True), or those of one PR (its number)
        self.status = 500
        client = self.listing.client

        def with_comments(repo: str):
            made = client(repo)

            def upsert(number: int, marker: str, body: str, deadline: float) -> None:
                self.assertLess(deadline - time.monotonic(), 31, "the watcher and the review wait for it")
                self.assertEqual(marker, svc.PROGRESS_MARKER)
                self.writing = scheduler_noting(self.scheduler)
                if self.refuse is True or number == self.refuse:
                    refusal = svc.ServiceError("refused")
                    refusal.status_code = self.status
                    raise refusal
                self.notes.append((number, body))

            made.upsert_issue_comment = upsert
            return made

        def scheduler_noting(scheduler):
            return scheduler._noting

        self.listing.client = with_comments
        self.addCleanup(svc.RUNNING.done, REPO, 1)
        self.addCleanup(svc.RUNNING.done, REPO, 9)

    def waiting(self, *numbers: int, **config) -> None:
        """PRs 1 and 9 are under review and fill both slots; ``numbers`` wait behind them."""
        self.scheduler = self.started(self.make(hard_cap=2, update_cap=1, monotonic=lambda: self.now, **config))
        self.listing.prs[REPO] = [pr(1, "1" * 40), pr(9, "9" * 40)]
        self.scheduler.tick()
        self.assertTrue(wait_for(lambda: sorted(self.jobs.numbers()) == [1, 9]))
        self.listing.prs[REPO] += [pr(number, "%040d" % number) for number in numbers]
        self.scheduler.tick()

    def test_a_pull_request_that_waits_is_told_its_place_once(self) -> None:
        self.waiting(2, 3)
        self.assertEqual(self.notes, [], "one that starts within a minute gets no such comment")
        self.now += sched_seconds()
        self.scheduler.tick()
        self.assertEqual([number for number, _ in self.notes], [2, 3])
        self.assertIn("다음 차례입니다", self.notes[0][1])
        self.assertIn("앞에 1건이 기다리고 있습니다 · 지금 2건을 리뷰하고 있습니다", self.notes[1][1])
        self.assertNotIn("예상 시작", self.notes[1][1], "nobody knows how long the running one takes")
        self.now += 1000
        self.scheduler.tick()
        self.assertEqual(len(self.notes), 2, "nothing changed")

    def test_the_expected_start_follows_from_the_reviews_under_way(self) -> None:
        store = mock.Mock(review_times=lambda repo="": [{"repo": REPO, "seconds": 1200, "size": None}] * 6)
        self.waiting(2, 3, display_time_zone="Asia/Seoul", mentions={"default_reply_language": "en"})
        self.scheduler.store = store
        svc.RUNNING.expect(REPO, 1, self.now + 600)
        svc.RUNNING.expect(REPO, 9, self.now + 9000)
        self.now += 60
        with mock.patch.object(self.scheduler, "_poll_all_mentions", lambda *args: False):
            self.scheduler.tick()
        # Now 19:11; the slot of PR 1 is free in 9 minutes, and again 20 minutes later.
        self.assertEqual(dt.datetime.fromtimestamp(OPENED_TS + 75, SEOUL).strftime("%H:%M"), "19:11")
        self.assertIn("**Expected to start** about 19:25 KST", self.notes[0][1])
        self.assertIn("**Expected to start** about 19:45 KST", self.notes[1][1])

    def test_it_is_not_written_again_within_three_minutes(self) -> None:
        self.waiting(2, 3)
        self.now += 60
        self.scheduler.tick()
        self.listing.prs[REPO] = [item for item in self.listing.prs[REPO] if item["number"] != 2]
        self.scheduler.tick()
        self.assertEqual(len(self.notes), 2)
        self.now += 180
        self.scheduler.tick()
        self.assertEqual([number for number, _ in self.notes], [2, 3, 3])
        self.assertIn("다음 차례입니다", self.notes[-1][1])

    def test_the_three_minutes_begin_when_the_comment_is_there(self) -> None:
        self.waiting(2, 3)
        self.now += 60
        write = self.scheduler._write_queue_note

        def slowly(job, lines):
            self.now += 100
            return write(job, lines)

        with mock.patch.object(self.scheduler, "_write_queue_note", slowly):
            self.scheduler.tick()  # PR 3 is written 200 seconds after this began
        self.jobs.release(9)
        self.assertTrue(wait_for(lambda: 2 in self.jobs.numbers()))
        self.listing.prs[REPO] = [item for item in self.listing.prs[REPO] if item["number"] != 9]  # merged
        self.now += 20
        self.scheduler.tick()
        self.assertEqual([number for number, _ in self.notes], [2, 3], "its place changed, but only 20 seconds ago it was told one")
        self.now += 170
        self.scheduler.tick()
        self.assertEqual([number for number, _ in self.notes], [2, 3, 3])

    def test_no_more_than_three_a_watch(self) -> None:
        self.waiting(*range(2, 8))
        self.now += 60
        self.scheduler.tick()
        self.assertEqual(len(self.notes), 3)
        self.scheduler.tick()
        self.assertEqual(sorted(number for number, _ in self.notes), [2, 3, 4, 5, 6, 7])

    def test_its_review_does_not_start_while_the_comment_is_written(self) -> None:
        self.waiting(2)
        self.now += 60
        seen = []
        original = self.scheduler._client_factory

        def slow(repo: str):
            self.jobs.release(1)
            wait_for(lambda: len(self.scheduler._in_flight) == 1)
            time.sleep(0.1)
            seen.append(list(self.jobs.numbers()))
            return original(repo)

        self.scheduler._client_factory = slow
        self.scheduler.tick()
        self.assertEqual([sorted(numbers) for numbers in seen], [[1, 9]], "the slot was free and PR 2 waited for its own comment")
        self.scheduler._client_factory = original
        self.assertTrue(wait_for(lambda: 2 in self.jobs.numbers()))

    def test_a_refusal_is_no_reason_not_to_review(self) -> None:
        self.waiting(2)
        self.refuse = True
        self.now += 60
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(sum("writing its place in the queue failed" in line for line in self.logged), 1, "tried again only later")
        self.jobs.release(1)
        self.assertTrue(wait_for(lambda: 2 in self.jobs.numbers()))

    def test_one_that_cannot_be_told_does_not_keep_the_others_from_it(self) -> None:
        self.waiting(2, 3)
        self.refuse = 2
        self.status = 403
        self.now += 60
        self.scheduler.tick()
        self.assertEqual([number for number, _ in self.notes], [3])

    def test_a_rate_limit_ends_the_round_and_slows_the_commands_too(self) -> None:
        self.waiting(2, 3)
        self.refuse, self.status = True, 429
        self.now += 60
        self.assertEqual(self.scheduler.tick(), self.scheduler.slow_interval)
        self.assertEqual(sum("writing its place in the queue failed" in line for line in self.logged), 1)
        self.assertGreater(self.scheduler._mentions_resume_at, self.scheduler._monotonic())
        self.scheduler.tick()
        self.assertEqual(sum("writing its place in the queue failed" in line for line in self.logged), 1, "nobody else is tried either")

    def test_nothing_is_written_after_github_refused_a_command(self) -> None:
        self.waiting(2)
        self.now += 60
        self.scheduler.store = mock.Mock(review_times=lambda repo="": [])
        with mock.patch.object(self.scheduler, "_poll_all_mentions", lambda *args: True):
            self.scheduler.tick()
        self.assertEqual(self.notes, [])

    def test_one_already_reviewed_is_neither_told_nor_counted(self) -> None:
        """A retry from the dashboard posts the head while the pool's own entry for it still waits."""
        self.waiting(2, 3)
        self.scheduler.state["repositories"][REPO]["reviewed"]["2"] = {"head_sha": "%040d" % 2}
        self.now += 60
        self.scheduler._note_waiting()
        ((number, body),) = self.notes
        self.assertEqual(number, 3)
        self.assertIn("다음 차례입니다", body)

    def test_a_review_that_came_and_went_meanwhile_keeps_its_comment(self) -> None:
        self.waiting(2)
        self.now += 60
        job = self.scheduler._queue[(REPO, 2)]
        with self.scheduler._cond:
            del self.scheduler._queue[job.key]
        self.assertFalse(self.scheduler._write_queue_note(job, ["late"]))
        self.assertEqual(self.notes, [])

    def test_no_comment_while_another_process_holds_the_executor(self) -> None:
        self.waiting(2)
        self.now += 60
        with mock.patch.object(self.scheduler, "_lease_locked", lambda kind: False):
            self.scheduler.tick()
        self.assertEqual(self.notes, [])
        self.scheduler.tick()
        self.assertEqual([number for number, _ in self.notes], [2])

    def test_a_repository_taken_off_the_list_is_told_nothing(self) -> None:
        self.waiting(2)
        self.now += 60
        with mock.patch.object(self.scheduler, "_repositories", lambda: ["owner/other"]):
            self.listing.prs["owner/other"] = []
            self.scheduler.tick()
        self.assertEqual(self.notes, [])

    def test_a_retry_waits_for_the_comment_too(self) -> None:
        self.waiting()
        started = threading.Event()
        with mock.patch.object(svc, "review_pr", lambda *args, **kwargs: started.set() or True):
            with self.scheduler._cond:
                self.scheduler._noting = (REPO, 2)
            self.jobs.release_all()
            self.assertTrue(wait_for(lambda: not self.scheduler._in_flight))
            self.listing.live[(REPO, 2)] = pr(2, "2" * 40)
            retry = threading.Thread(target=self.scheduler._retry_review_runner, args=(self.listing.client(REPO), pr(2, "2" * 40)))
            retry.start()
            self.assertFalse(started.wait(0.2), "it would write the same comment at the same time")
            with self.scheduler._cond:
                self.scheduler._noting = None
                self.scheduler._cond.notify_all()
            retry.join(5)
        self.assertTrue(started.is_set())

    def test_the_wait_counts_from_the_queue_not_from_the_pull_requests_age(self) -> None:
        self.waiting(2)
        self.now += 90
        with mock.patch.object(svc, "run_poll_review") as run:
            self.scheduler._run_review(self.scheduler._queue[(REPO, 2)])
        self.assertEqual(run.call_args.kwargs["waited"], 90)

    def test_a_draft_is_told_beforehand_that_it_leaves_the_queue(self) -> None:
        self.waiting(2)
        self.now += 60
        self.scheduler.tick()
        self.assertIn("초안으로 바꾸면 대기열에서 빠집니다", self.notes[-1][1])
        self.listing.prs[REPO][-1]["draft"] = True
        self.scheduler.tick()
        self.assertEqual(len(self.notes), 1, "so nothing has to be written when it does")

    def test_a_slot_that_comes_free_meanwhile_waits_for_the_one_that_is_next(self) -> None:
        """Skipped instead, the one that is being told "this one is next" would wait for a whole review more."""
        self.waiting(2, 3)
        self.now += 60
        seen = []
        original = self.scheduler._client_factory

        def slow(repo: str):
            if not seen:
                self.jobs.release(1)
                wait_for(lambda: len(self.scheduler._in_flight) == 1)
                time.sleep(0.1)
            seen.append(sorted(self.jobs.numbers()))
            return original(repo)

        self.scheduler._client_factory = slow
        self.scheduler.tick()
        self.assertEqual(seen[0], [1, 9], "PR 3 did not slip in")
        self.assertTrue(wait_for(lambda: 2 in self.jobs.numbers()))
        self.assertNotIn(3, self.jobs.numbers())

    def test_with_the_progress_comment_off_nothing_is_written(self) -> None:
        self.waiting(2, progress_comment={"enabled": False})
        self.now += 60
        self.scheduler.tick()
        self.assertEqual(self.notes, [])


def sched_seconds() -> float:
    from code_review_service import scheduler
    return scheduler.QUEUE_NOTE_AFTER_SECONDS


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
        pending = [text for name, state, text in self.client.statuses if name.startswith("review-of-legends/required") and state == "pending"]
        self.assertRegex(pending[-1], r"required reviewers running: correctness; done about \d\d:\d\d to \d\d:\d\d KST")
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
