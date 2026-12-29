"""Model aliases (astra, sol, grok): chosen by name, run as the newest catalog id.

An alias in the model policy, an agent's model or a retry is resolved once per
attempt against llmux's catalog; the runner gets the id, and the PR, the
attempt record and the dashboard name that id with the alias beside it. The
Claude aliases (fable, opus, sonnet) are listed but never run.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import service as svc
from tests.orchestration import everyone_reviews as setUpModule, reviews_end as tearDownModule  # noqa: F401

# The llmux catalog of 2026-12-14, ids only (GET /llmux/models).
CATALOG = [
    "claude-fable-5-2[1m]", "claude-fable-5-1[1m]", "claude-opus-5-5[1m]", "claude-opus-5-5", "claude-opus-5[1m]",
    "claude-sonnet-5-5[1m]", "claude-sonnet-5[1m]",
    "gpt-6.3-astra[1m]", "gpt-6.3-astra", "gpt-6.2-sol[1m]", "gpt-6.2-sol", "gpt-6.2-astra[1m]", "gpt-6.2-astra",
    "gpt-6.1-sol[1m]", "gpt-6.1-sol", "gpt-6-astra[1m]", "gpt-6-sol[1m]", "gpt-5.6-sol[1m]",
    "grok-4.7", "grok-4.7[1m]", "grok-4.6", "grok-4.5", "or-free",
]
RUNNER = {"command": ["r", "--base-url", "http://llmux.test/", "{model_policy_args}"]}


class NewestAliasTargetTest(unittest.TestCase):
    def test_each_alias_names_the_newest_model_of_its_family(self) -> None:
        self.assertEqual({entry["alias"]: svc.newest_alias_target(entry, CATALOG) for entry in svc.MODEL_ALIASES}, {
            "astra": "gpt-6.3-astra[1m]",
            "sol": "gpt-6.2-sol[1m]",
            "grok": "grok-4.7",
            "fable": "claude-fable-5-2[1m]",
            "opus": "claude-opus-5-5[1m]",
            "sonnet": "claude-sonnet-5-5[1m]",
        })

    def test_versions_compare_as_numbers_part_by_part(self) -> None:
        astra = svc.model_alias("astra")
        self.assertEqual(svc.newest_alias_target(astra, ["gpt-6.9-astra[1m]", "gpt-6.10-astra[1m]", "gpt-6-astra[1m]"]),
                         "gpt-6.10-astra[1m]")
        self.assertEqual(svc.newest_alias_target(astra, ["gpt-6-astra[1m]", "gpt-7-astra[1m]", "gpt-6.3-astra[1m]"]),
                         "gpt-7-astra[1m]")

    def test_a_newer_model_without_the_1m_window_is_not_picked_for_astra_or_sol(self) -> None:
        self.assertEqual(svc.newest_alias_target(svc.model_alias("sol"), ["gpt-6.3-sol", "gpt-6.2-sol[1m]"]), "gpt-6.2-sol[1m]")
        self.assertIsNone(svc.newest_alias_target(svc.model_alias("astra"), ["gpt-6.3-astra", "gpt-6.3-astra-mini[1m]"]))

    def test_grok_takes_the_plain_id_not_its_1m_variant(self) -> None:
        self.assertEqual(svc.newest_alias_target(svc.model_alias("grok"), ["grok-4.7[1m]", "grok-4.6", "grok-code-1"]), "grok-4.6")

    def test_an_id_the_policy_validator_rejects_is_never_picked(self) -> None:
        # 5,000 digits would make int() raise (Python's integer-string limit) and abort the attempt.
        hostile = "gpt-" + "9" * 5000 + "-sol[1m]"
        self.assertEqual(svc.newest_alias_target(svc.model_alias("sol"), [hostile, "gpt-6.2-sol[1m]"]), "gpt-6.2-sol[1m]")

    def test_an_id_is_not_an_alias(self) -> None:
        for name in ("gpt-6.2-sol[1m]", "Sol", "grok-4.7", "", None):
            self.assertIsNone(svc.model_alias(name))


class AliasValidationTest(unittest.TestCase):
    def test_usable_aliases_pass_the_policy_validator(self) -> None:
        policy = svc.validate_model_policy({"model": "sol", "effort": "xhigh", "fallback_models": ["grok", "astra"]})
        self.assertEqual(policy, {"model": "sol", "effort": "xhigh", "fallback_models": ["grok", "astra"]})

    def test_claude_aliases_are_refused_everywhere_a_model_is_named(self) -> None:
        for alias in ("fable", "opus", "sonnet", " Opus "):
            with self.subTest(alias=alias):
                self.assertEqual(svc.model_usable(alias), (False, svc.UNUSABLE_MODEL_REASON))
                with self.assertRaises(ValueError) as caught:
                    svc.validate_model_policy({"model": "sol", "fallback_models": [alias]})
                self.assertIn("Claude models are not available", str(caught.exception))
                with self.assertRaises(ValueError):
                    svc.validate_model_id(alias, "model")


class ResolveModelAliasesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = {"agent_runner": RUNNER}
        self.fetched: list = []

    def fetch(self, url):
        self.fetched.append(url)
        return CATALOG

    def test_policy_and_agent_models_become_ids_with_the_alias_recorded(self) -> None:
        policy = {"model": "sol", "effort": "xhigh", "fallback_models": ["grok"], "source": "dashboard"}
        resolved, agents = svc.resolve_model_aliases(self.config, policy, {"server-architect": "astra", "tests": "gpt-6.1-sol[1m]"}, fetch=self.fetch)
        self.assertEqual(self.fetched, ["http://llmux.test"])
        self.assertEqual(resolved, {
            "model": "gpt-6.2-sol[1m]", "effort": "xhigh", "fallback_models": ["grok-4.7"], "source": "dashboard",
            "aliases": {"gpt-6.2-sol[1m]": "sol", "grok-4.7": "grok", "gpt-6.3-astra[1m]": "astra"},
        })
        self.assertEqual(agents, {"server-architect": "gpt-6.3-astra[1m]", "tests": "gpt-6.1-sol[1m]"})
        self.assertEqual(policy["model"], "sol", "the caller's policy is never changed")

    def test_the_same_saved_alias_follows_an_llmux_update_on_the_next_attempt(self) -> None:
        """The contract: nobody edits the policy; llmux adds a model; the next review runs it."""
        saved = {"model": "sol", "effort": "xhigh", "fallback_models": ["grok"], "source": "dashboard"}
        before, _ = svc.resolve_model_aliases(self.config, saved, {"server-architect": "astra"}, fetch=lambda _url: CATALOG)
        updated = CATALOG + ["gpt-6.4-sol[1m]", "gpt-6.4-sol", "gpt-7-astra[1m]", "grok-5"]
        after, agents = svc.resolve_model_aliases(self.config, saved, {"server-architect": "astra"}, fetch=lambda _url: updated)
        self.assertEqual((before["model"], before["fallback_models"]), ("gpt-6.2-sol[1m]", ["grok-4.7"]))
        self.assertEqual((after["model"], after["fallback_models"]), ("gpt-6.4-sol[1m]", ["grok-5"]))
        self.assertEqual(agents, {"server-architect": "gpt-7-astra[1m]"})
        self.assertEqual(saved["model"], "sol", "the saved policy still names the alias")

    def test_a_ladder_of_ids_never_asks_llmux(self) -> None:
        policy = {"model": "gpt-6.2-sol[1m]", "effort": "", "fallback_models": ["grok-4.6"]}
        resolved, agents = svc.resolve_model_aliases(self.config, policy, {"a": "grok-4.5"}, fetch=self.fetch)
        self.assertIs(resolved, policy)
        self.assertEqual(agents, {"a": "grok-4.5"})
        self.assertEqual(self.fetched, [])

    def test_an_alias_and_the_id_it_names_count_once(self) -> None:
        policy = {"model": "sol", "effort": "", "fallback_models": ["gpt-6.2-sol[1m]", "grok", "grok-4.7"]}
        resolved, _ = svc.resolve_model_aliases(self.config, policy, {}, fetch=self.fetch)
        self.assertEqual(resolved["model"], "gpt-6.2-sol[1m]")
        self.assertEqual(resolved["fallback_models"], ["grok-4.7"])

    def test_an_unreadable_catalog_sends_the_alias_as_written_and_warns(self) -> None:
        def broken(_url):
            raise OSError("connection refused")

        policy = {"model": "sol", "effort": "", "fallback_models": ["grok-4.6"]}
        with mock.patch.object(svc, "log") as log:
            resolved, agents = svc.resolve_model_aliases(self.config, policy, {"a": "astra"}, fetch=broken)
        self.assertIs(resolved, policy)
        self.assertEqual(agents, {"a": "astra"})
        self.assertIn("model aliases sol, astra not resolved (the llmux model catalog could not be read: connection refused)",
                      log.call_args[0][0])

    def test_a_cut_catalog_response_never_fails_the_attempt(self) -> None:
        def cut(_url):
            raise svc.http.client.IncompleteRead(b"{")

        policy = {"model": "sol", "effort": "", "fallback_models": []}
        with mock.patch.object(svc, "log"):
            resolved, _ = svc.resolve_model_aliases(self.config, policy, {}, fetch=cut)
        self.assertIs(resolved, policy)

    def test_an_alias_without_a_family_member_is_sent_as_written(self) -> None:
        policy = {"model": "sol", "effort": "", "fallback_models": ["grok"]}
        with mock.patch.object(svc, "log") as log:
            resolved, _ = svc.resolve_model_aliases(self.config, policy, {}, fetch=lambda _url: ["gpt-6.2-sol[1m]"])
        self.assertEqual((resolved["model"], resolved["fallback_models"]), ("gpt-6.2-sol[1m]", ["grok"]))
        self.assertEqual(resolved["aliases"], {"gpt-6.2-sol[1m]": "sol"})
        self.assertIn("grok not resolved (no model of that family in the llmux catalog)", log.call_args[0][0])

    def test_no_base_url_means_no_resolution(self) -> None:
        policy = {"model": "sol", "effort": "", "fallback_models": []}
        with mock.patch.object(svc, "log"):
            resolved, _ = svc.resolve_model_aliases({"agent_runner": {"command": ["r", "{model_policy_args}"]}}, policy, {}, fetch=self.fetch)
        self.assertIs(resolved, policy)
        self.assertEqual(self.fetched, [])

    def test_the_equals_spelling_of_the_base_url_counts(self) -> None:
        self.assertEqual(svc.runner_base_url({"agent_runner": {"command": ["r", "--base-url=http://llmux.test/"]}}), "http://llmux.test")
        self.assertEqual(svc.runner_base_url({"agent_runner": {"command": ["r", "--base-url"]}}), "")
        self.assertEqual(svc.runner_base_url({}), "")


class CatalogServer:
    """A real llmux stand-in on 127.0.0.1: serves ``body`` at /llmux/models, optionally a byte at a time."""

    def __init__(self, body: bytes, status: int = 200, trickle_headers: bool = False, trickle_body: bool = False,
                 close: bool = False) -> None:
        import threading
        import time as clock
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.requests: list = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                server.requests.append((self.path, dict(self.headers)))
                connection = "Connection: close\r\n" if close else ""
                head = f"HTTP/1.1 {status} OK\r\nContent-Length: {len(body)}\r\n{connection}X-Pad: {'p' * 2000}\r\n\r\n".encode()
                try:
                    for part, slow in ((head, trickle_headers), (body, trickle_body)):
                        if not slow:
                            self.wfile.write(part)
                            continue
                        for byte in part:
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                            clock.sleep(0.02)
                    self.wfile.flush()
                except OSError:
                    pass  # the client gave up, as it should

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def __enter__(self) -> "CatalogServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def catalog_body(size: int | None = None) -> bytes:
    raw = json.dumps({"models": [{"id": "gpt-6.2-sol[1m]"}, {"id": 3}, "x", {"name": "no id"}]}).encode()
    return raw if size is None else raw + b" " * (size - len(raw))


class FetchModelCatalogTest(unittest.TestCase):
    """fetch_model_catalog_ids against a real HTTP server, through resolve_model_aliases where it matters."""

    POLICY = {"model": "sol", "effort": "", "fallback_models": []}

    def resolve(self, server: CatalogServer):
        config = {"agent_runner": {"command": ["r", f"--base-url={server.url}/"]}}
        return svc.resolve_model_aliases(config, self.POLICY, {})[0]

    def test_ids_are_read_from_the_catalog_path_without_a_key(self) -> None:
        with CatalogServer(catalog_body()) as server:
            self.assertEqual(svc.fetch_model_catalog_ids(server.url), ["gpt-6.2-sol[1m]"])
        path, headers = server.requests[0]
        self.assertEqual(path, "/llmux/models")
        self.assertFalse({"x-api-key", "authorization"} & {key.lower() for key in headers})

    def test_the_size_limit_is_exact_and_an_oversized_catalog_keeps_the_alias(self) -> None:
        with mock.patch.object(svc, "MODEL_CATALOG_MAX_BYTES", 100), mock.patch.object(svc, "log") as log:
            with CatalogServer(catalog_body(100)) as server:
                self.assertEqual(self.resolve(server)["model"], "gpt-6.2-sol[1m]")
            with CatalogServer(catalog_body(101)) as server:
                self.assertIs(self.resolve(server), self.POLICY)
        self.assertIn("exceeded the size limit", log.call_args[0][0])

    def test_a_body_sent_a_byte_at_a_time_is_cut_at_the_deadline(self) -> None:
        self.assert_cut(CatalogServer(catalog_body(4000), trickle_body=True))

    def test_headers_sent_a_byte_at_a_time_are_cut_at_the_deadline(self) -> None:
        self.assert_cut(CatalogServer(catalog_body(), trickle_headers=True))

    def test_a_closing_response_sent_a_byte_at_a_time_is_cut_at_the_deadline(self) -> None:
        # With "Connection: close" the response owns the socket; the deadline must still close it.
        self.assert_cut(CatalogServer(catalog_body(4000), trickle_body=True, close=True))

    def assert_cut(self, server: CatalogServer) -> None:
        """Each byte arrives well inside the socket timeout; only the wall-clock deadline can stop it."""
        import threading
        import time as clock

        with server, mock.patch.object(svc, "MODEL_CATALOG_TIMEOUT_SECONDS", 0.5), mock.patch.object(svc, "log") as log:
            started = clock.monotonic()
            resolved = self.resolve(server)
            elapsed = clock.monotonic() - started
            # The exchange itself stops too: its socket is shut down, so the worker ends.
            for _ in range(40):
                if not any(thread.name == "llmux-model-catalog" for thread in threading.enumerate()):
                    break
                clock.sleep(0.05)
            lingering = [thread.name for thread in threading.enumerate() if thread.name == "llmux-model-catalog"]
        # Sending everything would take 40s or more; the deadline cuts it after about 0.5s.
        self.assertIs(resolved, self.POLICY)
        self.assertLess(elapsed, 3)
        self.assertIn("took over 0.5s", log.call_args[0][0])
        self.assertEqual(lingering, [])

    def test_an_error_status_or_a_bad_shape_keeps_the_alias(self) -> None:
        for server in (CatalogServer(b"{}", status=503), CatalogServer(b'{"models": {}}'), CatalogServer(b"not json")):
            with self.subTest(), server, mock.patch.object(svc, "log") as log:
                self.assertIs(self.resolve(server), self.POLICY)
            self.assertIn("could not be read", log.call_args[0][0])

    def test_deeply_nested_json_counts_as_an_unreadable_catalog(self) -> None:
        with mock.patch.object(svc, "MODEL_CATALOG_MAX_BYTES", 300000), CatalogServer(b"[" * 100000 + b"]" * 100000) as server:
            with self.assertRaises(ValueError):
                svc.fetch_model_catalog_ids(server.url)

    def test_the_catalog_depth_limit_is_100_levels_and_counts_replaced_members(self) -> None:
        def catalog(levels: int) -> bytes:
            # {"models": [{"id": "m", "x": [[...]]}]}: 3 levels plus the nested lists.
            return b'{"models": [{"id": "m", "x": ' + b"[" * (levels - 3) + b"]" * (levels - 3) + b"}]}"

        with CatalogServer(catalog(100)) as server:
            self.assertEqual(["m"], svc.fetch_model_catalog_ids(server.url))
        wide = b'{"models": [' + b",".join(b'{"id": "m%d"}' % i for i in range(150)) + b"]}"
        with CatalogServer(wide) as server:
            self.assertEqual(["m%d" % i for i in range(150)], svc.fetch_model_catalog_ids(server.url))
        # 101 levels in a member a duplicate key replaces: past the limit, below old decoders' recursion limit.
        for body in (catalog(101), b'{"models": ' + b"[" * 100 + b"]" * 100 + b', "models": []}'):
            with self.subTest(body=body[:40]), CatalogServer(body) as server:
                # Refused before the decoder runs: on 3.14+ it would build values of any depth.
                with mock.patch.object(svc.json, "loads", wraps=json.loads) as loads:
                    with self.assertRaisesRegex(ValueError, "nested too deeply"):
                        svc.fetch_model_catalog_ids(server.url)
                loads.assert_not_called()

    def test_a_worker_that_connects_after_the_deadline_closes_its_own_socket(self) -> None:
        import threading
        import time as clock

        release = threading.Event()
        sockets: list = []
        real_connect = svc.http.client.HTTPConnection.connect

        def slow_connect(connection):
            release.wait(5)  # connecting outlasts the deadline
            real_connect(connection)
            sockets.append(connection.sock)

        with CatalogServer(catalog_body(4000), trickle_body=True) as server, \
             mock.patch.object(svc, "MODEL_CATALOG_TIMEOUT_SECONDS", 0.3), \
             mock.patch.object(svc.http.client.HTTPConnection, "connect", slow_connect):
            with self.assertRaises(TimeoutError):
                svc.fetch_model_catalog_ids(server.url)
            release.set()
            for _ in range(40):
                if not any(thread.name == "llmux-model-catalog" for thread in threading.enumerate()):
                    break
                clock.sleep(0.05)
            self.assertFalse(any(thread.name == "llmux-model-catalog" for thread in threading.enumerate()))
        self.assertEqual(len(sockets), 1, "the worker did connect, after the caller gave up")
        self.assertEqual(server.requests, [], "and sent nothing")

    def test_a_base_url_that_is_not_http_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            svc.fetch_model_catalog_ids("file:///etc")


class AliasReportingTest(unittest.TestCase):
    POLICY = {
        "model": "gpt-6.2-sol[1m]", "effort": "xhigh", "fallback_models": ["grok-4.7"], "source": "config",
        "agent_models": {"server-architect": "gpt-6.3-astra[1m]"},
        "aliases": {"gpt-6.2-sol[1m]": "sol", "grok-4.7": "grok", "gpt-6.3-astra[1m]": "astra"},
    }

    def test_the_policy_line_names_the_id_that_ran_and_the_alias_beside_it(self) -> None:
        self.assertEqual(
            svc.describe_model_policy(self.POLICY),
            "`gpt-6.2-sol[1m]` (alias `sol`) (effort xhigh) → `grok-4.7` (alias `grok`) · source: config"
            " · agent models: server-architect → `gpt-6.3-astra[1m]` (alias `astra`)",
        )

    def test_the_attempt_record_keeps_the_aliases(self) -> None:
        record = svc.llm_record(self.POLICY, [])
        self.assertEqual(record["policy"]["model"], "gpt-6.2-sol[1m]")
        self.assertEqual(record["policy"]["aliases"], self.POLICY["aliases"])
        self.assertNotIn("aliases", svc.llm_record({"model": "grok-4.6", "fallback_models": []}, [])["policy"])


class ReviewRunsResolvedIdsTest(unittest.TestCase):
    """review_pr end to end: every runner gets ids, the PR and the attempt name them."""

    def test_a_pinned_retry_ignores_the_aliased_agent_models_and_never_asks_llmux(self) -> None:
        from code_review_service import dashboard_execution as dx_mod
        from tests.test_dashboard_integration import FakeClient, FakeStore

        store = FakeStore()
        recorder = dx_mod.DashboardRecorder(store, logger=lambda message: None)
        seen: dict = {}
        fetched: list = []
        config = {
            "agents": [{"id": "a", "prompt_path": "x"}],
            "agent_runner": RUNNER,
            "model_policy": {"model": "sol", "effort": "xhigh", "fallback_models": ["grok"]},
            "min_successful_agents": 0, "max_review_comments": 30, "max_diff_chars": 180000,
            "progress_comment": {"enabled": True}, "approval": {"enabled": False}, "executive_summary": {"enabled": False},
        }
        with tempfile.TemporaryDirectory() as tmp:
            config["work_dir"] = str(Path(tmp) / "work")
            pr = {"number": 3, "head": {"sha": "abc123456789"}, "base": {"sha": "b" * 12}, "title": "t", "body": "",
                  "user": {"login": "x"}, "html_url": "u"}
            with mock.patch.object(svc, "run_agent", lambda agent, *a, **k: seen.setdefault(agent["id"], k.get("policy")) and {
                     "agent": agent["id"], "summary": "ok", "findings": []}), \
                 mock.patch.object(svc, "resolve_agent_settings", lambda *a, **k: {"a": {"required": False, "prompt": None, "model": "astra"}}), \
                 mock.patch.object(svc, "fetch_model_catalog_ids", lambda url: fetched.append(url) or CATALOG), \
                 mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
                 mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""):
                svc.review_pr(FakeClient(), config, Path(tmp) / "config" / "reviewer.json", pr, {"reviewed": {}}, recorder=recorder,
                              model_policy={"model": "grok-4.6", "effort": "", "fallback_models": []})
        self.assertEqual(fetched, [])
        self.assertEqual((seen["a"]["model"], seen["a"]["fallback_models"]), ("grok-4.6", []))
        recorded = store.runs["run-1"]["llm"]["policy"]
        self.assertEqual((recorded["model"], recorded["source"]), ("grok-4.6", "request"))
        self.assertNotIn("aliases", recorded)

    def test_a_retry_that_pins_an_alias_runs_its_newest_model_on_every_agent(self) -> None:
        from code_review_service import dashboard_execution as dx_mod
        from tests.test_dashboard_integration import FakeClient, FakeStore

        store = FakeStore()
        recorder = dx_mod.DashboardRecorder(store, logger=lambda message: None)
        seen: dict = {}
        config = {
            "agents": [{"id": "a", "prompt_path": "x"}, {"id": "b", "prompt_path": "x"}],
            "agent_runner": RUNNER,
            "model_policy": {"model": "sol", "effort": "xhigh", "fallback_models": ["grok"]},
            "min_successful_agents": 0, "max_review_comments": 30, "max_diff_chars": 180000,
            "progress_comment": {"enabled": True}, "approval": {"enabled": False}, "executive_summary": {"enabled": False},
        }
        settings = {"a": {"required": False, "prompt": None, "model": "grok"}, "b": {"required": False, "prompt": None, "model": None}}
        with tempfile.TemporaryDirectory() as tmp:
            config["work_dir"] = str(Path(tmp) / "work")
            pr = {"number": 3, "head": {"sha": "abc123456789"}, "base": {"sha": "b" * 12}, "title": "t", "body": "",
                  "user": {"login": "x"}, "html_url": "u"}
            with mock.patch.object(svc, "run_agent", lambda agent, *a, **k: seen.setdefault(agent["id"], k.get("policy")) and {
                     "agent": agent["id"], "summary": "ok", "findings": []}), \
                 mock.patch.object(svc, "resolve_agent_settings", lambda *a, **k: {key: dict(value) for key, value in settings.items()}), \
                 mock.patch.object(svc, "fetch_model_catalog_ids", lambda url: CATALOG), \
                 mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
                 mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""):
                svc.review_pr(FakeClient(), config, Path(tmp) / "config" / "reviewer.json", pr, {"reviewed": {}}, recorder=recorder,
                              model_policy={"model": "astra", "effort": "", "fallback_models": []})
        for agent_id in ("a", "b"):
            self.assertEqual((seen[agent_id]["model"], seen[agent_id]["fallback_models"]), ("gpt-6.3-astra[1m]", []), agent_id)
        recorded = store.runs["run-1"]["llm"]["policy"]
        self.assertEqual((recorded["model"], recorded["source"]), ("gpt-6.3-astra[1m]", "request"))
        self.assertEqual(recorded["aliases"], {"gpt-6.3-astra[1m]": "astra"}, "the ignored agent model adds no alias")

    def test_aliases_reach_the_runners_as_ids(self) -> None:
        from code_review_service import dashboard_execution as dx_mod
        from tests.test_dashboard_integration import FakeClient, FakeStore

        class Client(FakeClient):
            def __init__(self) -> None:
                super().__init__()
                self.bodies: list = []

            def create_review(self, number, commit_id, body, comments, event="COMMENT"):
                self.bodies.append(body)
                return super().create_review(number, commit_id, body, comments, event)

            def upsert_issue_comment(self, number, marker, body):
                self.bodies.append(body)
                return super().upsert_issue_comment(number, marker, body)

        store = FakeStore()
        recorder = dx_mod.DashboardRecorder(store, logger=lambda message: None)
        client = Client()
        seen: dict = {}
        config = {
            "agents": [{"id": "a", "prompt_path": "x"}, {"id": "b", "prompt_path": "x"}],
            "agent_runner": RUNNER,
            "model_policy": {"model": "sol", "effort": "xhigh", "fallback_models": ["grok"]},
            "min_successful_agents": 0, "max_review_comments": 30, "max_diff_chars": 180000,
            "progress_comment": {"enabled": True}, "approval": {"enabled": False}, "executive_summary": {"enabled": False},
        }
        settings = {"a": {"required": False, "prompt": None, "model": "astra"}, "b": {"required": False, "prompt": None, "model": None}}

        def fake_run_agent(agent, *a, **k):
            seen[agent["id"]] = k.get("policy")
            return {"agent": agent["id"], "summary": "ok", "findings": [],
                    "llm": {"model": k["policy"]["model"], "effort": "xhigh"}}

        with tempfile.TemporaryDirectory() as tmp:
            config["work_dir"] = str(Path(tmp) / "work")
            pr = {"number": 3, "head": {"sha": "abc123456789"}, "base": {"sha": "b" * 12}, "title": "t", "body": "",
                  "user": {"login": "x"}, "html_url": "u"}
            with mock.patch.object(svc, "run_agent", fake_run_agent), \
                 mock.patch.object(svc, "resolve_agent_settings", lambda *a, **k: {key: dict(value) for key, value in settings.items()}), \
                 mock.patch.object(svc, "fetch_model_catalog_ids", lambda url: CATALOG), \
                 mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
                 mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""):
                svc.review_pr(client, config, Path(tmp) / "config" / "reviewer.json", pr, {"reviewed": {}}, recorder=recorder)

        self.assertEqual(seen["a"]["model"], "gpt-6.3-astra[1m]")
        self.assertEqual(seen["a"]["fallback_models"], ["gpt-6.2-sol[1m]", "grok-4.7"])
        self.assertEqual((seen["b"]["model"], seen["b"]["fallback_models"]), ("gpt-6.2-sol[1m]", ["grok-4.7"]))
        recorded = store.runs["run-1"]["llm"]["policy"]
        self.assertEqual((recorded["model"], recorded["fallback_models"]), ("gpt-6.2-sol[1m]", ["grok-4.7"]))
        self.assertEqual(recorded["aliases"], {"gpt-6.2-sol[1m]": "sol", "grok-4.7": "grok", "gpt-6.3-astra[1m]": "astra"})
        self.assertEqual(store.runs["run-1"]["llm"]["totals"]["models_used"], ["gpt-6.3-astra[1m]", "gpt-6.2-sol[1m]"])
        review = client.bodies[-1] if client.create_review_calls else "\n".join(client.bodies)
        self.assertIn("`gpt-6.2-sol[1m]` (alias `sol`)", review)
        self.assertIn("a → `gpt-6.3-astra[1m]` (alias `astra`)", review)
        for body in client.bodies:
            self.assertNotIn("`sol` ", body)


if __name__ == "__main__":
    unittest.main()
