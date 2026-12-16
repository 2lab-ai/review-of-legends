"""A repository's own .github/rol.config: generated code and comment-only lines left out of the review."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import anchors
from code_review_service import review_scope as scope
from code_review_service import service as svc


def _file(name: str, patch: str | None = "@@ -1,1 +1,2 @@\n context\n+added\n", **extra) -> dict:
    item = {"filename": name, "status": "modified", "additions": 1, "deletions": 0, "changes": 1}
    if patch is not None:
        item["patch"] = patch
    item.update(extra)
    return item


CS_PATCH = "\n".join([
    "@@ -10,8 +10,10 @@ class A",
    " int a = 1; // a trailing comment stays",
    "-// old comment",
    "+/// <summary>",
    "+/// Docs",
    "+/// </summary>",
    "+public void M() {",
    '   var glob = "src/**/*.js";',
    "+  /* block",
    "+   * more",
    "+   */",
    "+  return;",
    "+}",
    " }",
])


class ParseRepoConfigTest(unittest.TestCase):
    def test_the_two_keys_and_underscore_comments(self) -> None:
        text = json.dumps({"_comment": "why", "exclude_comments": True, "generated": ["ApiClient/Generated/**"]})
        self.assertEqual(scope.parse_repo_config(text), {"exclude_comments": True, "generated": ["ApiClient/Generated/**"]})

    def test_a_bad_file_names_its_problem(self) -> None:
        for text, why in (
            ("{", "not valid JSON"),
            ("[]", "must be a JSON object"),
            ('{"exclude_coments": true}', r"unknown keys \['exclude_coments'\]"),
            ('{"include": ["src/**"]}', "unknown keys"),
            ('{"exclude_comments": "yes"}', "must be true or false"),
            ('{"generated": "dist/**"}', "list of non-empty strings"),
            (json.dumps({"generated": [f"g{i}/**" for i in range(201)]}), "more than 200 globs"),
            ("[" * 100000 + "]" * 100000, "nested too deeply"),
            ('{"exclude_comments": true, "_n": NaN}', "not valid JSON"),
        ):
            with self.subTest(text=text[:40]), self.assertRaisesRegex(ValueError, why):
                scope.parse_repo_config(text)


class NestingTest(unittest.TestCase):
    def test_depth_is_read_from_the_text(self) -> None:
        self.assertFalse(scope.json_text_deeper_than('{"generated": ["a"]}', 2))
        self.assertTrue(scope.json_text_deeper_than('{"generated": [["a"]]}', 2))
        # Brackets inside strings, escaped quotes and backslashes included, are not nesting.
        self.assertFalse(scope.json_text_deeper_than('{"generated": ["[[[{{\\"[["]}', 2))
        self.assertFalse(scope.json_text_deeper_than('{"generated": ["a\\\\", "[[["]}', 2))
        self.assertTrue(scope.json_text_deeper_than('{"g": ["a\\\\"], "h": [[1]]}', 2))
        self.assertTrue(scope.json_text_deeper_than("[" * 100000 + "]" * 100000, scope.JSON_MAX_DEPTH))
        # Siblings are width, not depth.
        self.assertFalse(scope.json_text_deeper_than("[" + ",".join(["[1]"] * 500) + "]", 2))

    def test_an_unterminated_string_full_of_escaped_quotes_is_one_linear_pass(self) -> None:
        text = '{"_n": "' + '\\"' * 30000  # 60,000 characters, never closed
        # CPU time, not wall time: a busy runner must not fail this. One pass takes
        # milliseconds; a rescan per quote takes minutes.
        started = time.process_time()
        self.assertFalse(scope.json_text_deeper_than(text, scope.JSON_MAX_DEPTH))
        self.assertLess(time.process_time() - started, 2.0)
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            scope.parse_repo_config(text)

    def test_the_limit_is_100_levels_at_the_repository_config(self) -> None:
        def nested(levels: int) -> str:
            return '{"_n": ' + "[" * (levels - 1) + "]" * (levels - 1) + ', "exclude_comments": true}'

        self.assertEqual({"exclude_comments": True}, scope.parse_repo_config(nested(100)))
        with self.assertRaisesRegex(ValueError, "nested too deeply"):
            scope.parse_repo_config(nested(101))
        # A member a later duplicate key replaces still counts.
        with self.assertRaisesRegex(ValueError, "nested too deeply"):
            # 101 levels: past the limit, below the recursion limit of the decoders up to 3.13.
            scope.parse_repo_config('{"_n": ' + "[" * 100 + "]" * 100 + ', "_n": [], "exclude_comments": true}')


class SettingsMergeTest(unittest.TestCase):
    def test_generated_globs_add_up_and_exclude_comments_follows_the_last_layer(self) -> None:
        config = {"review_scope": {"generated": ["global/**"],
                                   "repositories": {"acme-corp/app": {"generated": ["operator/**"]}}}}
        settings = scope.settings_for(config, "acme-corp/app", {"exclude_comments": True, "generated": ["repo/**"]})
        self.assertTrue(settings.exclude_comments)
        for path in ("global/a.cs", "operator/b.cs", "repo/c.cs"):
            self.assertEqual(scope.file_reason(_file(path), settings), scope.GENERATED, path)
        self.assertIsNone(scope.file_reason(_file("src/d.cs"), settings))
        off = {"review_scope": {"repositories": {"acme-corp/app": {"exclude_comments": False}}}}
        self.assertFalse(scope.settings_for(off, "acme-corp/app", {"exclude_comments": True}).exclude_comments)

    def test_the_repository_file_cannot_bring_back_a_secret_or_an_operator_exclusion(self) -> None:
        config = {"review_scope": {"exclude": ["internal/**"]}}
        settings = scope.settings_for(config, "acme-corp/app", {"generated": []})
        self.assertEqual(scope.file_reason(_file(".env"), settings), scope.SECRET)
        self.assertEqual(scope.file_reason(_file("internal/x.py"), settings), scope.CONFIGURED)

    def test_the_operator_s_include_still_beats_the_repository_s_generated_globs(self) -> None:
        config = {"review_scope": {"repositories": {"acme-corp/app": {"include": ["gen/keep/**"]}}}}
        settings = scope.settings_for(config, "acme-corp/app", {"generated": ["gen/**"]})
        self.assertIsNone(scope.file_reason(_file("gen/keep/a.cs"), settings))
        self.assertEqual(scope.file_reason(_file("gen/b.cs"), settings), scope.GENERATED)

    def test_the_operator_config_takes_the_same_keys(self) -> None:
        svc_config = {"review_scope": {"exclude_comments": True, "generated": ["gen/**"]}}
        scope.validate(svc_config)
        with self.assertRaisesRegex(ValueError, "exclude_comments must be true or false"):
            scope.validate({"review_scope": {"exclude_comments": 1}})

    def test_an_existing_empty_file_is_not_a_new_file(self) -> None:
        # An empty file gets content: the hunk starts at -0,0 but GitHub says modified.
        settings = scope.settings_for({}, "acme-corp/app")
        patch = "@@ -0,0 +1,2 @@\n+// <auto-generated />\n+class A {}"
        self.assertIsNone(scope.file_reason(_file("src/A.cs", patch=patch), settings))
        self.assertEqual(scope.file_reason(_file("src/A.cs", patch=patch, status="added"), settings), scope.GENERATED)

    def test_a_marker_the_pull_request_writes_into_an_existing_file_does_not_count(self) -> None:
        settings = scope.settings_for({}, "acme-corp/app")
        added_marker = "@@ -1,2 +1,3 @@\n+// <auto-generated />\n using System;\n class A {}"
        self.assertIsNone(scope.file_reason(_file("src/A.cs", patch=added_marker), settings))
        # Already at the base (a context line): it counts.
        base_marker = "@@ -1,2 +1,3 @@\n // <auto-generated />\n using System;\n+class B {}"
        self.assertEqual(scope.file_reason(_file("src/A.cs", patch=base_marker), settings), scope.GENERATED)
        # Rewritten by the change (a generator's version bump): still generated.
        bumped = "@@ -1,2 +1,2 @@\n-// Code generated by tool v1. DO NOT EDIT.\n+// Code generated by tool v2. DO NOT EDIT.\n package db"
        self.assertEqual(scope.file_reason(_file("db/q.go", patch=bumped), settings), scope.GENERATED)

    def test_the_file_s_false_beats_the_global_true(self) -> None:
        config = {"review_scope": {"exclude_comments": True}}
        self.assertFalse(scope.settings_for(config, "acme-corp/app", {"exclude_comments": False}).exclude_comments)

    def test_a_dotnet_auto_generated_header_is_generated(self) -> None:
        settings = scope.settings_for({}, "acme-corp/app")
        # Entity Framework writes it after a byte order mark; NSwag on line 2, under a rule.
        for patch in ("@@ -0,0 +1,3 @@\n+\ufeff// <auto-generated />\n+using System;\n+namespace A {}",
                      "@@ -0,0 +1,3 @@\n+//----------------------\n+// <auto-generated>\n+using System;"):
            with self.subTest(patch=patch[:40]):
                added = _file("Data/Migrations/Snap.cs", patch=patch, status="added")
                self.assertEqual(scope.file_reason(added, settings), scope.GENERATED)


class _Client:
    repo = "acme-corp/app"

    def __init__(self, files: list[dict], rol_config: str | None = None, fail: Exception | None = None) -> None:
        self.files = files
        self.rol_config = rol_config
        self.fail = fail
        self.reads: list[tuple[str, str]] = []
        self.reviews: list[tuple[str, list]] = []

    def bot_login(self):
        return "review-of-legends-bot"

    def list_files(self, number):
        return self.files

    def repository_file(self, path, ref):
        self.reads.append((path, ref))
        if self.fail is not None:
            raise self.fail
        return self.rol_config

    def create_review(self, number, commit_id, body, comments, event="COMMENT"):
        self.reviews.append((body, comments))
        return {"id": 1}

    def upsert_issue_comment(self, number, marker, body):
        return {"id": 2}

    def create_commit_status(self, sha, state, description, target_url="", context=""):
        pass


class ReviewPrRepoConfigTest(unittest.TestCase):
    BASE = "b" * 40

    def run_review(self, client: _Client, extra: dict | None = None) -> list[dict]:
        seen: list[dict] = []

        def fake_run_agent(agent, config, config_dir, run_dir, repo, pr, files, diff_text, *args, **kwargs):
            seen.append({"diff": diff_text, "not_read": kwargs.get("not_read"),
                         "comments_excluded": kwargs.get("comments_excluded", False)})
            return {"agent": agent["id"], "summary": "ok", "findings": [
                {"path": "src/A.cs", "line": 14, "priority": 2, "title": "[P2] code", "body": "b",
                 "existing_code": "public void M() {"},
            ]}

        with tempfile.TemporaryDirectory() as tmp:
            config = {
                "agents": [{"id": "correctness", "enabled": True, "prompt_path": "../agents/correctness.md"}],
                "agent_runner": {"command": ["true"]},
                "min_successful_agents": 0,
                "max_review_comments": 30,
                "work_dir": str(Path(tmp) / "work"),
                "progress_comment": {"enabled": False},
                "executive_summary": {"enabled": False},
                "visual_outline": {"enabled": False},
                **(extra or {}),
            }
            pr = {"number": 5, "head": {"sha": "abcdef1234567890"}, "base": {"ref": "develop", "sha": self.BASE},
                  "title": "t", "body": "", "user": {"login": "someone"}}
            with mock.patch.object(svc, "clone_pr_source", lambda *a, **k: None), \
                    mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""), \
                    mock.patch.object(svc, "run_agent", fake_run_agent):
                svc.review_pr(client, config, ROOT / "config" / "reviewer.json", pr, {"reviewed": {}})
        return seen

    def files(self) -> list[dict]:
        return [
            _file("src/A.cs", patch=CS_PATCH, additions=9, deletions=1),
            _file("ApiClient/Generated/Client.cs", patch="@@ -0,0 +1,1 @@\n+class C {}"),
        ]

    def test_the_file_at_the_base_commit_leaves_out_generated_code_and_comment_text(self) -> None:
        rol = json.dumps({"exclude_comments": True, "generated": ["ApiClient/Generated/**"]})
        client = _Client(self.files(), rol_config=rol)
        seen = self.run_review(client)
        self.assertEqual(client.reads, [(".github/rol.config", self.BASE)], "read at the base commit, never the head")
        self.assertEqual(seen[0]["not_read"], {"ApiClient/Generated/Client.cs": scope.GENERATED})
        # The diff keeps every line: a comment can be code. The prompt rules comment text out.
        self.assertIn("/// Docs", seen[0]["diff"])
        self.assertIn("-// old comment", seen[0]["diff"])
        self.assertTrue(seen[0]["comments_excluded"])
        body, comments = client.reviews[0]
        self.assertIn("Repository config: `.github/rol.config` at the base commit: comment text not reviewed, "
                      "1 generated-code glob", body)
        self.assertIn("- `ApiClient/Generated/Client.cs` — generated file", body)
        self.assertIn("Files read in full: 1/2  \n", body)
        self.assertNotIn("Partial review", body)
        self.assertEqual([(comment["path"], comment["line"]) for comment in comments], [("src/A.cs", 14)])

    def test_the_header_says_when_the_service_config_overrides_the_file(self) -> None:
        client = _Client(self.files(), rol_config=json.dumps({"exclude_comments": True}))
        config_override = {"review_scope": {"repositories": {"acme-corp/app": {"exclude_comments": False}}}}
        seen = self.run_review(client, extra=config_override)
        self.assertFalse(seen[0]["comments_excluded"])
        self.assertIn("comments reviewed (the service config overrides the file)", client.reviews[0][0])

    def test_no_file_changes_nothing(self) -> None:
        client = _Client(self.files(), rol_config=None)
        seen = self.run_review(client)
        self.assertIn("/// Docs", seen[0]["diff"])
        self.assertFalse(seen[0]["comments_excluded"])
        self.assertNotIn("Repository config", client.reviews[0][0])

    def test_a_bad_or_unreadable_file_is_named_and_not_used(self) -> None:
        client = _Client(self.files(), rol_config='{"exclude_coments": true}')
        seen = self.run_review(client)
        self.assertIn("/// Docs", seen[0]["diff"])
        self.assertIn("Repository config: `.github/rol.config` at the base commit was not used: "
                      "`.github/rol.config has unknown keys ['exclude_coments']", client.reviews[0][0])
        # The limit is in UTF-8 bytes: 30,000 Hangul characters are 90,000 bytes.
        big = _Client(self.files(), rol_config=json.dumps({"_comment": "가" * 30000}, ensure_ascii=False))
        self.run_review(big)
        self.assertIn("is larger than 65,536 bytes, so it was not used", big.reviews[0][0])
        refused = svc.ServiceError("GitHub API GET failed: 403 Resource not accessible by integration")
        refused.status_code = 403  # type: ignore[attr-defined]
        broken = _Client(self.files(), fail=refused)
        self.run_review(broken)
        self.assertIn("could not be read, so it was not used", broken.reviews[0][0])

    def test_a_passing_failure_fails_the_attempt_instead_of_reviewing_with_another_scope(self) -> None:
        import http.client
        errors = []
        for status, transport, text in ((502, False, "failed"), (None, True, "failed"), (429, False, "slow down"),
                                        (403, False, "API rate limit exceeded")):
            error = svc.ServiceError(f"GitHub API GET failed: {status} {text}")
            error.status_code = status  # type: ignore[attr-defined]
            error.transport_error = transport  # type: ignore[attr-defined]
            errors.append(error)
        errors.append(http.client.IncompleteRead(b"{", 40))  # a body cut short
        for error in errors:
            client = _Client(self.files(), fail=error)
            with self.subTest(error=repr(error)[:60]), self.assertRaises(Exception):
                self.run_review(client)
            self.assertEqual(client.reviews, [], "nothing posted: the poll loop retries the attempt")


class SameRepositoryConfigTest(unittest.TestCase):
    def test_the_same_keys_hold_and_an_unreadable_file_does_not(self) -> None:
        used = {"exclude_comments": True}
        self.assertTrue(svc.same_repository_config(_Client([], rol_config='{"exclude_comments": true}'), "e" * 40, used))
        self.assertFalse(svc.same_repository_config(_Client([], rol_config='{"exclude_comments": false}'), "e" * 40, used))
        self.assertFalse(svc.same_repository_config(_Client([], rol_config=None), "e" * 40, used), "removed there")
        self.assertTrue(svc.same_repository_config(_Client([], rol_config=None), "e" * 40, None), "absent at both")
        refused = svc.ServiceError("GitHub API GET failed: 403")
        refused.status_code = 403  # type: ignore[attr-defined]
        self.assertFalse(svc.same_repository_config(_Client([], fail=refused), "e" * 40, None),
                         "unreadable is not the same as absent")
        self.assertFalse(svc.same_repository_config(_Client([], rol_config="{"), "e" * 40, None), "unusable either")


class PromptTest(unittest.TestCase):
    def test_the_prompt_says_comments_are_left_out_only_when_they_are(self) -> None:
        pr = {"number": 1, "title": "t", "body": "", "base": {"ref": "main"}, "head": {"ref": "x"}}
        files = [_file("a.py")]
        on = svc.render_prompt("acme-corp/app", pr, files, "diff", "agent", comments_excluded=True)
        self.assertIn("do not report on comment text", on)
        self.assertIn("doctests", on)
        self.assertIn("A security problem in a comment is still reported", on)
        off = svc.render_prompt("acme-corp/app", pr, files, "diff", "agent")
        self.assertNotIn("leave comments out", off)


class _Response(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RepositoryFileTest(unittest.TestCase):
    def _client(self):
        # No gh login on CI: the constructor must not ask gh for a token.
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="token"):
            client = svc.GitHubClient("acme-corp/app")
        client._auth_token = lambda: "token"  # type: ignore[assignment]
        return client

    def test_reads_the_raw_file_at_a_ref_and_none_when_absent(self) -> None:
        seen = []

        def urlopen(request, timeout=None):
            seen.append((request.full_url, request.get_header("Accept")))
            if "missing" in request.full_url:
                raise svc.urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
            return _Response(b'{"exclude_comments": true}')

        with mock.patch.object(svc.urllib.request, "urlopen", urlopen):
            client = self._client()
            self.assertEqual(client.repository_file(".github/rol.config", "abc"), '{"exclude_comments": true}')
            self.assertIsNone(client.repository_file("missing", "abc"))
        self.assertEqual(seen[0], ("https://api.github.com/repos/acme-corp/app/contents/.github/rol.config?ref=abc",
                                   "application/vnd.github.raw+json"))

    def test_a_missing_base_commit_is_not_a_missing_file(self) -> None:
        def urlopen(request, timeout=None):
            raise svc.urllib.error.HTTPError(request.full_url, 404, "Not Found", {},
                                             io.BytesIO(b'{"message": "No commit found for the ref abc"}'))

        with mock.patch.object(svc.urllib.request, "urlopen", urlopen):
            with self.assertRaisesRegex(svc.ServiceError, "No commit found"):
                self._client().repository_file(".github/rol.config", "abc")

    def test_a_body_cut_short_is_a_passing_failure(self) -> None:
        response = _Response(b'{"exclude')
        response.headers = {"Content-Length": "40"}
        with mock.patch.object(svc.urllib.request, "urlopen", lambda request, timeout=None: response):
            with self.assertRaisesRegex(svc.ServiceError, "cut short") as caught:
                self._client().repository_file(".github/rol.config", "abc")
        self.assertTrue(caught.exception.transport_error)

    def test_stops_reading_past_the_size_limit(self) -> None:
        reads = []

        class Big(_Response):
            def read(self, size=-1):
                reads.append(size)
                return super().read(size)

        with mock.patch.object(svc.urllib.request, "urlopen", lambda request, timeout=None: Big(b"x" * 200000)):
            with self.assertRaisesRegex(svc.ServiceError, "larger than 65,536 bytes"):
                self._client().repository_file(".github/rol.config", "abc")
        self.assertEqual(reads, [65537], "never the whole body")


if __name__ == "__main__":
    unittest.main()
