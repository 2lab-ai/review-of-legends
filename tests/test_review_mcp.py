"""The review's MCP server, and llm_runner as its client: protocol, tokens, and a conversation with tools."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import llm_runner, review_mcp
from tests.fake_model import FakeModel, results, say, turns, use

ECHO = {"name": "echo", "description": "says it back", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}
DONE = {"name": "hand_in", "description": "the end", "inputSchema": {"type": "object", "properties": {}}}


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list = []
        self.resets = 0
        self.server = review_mcp.ReviewServer(version="v-test")
        self.addCleanup(self.server.close)
        self.token = self.server.add(review_mcp.Endpoint([ECHO, DONE], self.answer, self.reset))

    def reset(self) -> None:
        self.resets += 1

    def answer(self, name, args):
        self.calls.append((name, args))
        if name == "hand_in":
            return ("accepted", False) if args.get("ok") else ("not yet: say ok", True)
        if args.get("text") == "boom":
            raise RuntimeError("broken")
        return f"echo {args.get('text')}", False


class ServerTest(_Case):
    def post(self, message, token=None, raw=None, path="", headers=None):
        data = raw if raw is not None else json.dumps(message).encode()
        request = urllib.request.Request(self.server.url + path, data=data, method="POST", headers={
            "Authorization": f"Bearer {self.token if token is None else token}", "Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read()
                return response.status, json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            return exc.code, None

    def rpc(self, method, params=None):
        status, body = self.post({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})
        self.assertEqual((status, body["id"]), (200, 7))
        return body

    def test_the_handshake_the_list_and_a_call(self) -> None:
        opened = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(opened["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", opened["result"]["capabilities"])
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, None))
        self.assertEqual(self.rpc("tools/list")["result"]["tools"], [ECHO, DONE])
        self.assertEqual(self.rpc("tools/call", {"name": "echo", "arguments": {"text": "hé"}})["result"],
                         {"content": [{"type": "text", "text": "echo hé"}], "isError": False})
        self.assertTrue(self.rpc("tools/call", {"name": "hand_in"})["result"]["isError"])
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_a_version_it_does_not_know_gets_its_newest(self) -> None:
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2099-01-01"})["result"]["protocolVersion"],
                         review_mcp.PROTOCOL_VERSIONS[0])

    def test_a_new_conversation_resets_the_endpoint(self) -> None:
        self.rpc("tools/list")
        self.assertEqual(self.resets, 0)
        self.rpc("initialize")
        self.assertEqual(self.resets, 1)

    def test_only_a_live_token_opens_anything(self) -> None:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(ping, token="wrong")[0], 401)
        self.assertEqual(self.post(ping, token="")[0], 401)
        self.assertEqual(self.post(ping, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.post(ping, path="/other")[0], 404)
        self.server.remove(self.token)
        self.assertEqual(self.post(ping)[0], 401)

    def test_two_tokens_reach_two_sets_of_tools(self) -> None:
        other = self.server.add(review_mcp.Endpoint([ECHO], lambda name, args: ("other", False)))
        _, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=other)
        self.assertEqual([tool["name"] for tool in body["result"]["tools"]], ["echo"])

    def test_bad_requests_get_an_answer_and_not_a_traceback(self) -> None:
        self.assertEqual(self.post(None, raw=b"{nope")[0], 400)
        self.assertIn("error", self.post([])[1])
        self.assertIn("error", self.rpc("resources/list"))
        self.assertIn("error", self.rpc("tools/call", {}))
        self.assertEqual(self.rpc("tools/call", {"name": "echo", "arguments": {"text": "boom"}})["error"]["message"], "the tool failed")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(urllib.request.Request(self.server.url, headers={"Authorization": f"Bearer {self.token}"}), timeout=10)
        self.assertEqual(caught.exception.code, 405, "no event stream here")


class RunnerTest(_Case):
    def run_runner(self, script, *options, config=None):
        """``(exit code, response text or None, meta, the fake model)``."""
        model = FakeModel(script)
        self.addCleanup(model.close)
        with tempfile.TemporaryDirectory() as tmp:
            paths = {name: Path(tmp) / name for name in ("prompt", "response", "meta", "mcp")}
            paths["prompt"].write_text("PROMPT", encoding="utf-8")
            paths["mcp"].write_text(config or self.server.client_config(self.token), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                code = llm_runner.main([
                    "--prompt-file", str(paths["prompt"]), "--response-file", str(paths["response"]), "--meta-file", str(paths["meta"]),
                    "--base-url", model.url, "--model", "m-1", "--retry-delay", "0", "--mcp-config", str(paths["mcp"]), *options])
            self.stderr = err.getvalue()
            response = paths["response"].read_text(encoding="utf-8") if paths["response"].exists() else None
            return code, response, json.loads(paths["meta"].read_text(encoding="utf-8")), model

    def test_the_model_is_offered_the_tools_and_gets_their_results(self) -> None:
        def script(request):
            if turns(request) == 0:
                return use(("echo", {"text": "a"}), ("nope", {}))
            self.assertEqual([(block["content"], block.get("is_error")) for block in results(request)],
                             [("echo a", None), ("there is no tool 'nope'", True)])
            return say('{"findings": []}')

        code, response, meta, model = self.run_runner(script, "--output-contract", "json")
        self.assertEqual((code, response, model.errors), (0, '{"findings": []}', []))
        self.assertEqual([tool["name"] for tool in model.requests[0]["tools"]], ["echo", "hand_in"])
        self.assertIn("input_schema", model.requests[0]["tools"][0])
        self.assertEqual((meta["tool_calls"], meta["usage"]["input_tokens"]), (2, 20))

    def test_the_final_tool_ends_the_run_once_it_accepts(self) -> None:
        def script(request):
            answered = results(request)
            if turns(request) == 0:
                return use(("hand_in", {}))
            self.assertEqual(answered[0]["content"], "not yet: say ok")
            return use(("hand_in", {"ok": True}))

        code, response, _, model = self.run_runner(script, "--final-tool", "hand_in")
        self.assertEqual((code, response, len(model.requests)), (0, "accepted", 2))

    def test_words_instead_of_the_final_tool_are_sent_back_and_then_given_up_on(self) -> None:
        code, _, _, model = self.run_runner(lambda request: say("done!"), "--final-tool", "hand_in", "--attempts", "1")
        self.assertEqual(code, 1)
        self.assertIn("Call hand_in now", model.requests[1]["messages"][-1]["content"])
        self.assertIn("without a hand_in call that was accepted", self.stderr)

    def test_past_its_turns_only_the_final_tool_still_answers(self) -> None:
        def script(request):
            if results(request) and "Only hand_in can still be called" in results(request)[0]["content"]:
                return use(("hand_in", {"ok": True}))
            return use(("echo", {"text": "again"}))

        code, response, _, _ = self.run_runner(script, "--final-tool", "hand_in", "--max-tool-turns", "2")
        self.assertEqual((code, response), (0, "accepted"))
        self.assertEqual(len([call for call in self.calls if call[0] == "echo"]), 1)

    def test_the_tokens_of_a_model_that_failed_count_too(self) -> None:
        heard = []
        self.server._endpoints[self.token].heard = heard.append

        def script(request):
            if request["model"] == "m-1":  # its second answer is cut off: refused, but paid for
                return use(("echo", {"text": "a"})) if turns(request) == 0 else {**say("half an ans"), "stop_reason": "max_tokens"}
            return use(("echo", {"text": "b"})) if turns(request) == 0 else use(("hand_in", {"ok": True}))

        code, _, meta, _ = self.run_runner(script, "--final-tool", "hand_in", "--attempts", "1", "--fallback-model", "m-2")
        self.assertEqual((code, meta["model"]), (0, "m-2"))
        self.assertEqual([(told["model"], told["usage"]["input_tokens"]) for told in heard], [("m-1", 10), ("m-2", 30), ("m-2", 40)])
        self.assertEqual((meta["usage"]["input_tokens"], meta["usage"]["output_tokens"]), (40, 8))

    def test_a_passing_error_in_the_middle_keeps_the_conversation(self) -> None:
        failed = []

        def script(request):
            if turns(request) == 0:
                return use(("echo", {"text": "a"}))
            if not failed:
                failed.append(1)
                return 529, {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
            return say("fine")

        code, response, _, model = self.run_runner(script)
        self.assertEqual((code, response), (0, "fine"))
        self.assertEqual(self.resets, 1, "one conversation")
        self.assertEqual(model.requests[1]["messages"], model.requests[2]["messages"], "the same turn, sent again")

    def test_a_fallback_model_starts_a_conversation_of_its_own(self) -> None:
        def script(request):
            if request["model"] == "m-1":
                return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
            return say("from m-2")

        code, response, _, _ = self.run_runner(script, "--fallback-model", "m-2")
        self.assertEqual((code, response, self.resets), (0, "from m-2", 2))

    def test_a_proxy_from_the_environment_never_sees_the_tool_server(self) -> None:
        # In a process of its own, as the runner is: urllib reads the environment when the opener is built.
        program = ("import sys; from code_review_service import llm_runner\n"
                   "tools = llm_runner.McpTools(sys.argv[1]); tools.start(); print(tools.call('echo', {'text': 'a'}, 5))")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            path.write_text(self.server.client_config(self.token), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, "-c", program, str(path)], cwd=str(ROOT), capture_output=True, text=True, timeout=60,
                env={"PATH": os.environ.get("PATH", ""), "http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"})
        self.assertEqual(done.stdout.strip(), "('echo a', False)", done.stderr[-500:])

    def test_a_config_without_a_server_is_a_run_without_tools(self) -> None:
        code, response, _, model = self.run_runner(lambda request: say("plain"), config='{"mcpServers": {}}')
        self.assertEqual((code, response, "tools" in model.requests[0]), (0, "plain", False))
        local = {"url": "http://127.0.0.1:1/mcp"}
        for servers in (None, [], "", 0, {"a": {}}, {"a": {"url": ""}}, {"a": {"url": "https://127.0.0.1/mcp"}}, {"a": local, "b": local}):
            with self.subTest(servers=servers), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "mcp.json"
                path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
                with self.assertRaises(llm_runner.RunnerError):
                    llm_runner.McpTools(str(path))

    def test_the_cut_off_holds_between_the_calls_of_one_turn(self) -> None:
        clock = [0.0]
        real = llm_runner.McpTools.call

        def slow(tools, name, arguments, timeout):
            clock[0] += 0.8 * 600  # past the share of the attempt in which tools may be called, not past its end
            return real(tools, name, arguments, timeout)

        def script(request):
            if turns(request) == 0:
                return use(("echo", {"text": "a"}), ("echo", {"text": "b"}))
            self.assertEqual([block.get("is_error") for block in results(request)], [None, True])
            return say("done")

        started = time.monotonic
        with mock.patch.object(llm_runner.McpTools, "call", slow), \
             mock.patch.object(llm_runner.time, "monotonic", lambda: started() + clock[0]):
            code, response, _, model = self.run_runner(script, "--timeout", "600", "--total-budget", "3000")
        self.assertEqual((code, response, model.errors), (0, "done", []))

    def test_the_models_turn_goes_back_whole_and_each_result_names_its_call(self) -> None:
        turn = use(("echo", {"text": "a"}), ("echo", {"text": "b"}))
        turn["content"].insert(0, {"type": "thinking", "thinking": "first a, then b", "signature": "sig"})

        def script(request):
            if turns(request) == 0:
                return turn
            self.assertEqual(request["messages"][-2], {"role": "assistant", "content": turn["content"]})
            self.assertEqual([(block["tool_use_id"], block["content"]) for block in results(request)], [("call-0", "echo a"), ("call-1", "echo b")])
            return say("done")

        code, response, _, model = self.run_runner(script)
        self.assertEqual((code, response, model.errors), (0, "done", []))

    def test_an_answer_without_a_result_is_an_error_and_never_an_accepted_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mcp.json"
            path.write_text(json.dumps({"mcpServers": {"review": {"url": "http://127.0.0.1:1/mcp"}}}), encoding="utf-8")
            tools = llm_runner.McpTools(str(path))
        tools.definitions = [{"name": "submit_report"}]
        for answer in ({}, {"result": None}, {"result": {}}, {"result": {"content": "ok"}}):
            with self.subTest(answer=answer), mock.patch.object(tools, "_post", return_value=answer):
                self.assertTrue(tools.call("submit_report", {}, 1)[1])

    def test_a_server_on_another_host_is_refused_before_any_request(self) -> None:
        for url in ("http://tools.example.com/mcp", "https://127.0.0.1/mcp"):
            with self.subTest(url=url):
                code, _, _, model = self.run_runner(lambda request: say("x"), config=json.dumps({"mcpServers": {"r": {"url": url}}}))
                self.assertEqual((code, model.requests), (1, []))
        self.assertEqual(self.run_runner(lambda request: say("x"), config="[]")[0], 1)


if __name__ == "__main__":
    unittest.main()
