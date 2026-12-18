"""A repository's own .github/rol.config: generated code and comment-only lines left out of the review."""

from __future__ import annotations

import http.client
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import review_scope as scope
from code_review_service import service as svc


def _file(name: str, patch: str = "@@ -1,1 +1,2 @@\n context\n+added\n", **extra) -> dict:
    return {"filename": name, "status": "modified", "additions": 1, "deletions": 0, "changes": 1, "patch": patch, **extra}


CS_PATCH = "\n".join([
    "@@ -10,4 +10,12 @@ class A",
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
            # Brackets after the root value are not nesting: json.loads reports the extra data.
            ("{} " + "[" * 101 + "]" * 101, "not valid JSON"),
            ("null " + "[" * 101 + "]" * 101, "not valid JSON"),
        ):
            with self.subTest(text=text[:40]), self.assertRaisesRegex(ValueError, why):
                scope.parse_repo_config(text)


class NestingTest(unittest.TestCase):
    def test_depth_is_read_from_the_text(self) -> None:
        # Brackets inside strings, escaped quotes and backslashes included, are not nesting.
        self.assertFalse(scope.json_text_deeper_than('{"generated": ["[[[{{\\"[["]}', 2))
        self.assertFalse(scope.json_text_deeper_than('{"generated": ["a\\\\", "[[["]}', 2))
        self.assertTrue(scope.json_text_deeper_than('{"g": ["a\\\\"], "h": [[1]]}', 2))
        # An escape skips the next character, not the next bracket or quote: "\n" ends at its quote.
        self.assertTrue(scope.json_text_deeper_than(r'{"g": ["a\n"], "h": [[1]]}', 2))

    def test_an_unterminated_string_full_of_escaped_quotes_is_one_linear_pass(self) -> None:
        text = '{"_n": "' + '\\"' * 30000  # 60,000 characters, never closed
        # CPU time, not wall time: a busy runner must not fail this. One pass takes
        # milliseconds; a rescan per quote takes minutes. The scan and json.loads, both.
        started = time.process_time()
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            scope.parse_repo_config(text)
        self.assertLess(time.process_time() - started, 2.0)

    def test_the_limit_is_100_levels_at_the_repository_config(self) -> None:
        def nested(levels: int) -> str:
            return '{"_n": ' + "[" * (levels - 1) + "]" * (levels - 1) + ', "exclude_comments": true}'

        self.assertEqual({"exclude_comments": True}, scope.parse_repo_config(nested(100)))
        # Refused before the decoder runs: on 3.14+ it would build values of any depth.
        with mock.patch.object(scope.json, "loads", wraps=json.loads) as loads:
            # JSON whitespace before the root is skipped, not taken for a scalar root.
            with self.assertRaisesRegex(ValueError, "nested too deeply"):
                scope.parse_repo_config("\n \t\r" + nested(101))
            # A member a later duplicate key replaces still counts.
            with self.assertRaisesRegex(ValueError, "nested too deeply"):
                # 101 levels: past the limit, below the recursion limit of the decoders up to 3.13.
                scope.parse_repo_config('{"_n": ' + "[" * 100 + "]" * 100 + ', "_n": [], "exclude_comments": true}')
        loads.assert_not_called()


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
        # The repository's globs name the same paths: the secret and the operator's exclusion still win.
        settings = scope.settings_for(config, "acme-corp/app", {"generated": [".env", "internal/**", "src/**"]})
        self.assertEqual(scope.file_reason(_file(".env"), settings), scope.SECRET)
        self.assertEqual(scope.file_reason(_file("internal/x.py"), settings), scope.CONFIGURED)
        self.assertEqual(scope.file_reason(_file("src/a.py"), settings), scope.GENERATED)

    def test_the_operator_s_categories_beat_the_repository_s_generated_globs(self) -> None:
        # The operator reviews generated code for this repository: its globs leave nothing out.
        config = {"review_scope": {"exclude_categories": ["documentation", "vendored"]}}
        settings = scope.settings_for(config, "acme-corp/app", {"generated": ["src/**"]})
        self.assertIsNone(scope.file_reason(_file("src/handwritten.cs"), settings))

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

    def __init__(self, files: list[dict], rol_config: str | None = None, fail: Exception | None = None,
                 merge_base: str = "b" * 40) -> None:
        self.files = files
        self.repository_file = mock.Mock(return_value=rol_config, side_effect=fail)
        self.merge_base = mock.Mock(return_value=merge_base)
        self.reviews: list[tuple[str, list]] = []

    def bot_login(self):
        return "review-of-legends-bot"

    def list_files(self, number):
        return self.files

    def create_review(self, number, commit_id, body, comments, event="COMMENT"):
        self.reviews.append((body, comments))
        return {"id": 1}

    def upsert_issue_comment(self, number, marker, body):
        return {"id": 2}

    def create_commit_status(self, sha, state, description, target_url="", context=""):
        pass


class ReviewPrRepoConfigTest(unittest.TestCase):
    BASE = "b" * 40

    def run_review(self, client: _Client, extra: dict | None = None, state: dict | None = None,
                   real_agent: bool = False) -> list[dict]:
        """``seen`` holds what each fake agent got; with ``real_agent`` the real run_agent runs."""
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
                    mock.patch.object(svc, "run_agent", svc.run_agent if real_agent else fake_run_agent):
                svc.review_pr(client, config, ROOT / "config" / "reviewer.json", pr,
                              state if state is not None else {"reviewed": {}})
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
        client.repository_file.assert_called_once_with(".github/rol.config", self.BASE)  # never the head
        self.assertEqual(seen[0]["not_read"], {"ApiClient/Generated/Client.cs": scope.GENERATED})
        self.assertNotIn("class C {}", seen[0]["diff"], "a generated file's patch is not sent")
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
        # The switch changes the prompt only: the agents' diff is the same either way.
        on = self.run_review(_Client(self.files(), rol_config=json.dumps({"exclude_comments": True})))
        self.assertTrue(on[0]["comments_excluded"])
        self.assertEqual(on[0]["diff"], seen[0]["diff"])

    def test_the_agent_s_prompt_carries_the_comment_rule_and_the_same_diff(self) -> None:
        # The real run_agent and render_prompt, up to the runner command.
        prompts: list[str] = []
        real_run_command = svc.run_command

        def run_command(args, **kwargs):
            if list(args[:1]) != ["true"]:
                return real_run_command(args, **kwargs)  # not the agent runner (git, say)
            prompts.append(Path(args[1]).read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(args, 0, json.dumps({"summary": "ok", "findings": []}), "")

        # The directive is a line of the hunk: its count says 13 new lines.
        patch = CS_PATCH.replace("+10,12", "+10,13") + "\n+// @ts-ignore"
        files = [_file("src/A.cs", patch=patch, additions=10, deletions=1)]
        runner = {"agent_runner": {"command": ["true", "{prompt_file}"]}}
        with mock.patch.object(svc, "run_command", run_command):
            for rol in ({"exclude_comments": True}, {"exclude_comments": False}):
                self.run_review(_Client(files, rol_config=json.dumps(rol)), extra=runner, real_agent=True)
        on, off = prompts
        self.assertIn("do not report on comment text", on)
        self.assertNotIn("do not report on comment text", off)
        diff_on, diff_off = (prompt[prompt.index("@@ -10,4 +10,13 @@"):] for prompt in (on, off))
        for line in ("+// @ts-ignore", "a trailing comment stays", "+  /* block", "-// old comment"):
            self.assertIn(line, diff_on)
        self.assertEqual(diff_on, diff_off, "the diff and everything after it are the same")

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
        # GitHubClient.repository_file stops reading past the limit and raises (RepositoryFileTest).
        big = _Client(self.files(), fail=svc.ServiceError(".github/rol.config is larger than 65,536 bytes"))
        self.run_review(big)
        self.assertIn("could not be read, so it was not used: `.github/rol.config is larger than 65,536 bytes`",
                      big.reviews[0][0])
        refused = svc.ServiceError("GitHub API GET failed: 403 Resource not accessible by integration")
        refused.status_code = 403  # type: ignore[attr-defined]
        broken = _Client(self.files(), fail=refused)
        self.run_review(broken)
        self.assertIn("could not be read, so it was not used", broken.reviews[0][0])

    def test_a_passing_failure_fails_the_attempt_instead_of_reviewing_with_another_scope(self) -> None:
        errors = []
        for status, transport, text in ((502, False, "failed"), (None, True, "failed"), (429, False, "slow down"),
                                        (403, False, "API rate limit exceeded"),
                                        (403, False, "You have triggered an abuse detection mechanism"),
                                        (404, False, '{"message":"No commit found for the ref abc"}')):
            error = svc.ServiceError(f"GitHub API GET failed: {status} {text}")
            error.status_code = status  # type: ignore[attr-defined]
            error.transport_error = transport  # type: ignore[attr-defined]
            errors.append(error)
        errors.append(http.client.IncompleteRead(b"{", 40))  # a body cut short
        for error in errors:
            client = _Client(self.files(), fail=error)
            state: dict = {"reviewed": {}}
            with self.subTest(error=repr(error)[:60]):
                with self.assertRaises(type(error)) as caught:
                    self.run_review(client, state=state)
                self.assertIs(caught.exception, error)
                self.assertEqual(client.reviews, [], "nothing posted: the poll loop retries the attempt")
                self.assertEqual(state["reviewed"], {}, "the head is not recorded as reviewed")

    def test_a_generator_notice_the_base_branch_removed_since_the_fork_does_not_hide_the_file(self) -> None:
        # GitHub's patch is three-dot: its old side is the merge base. The notice there says nothing
        # about the base branch now, so the file is reviewed unless the two are the same commit.
        patch = "@@ -1,3 +1,4 @@\n // <auto-generated />\n using System;\n class A {\n+if (user.IsAdmin) return true;"
        # A file the pull request adds with the notice has no old side to doubt: it stays generated.
        added = _file("src/New.g.cs", patch="@@ -0,0 +1,2 @@\n+// <auto-generated />\n+class Fresh {}", status="added")
        # A deleted file's notice is on the old side only, the fork point's: doubted like an edit.
        removed = _file("src/Old.cs", patch="@@ -1,2 +0,0 @@\n-// <auto-generated />\n-class Gone {}", status="removed",
                        additions=0, deletions=2)
        # A file a generated glob names stays out whatever its patch's old side says.
        named = _file("ApiClient/Generated/Client.cs", patch=patch.replace("IsAdmin", "IsOwner"))
        files = [_file("src/Foo.cs", patch=patch), _file("src/B.cs"), added, removed, named]
        rol = json.dumps({"generated": ["ApiClient/Generated/**"]})
        forked = _Client(files, rol_config=rol, merge_base="a" * 40)
        seen = self.run_review(forked)
        forked.merge_base.assert_called_once_with(self.BASE, "abcdef1234567890")
        self.assertIn("+if (user.IsAdmin) return true;", seen[0]["diff"])
        self.assertIn("-class Gone {}", seen[0]["diff"])
        self.assertNotIn("IsOwner", seen[0]["diff"])
        self.assertEqual(seen[0]["not_read"], {"src/New.g.cs": scope.GENERATED, "ApiClient/Generated/Client.cs": scope.GENERATED})
        self.assertNotIn("class Fresh {}", seen[0]["diff"])
        up_to_date = _Client(files, rol_config=rol, merge_base=self.BASE)
        seen = self.run_review(up_to_date)
        self.assertEqual(seen[0]["not_read"], {"src/Foo.cs": scope.GENERATED, "src/New.g.cs": scope.GENERATED,
                                               "src/Old.cs": scope.GENERATED, "ApiClient/Generated/Client.cs": scope.GENERATED})
        # A deleted file alone asks for the merge base too.
        only_deleted = _Client([removed, _file("src/B.cs")], merge_base="a" * 40)
        seen = self.run_review(only_deleted)
        only_deleted.merge_base.assert_called_once()
        self.assertIn("-class Gone {}", seen[0]["diff"])
        # A compare answer without a merge base is not the base either.
        unnamed = _Client(files, rol_config=rol, merge_base="")
        self.assertIn("+if (user.IsAdmin) return true;", self.run_review(unnamed)[0]["diff"])
        # The pull request names no base commit: there is nothing to compare the fork point with, so
        # no compare call is made and the notice alone hides nothing.
        unnamed_base = _Client(files, merge_base="")
        with mock.patch.object(self, "BASE", ""):
            seen = self.run_review(unnamed_base)
        unnamed_base.merge_base.assert_not_called()
        self.assertIn("+if (user.IsAdmin) return true;", seen[0]["diff"])
        # A rate limit on the compare call fails the attempt: the review could not be posted under it.
        for text in ("API rate limit exceeded", "You have triggered an abuse detection mechanism"):
            limited = svc.ServiceError("GitHub API GET failed: 403 " + text)
            limited.status_code = 403  # type: ignore[attr-defined]
            throttled = _Client(files, rol_config=rol)
            throttled.merge_base.side_effect = limited
            with self.subTest(text=text), self.assertRaises(svc.ServiceError):
                self.run_review(throttled)
            self.assertEqual(throttled.reviews, [])
        # An unknown merge base is not the base either.
        unknown = _Client(files)
        down = svc.ServiceError("GitHub API GET failed: 502")
        down.status_code = 502  # type: ignore[attr-defined]  # as the client raises it: not a rate limit
        unknown.merge_base.side_effect = down
        self.assertIn("+if (user.IsAdmin) return true;", self.run_review(unknown)[0]["diff"])
        # Asked only when a notice alone leaves an existing file out: not for a plain PR, and not for
        # a new file with the notice or an existing one a generated glob names.
        plain = _Client(self.files())
        self.run_review(plain)
        plain.merge_base.assert_not_called()
        globbed = _Client([added, named, _file("src/B.cs")], rol_config=rol, merge_base="a" * 40)
        seen = self.run_review(globbed)
        globbed.merge_base.assert_not_called()
        self.assertEqual(seen[0]["not_read"], {"src/New.g.cs": scope.GENERATED, "ApiClient/Generated/Client.cs": scope.GENERATED})

    def test_the_approval_reads_the_scope_at_the_pull_request_s_new_base(self) -> None:
        new_base = "e" * 40
        client = _Client([_file("src/A.cs", patch=CS_PATCH, additions=9, deletions=1)])
        files_at = lambda path, ref: '{"exclude_comments": true}' if ref == new_base else None  # noqa: E731
        client.repository_file.side_effect = files_at
        with mock.patch.object(svc.approver, "settle", return_value="") as settle:
            self.run_review(client)
        settled = settle.call_args.kwargs
        self.assertEqual(settled["scope_base"], self.BASE)
        self.assertNotIn("reviewed_base", settled, "an approval rests on GitHub's own patches, never on a base")
        holds = settled["scope_holds"]
        self.assertFalse(holds(new_base), "the file the new base adds changes the scope")
        client.repository_file.assert_called_with(".github/rol.config", new_base)
        self.assertTrue(holds("f" * 40), "no file there either: the same scope")
        # A passing failure at the new base is not "a different scope": the callback raises, and the
        # approval retries instead of taking it as a confirmed mismatch.
        down = svc.ServiceError("GitHub API GET failed: 503")
        down.status_code = 503  # type: ignore[attr-defined]
        client.repository_file.side_effect = down
        with self.assertRaises(svc.ServiceError):
            holds("9" * 40)
        client.repository_file.side_effect = files_at
        # The service config overrides exclude_comments for this repository: a new base that only
        # flips that key keeps the scope in effect, through the same callback.
        override = {"review_scope": {"repositories": {"acme-corp/app": {"exclude_comments": False}}}}
        with mock.patch.object(svc.approver, "settle", return_value="") as settle:
            self.run_review(client, extra=override)
        self.assertTrue(settle.call_args.kwargs["scope_holds"](new_base))


class SameRepositoryConfigTest(unittest.TestCase):
    def test_the_same_keys_hold_and_an_unreadable_file_does_not(self) -> None:
        used = {"exclude_comments": True}

        def same(client: _Client, used: dict | None) -> bool:
            return svc.same_repository_config(client, "e" * 40, scope.settings_for({}, "acme-corp/app", used), {})

        self.assertTrue(same(_Client([], rol_config='{"exclude_comments": true}'), used))
        self.assertFalse(same(_Client([], rol_config='{"exclude_comments": false}'), used))
        self.assertFalse(same(_Client([], rol_config=None), used), "removed there")
        self.assertTrue(same(_Client([], rol_config=None), None), "absent at both")
        refused = svc.ServiceError("GitHub API GET failed: 403")
        refused.status_code = 403  # type: ignore[attr-defined]
        self.assertFalse(same(_Client([], fail=refused), None), "unreadable is not the same as absent")
        self.assertFalse(same(_Client([], rol_config="{"), None), "unusable either")

    def test_the_scope_in_effect_is_compared_not_the_file_s_text(self) -> None:
        # The service config sets exclude_comments for this repository: the file's value changes nothing.
        config = {"review_scope": {"repositories": {"acme-corp/app": {"exclude_comments": False}}}}
        used = scope.settings_for(config, "acme-corp/app", {"exclude_comments": True})  # the review's scope
        self.assertTrue(svc.same_repository_config(_Client([], rol_config='{"exclude_comments": false}'),
                                                   "e" * 40, used, config))
        self.assertFalse(svc.same_repository_config(_Client([], rol_config='{"generated": ["x/**"]}'),
                                                    "e" * 40, used, config))


class PromptTest(unittest.TestCase):
    def test_the_prompt_says_comments_are_left_out_only_when_they_are(self) -> None:
        pr = {"number": 1, "title": "t", "body": "", "base": {"ref": "main"}, "head": {"ref": "x"}}
        files = [_file("a.py")]
        on = svc.render_prompt("acme-corp/app", pr, files, "diff", "agent", comments_excluded=True)
        self.assertIn("do not report on comment text", on)
        self.assertIn("doctests", on)
        self.assertIn("A security problem in a comment is still reported", on)
        # Doc prose only people read stays out, even when a tool publishes it; text the program
        # reads at run time (a docopt usage string, an LLM tool description) is code.
        self.assertIn("Documentation prose only people read (Javadoc, docstrings, XML doc comments) stays out", on)
        self.assertIn("docstring text the program reads at run time", on)
        self.assertIn("a docstring used as an LLM tool description or prompt", on)
        self.assertIn("security-scanner suppressions (nosec, trivy:ignore", on)
        self.assertIn("What a program or tool acts on in a comment", on)
        self.assertNotIn("Anything a tool or compiler reads", on)
        off = svc.render_prompt("acme-corp/app", pr, files, "diff", "agent")
        self.assertNotIn("leave comments out", off)


class _Response(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.headers = {}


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

    def test_a_missing_base_commit_fails_the_config_read_and_a_missing_file_does_not(self) -> None:
        # Through the real client: GitHub's 404 for a ref it cannot find re-raises (the attempt is
        # retried), and its 404 for an absent file reads as no file.
        def not_found(message):
            return svc.urllib.error.HTTPError("https://api.github.com", 404, "Not Found", {},
                                              io.BytesIO(json.dumps({"message": message}).encode("utf-8")))

        with mock.patch.object(svc.urllib.request, "urlopen", side_effect=not_found("No commit found for the ref abc")):
            with self.assertRaisesRegex(svc.ServiceError, "No commit found"):
                svc.read_repository_config(self._client(), "a" * 40)
        with mock.patch.object(svc.urllib.request, "urlopen", side_effect=not_found("Not Found")):
            self.assertEqual((None, ""), svc.read_repository_config(self._client(), "a" * 40))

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

    def test_the_merge_base_comes_from_a_compare_page_without_files(self) -> None:
        # Page 2 of a one-commit comparison is empty and still names the merge base; an answer
        # without one, or naming a ref instead of a full object ID, gives "" (the caller then
        # reviews the files). base_commit is a decoy.
        for named, expected in (("b" * 40, "b" * 40), ("9e" * 20, "9e" * 20), ("main", ""), ("", "")):
            body = {"base_commit": {"sha": "f" * 40}}
            if named:
                body["merge_base_commit"] = {"sha": named}
            response = _Response(json.dumps(body).encode("utf-8"))
            with self.subTest(merge_base=named[:4]), \
                    mock.patch.object(svc.urllib.request, "urlopen", return_value=response) as urlopen:
                self.assertEqual(expected, self._client().merge_base("b" * 40, "h" * 40))
            urlopen.assert_called_once()
            self.assertEqual("https://api.github.com/repos/acme-corp/app/compare/%s...%s?per_page=1&page=2"
                             % ("b" * 40, "h" * 40), urlopen.call_args.args[0].full_url)

    def test_a_rate_limited_compare_call_fails_the_merge_base_check(self) -> None:
        # Through the real client: GitHub's 403 rate-limit answer keeps its status and wording, so the
        # merge-base check re-raises it (the attempt is retried) instead of reviewing more.
        throttled = svc.urllib.error.HTTPError(
            "https://api.github.com", 403, "Forbidden", {},
            io.BytesIO(b'{"message": "API rate limit exceeded for installation ID 1."}'))
        with mock.patch.object(svc.urllib.request, "urlopen", side_effect=throttled):
            with self.assertRaisesRegex(svc.ServiceError, "rate limit") as caught:
                svc.patches_start_at_base(self._client(), "b" * 40, "h" * 40, 5)
        self.assertEqual(caught.exception.status_code, 403)

    def test_the_limit_is_in_bytes_not_characters(self) -> None:
        # 21,845 Hangul syllables (3 bytes each) plus one byte: 65,536 bytes, far fewer characters.
        at_limit = ("가" * 21845 + "x").encode("utf-8")
        self.assertEqual(len(at_limit), 65536)
        with mock.patch.object(svc.urllib.request, "urlopen", lambda request, timeout=None: _Response(at_limit)):
            self.assertEqual(self._client().repository_file(".github/rol.config", "abc"), at_limit.decode("utf-8"))
        with mock.patch.object(svc.urllib.request, "urlopen", lambda request, timeout=None: _Response(at_limit + b"x")):
            with self.assertRaisesRegex(svc.ServiceError, "larger than 65,536 bytes"):
                self._client().repository_file(".github/rol.config", "abc")


if __name__ == "__main__":
    unittest.main()
