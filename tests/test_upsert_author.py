"""``upsert_issue_comment`` must only PATCH bot-authored marker comments.

If another PR participant happens to include the marker text in their comment,
the daemon must not rewrite their comment — it must instead append a new bot
comment.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service.service import VISUAL_MARKER, GitHubClient, ServiceError, post_ui_diff_section


class UpsertAuthorGuardTest(unittest.TestCase):
    def _make_client(self) -> GitHubClient:
        client = GitHubClient.__new__(GitHubClient)
        client.repo = "owner/repo"
        client.gh_bin = "gh"
        client.api_version = "2022-11-28"
        client.token = "ghs_test"
        client._bot_login = "bot-login"  # injected to avoid network lookup
        return client

    def test_updates_existing_bot_comment(self) -> None:
        client = self._make_client()
        marker = "<!-- review-of-legends-executive-summary -->"
        existing = [
            {
                "id": 11,
                "body": f"{marker}\nold",
                "user": {"login": "bot-login"},
            }
        ]
        with mock.patch.object(
            client, "list_issue_comments", return_value=existing
        ), mock.patch.object(
            client, "update_issue_comment", return_value={"id": 11}
        ) as update_mock, mock.patch.object(
            client, "create_issue_comment", return_value={"id": 22}
        ) as create_mock:
            client.upsert_issue_comment(1, marker, "new body")
        update_mock.assert_called_once_with(11, "new body")
        create_mock.assert_not_called()

    def test_does_not_patch_non_bot_marker_comment(self) -> None:
        client = self._make_client()
        marker = "<!-- review-of-legends-executive-summary -->"
        existing = [
            {
                "id": 11,
                "body": f"{marker}\nspoof",
                "user": {"login": "attacker"},
            }
        ]
        with mock.patch.object(
            client, "list_issue_comments", return_value=existing
        ), mock.patch.object(
            client, "update_issue_comment"
        ) as update_mock, mock.patch.object(
            client, "create_issue_comment", return_value={"id": 22}
        ) as create_mock:
            client.upsert_issue_comment(1, marker, "new body")
        update_mock.assert_not_called()
        create_mock.assert_called_once()

    def test_without_knowing_itself_it_writes_no_second_comment(self) -> None:
        client = self._make_client()
        client._bot_login = None
        client.github_app = None
        gone = ServiceError("502")
        gone.status_code = 502
        with mock.patch.object(client, "request", side_effect=[gone, {"login": "bot-login"}, [], {"id": 1}]) as request:
            with self.assertRaisesRegex(ServiceError, "whose comment"):
                client.upsert_issue_comment(1, "<!-- m -->", "text")
            self.assertEqual(client.upsert_issue_comment(1, "<!-- m -->", "text"), {"id": 1}, "and it asks again")
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "GET", "GET", "POST"])

    def test_what_is_out_of_date_by_then_is_not_written(self) -> None:
        client = self._make_client()
        order: list = []
        with mock.patch.object(client, "list_issue_comments", side_effect=lambda number: order.append("read") or []), \
             mock.patch.object(client, "create_issue_comment") as create_mock:
            self.assertIsNone(client.upsert_issue_comment(1, "<!-- m -->", "late", unless=lambda: order.append("asked") or True))
        self.assertEqual(order, ["read", "asked"], "asked after the comments were read, which can take long")
        create_mock.assert_not_called()

    def test_the_ui_diff_goes_to_the_outline_not_to_a_reply_that_quotes_it(self) -> None:
        client = self._make_client()
        quoted = {"id": 1, "body": f"> {VISUAL_MARKER}\nYou asked about this.", "user": {"login": "bot-login"}}
        outline = {"id": 2, "body": f"{VISUAL_MARKER}\nThe outline.", "user": {"login": "bot-login"}}
        with mock.patch.object(client, "list_issue_comments", return_value=[quoted, outline]), \
             mock.patch.object(client, "update_issue_comment") as update_mock:
            post_ui_diff_section(client, {}, 1, "screens")
        self.assertEqual(update_mock.call_args.args[0], 2)


if __name__ == "__main__":
    unittest.main()
