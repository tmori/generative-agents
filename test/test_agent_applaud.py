"""Offline tests: external agent commands are mocked; no inference is performed."""

from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import agent_backend
import question
from data_model import openai_libs
from tools import applaud_graph

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "applaud_data" / "examples" / "reflection.json"


def response(command, stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


def codex_events(answer):
    return "\n".join(json.dumps(event) for event in (
        {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
        {"type": "turn.completed"},
    ))


class AgentBackendTests(unittest.TestCase):
    @patch("agent_backend.subprocess.run")
    def test_codex_subscription_and_final_answer(self, run):
        run.side_effect = [
            response("status", stderr="Logged in using ChatGPT"),
            response("exec", stdout=codex_events("hello")),
        ]
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-only", "APPLAUD_PROVIDER": "codex"}, clear=False):
            self.assertEqual(question.get_response("test prompt"), "hello")
        command = run.call_args.args[0]
        self.assertEqual(command[0], "codex")
        self.assertIn("--json", command)
        self.assertEqual(command[-1], "-")
        self.assertIn("test prompt", run.call_args.kwargs["input"])
        self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])
        self.assertEqual(run.call_count, 2)

    @patch("agent_backend.subprocess.run")
    def test_claude_structured_output(self, run):
        status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}
        run.side_effect = [
            response("status", stdout=json.dumps(status)),
            response("print", stdout=json.dumps(
                {"subtype": "success", "is_error": False, "structured_output": {"score": 0.8}}
            )),
        ]
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-only"}, clear=False):
            value = agent_backend.request("test", provider="claude-code", schema={"type": "object"})
        self.assertEqual(json.loads(value), {"score": 0.8})
        self.assertIn("--json-schema", run.call_args.args[0])
        self.assertNotIn("ANTHROPIC_API_KEY", run.call_args.kwargs["env"])

    @patch("agent_backend.subprocess.run")
    def test_api_key_login_is_refused_before_inference(self, run):
        run.return_value = response("status", stderr="Logged in using an API key")
        with self.assertRaises(agent_backend.AgentError):
            agent_backend.request("test", provider="codex")
        self.assertEqual(run.call_count, 1)

    @patch("agent_backend.subprocess.run")
    def test_failed_agent_is_not_retried_or_fallbacked(self, run):
        run.side_effect = [
            response("status", stderr="Logged in using ChatGPT"),
            response("exec", returncode=1),
        ]
        with self.assertRaises(agent_backend.AgentError):
            agent_backend.request("test", provider="codex")
        self.assertEqual(run.call_count, 2)

    @patch("agent_backend.subprocess.run")
    def test_provider_must_be_selected(self, run):
        with patch.dict(os.environ, clear=True):
            with self.assertRaises(agent_backend.AgentError):
                question.get_response("test")
        run.assert_not_called()

    @patch("agent_backend.subprocess.run")
    def test_similarity_local_uses_no_agent_or_api(self, run):
        with patch.dict(os.environ, {"APPLAUD_PROVIDER": "codex", "APPLAUD_SIMILARITY": "local"}):
            self.assertAlmostEqual(openai_libs.get_score("箱庭の開発", "箱庭の開発"), 1.0)
            self.assertEqual(openai_libs.get_score("箱庭", "abc"), 0.0)
        run.assert_not_called()


class ReflectionGraphTests(unittest.TestCase):
    def setUp(self):
        self.example = applaud_graph.read_json(EXAMPLE)

    @patch("tools.applaud_graph.request")
    def test_render_only_never_calls_an_agent(self, request):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reflection.html"
            self.assertEqual(applaud_graph.validate_dataset(self.example), [])
            self.example["description"] = "</script><script>bad()</script>"
            applaud_graph.render(self.example, path)
            html = path.read_text(encoding="utf-8")
            self.assertNotIn("__APPLAUD_DATA__", html)
            self.assertIn("\\u003c/script>", html)
        request.assert_not_called()

    def test_unmatched_quotation_is_detected(self):
        value = deepcopy(self.example)
        value["facts"][0]["quote"] = "不存在の引用"
        self.assertEqual(applaud_graph.validate_dataset(value), ["f01"])

    def test_broken_document_reference_is_invalid(self):
        value = deepcopy(self.example)
        value["facts"][0]["sourceId"] = "unknown"
        with self.assertRaises(ValueError):
            applaud_graph.validate_dataset(value)

    @patch("tools.applaud_graph.request")
    def test_graph_from_original_run_with_both_providers(self, request):
        docs = ROOT / "applaud_data" / "documents"
        results = ROOT / "applaud_data" / "query_dir" / "q_2" / "result"
        source = applaud_graph.load_sources(docs)[0]
        quote = "実機は１台しかないので，万が一壊したら開発が止まる…"
        self.assertIn(quote, source["text"])
        request.return_value = json.dumps({
            "title": "Test graph", "description": "Offline test",
            "facts": [{
                "id": "f01", "label": "Fact", "claim": "Observed constraint",
                "sourceId": source["id"], "quote": quote,
            }],
            "reflections": [{
                "id": "r01", "label": "Reflection", "title": "Reflection",
                "summary": "An interpretation", "caveat": "Further evidence needed",
                "evidence": [{"factId": "f01", "reason": "Example"}],
            }],
            "relations": [],
        })
        for provider in agent_backend.AGENT_PROVIDERS:
            graph = applaud_graph.from_run("test", docs, results, provider)
            self.assertEqual(applaud_graph.validate_dataset(graph), [])
            self.assertEqual(request.call_args.kwargs["provider"], provider)
            self.assertIn(quote, request.call_args.args[0])


@unittest.skipUnless(importlib.util.find_spec("pandas"), "pandas not installed")
class LegacyPlanTests(unittest.TestCase):
    def test_numeric_result_id_after_loading_pending_plan(self):
        from plan import Plan
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            plan = Plan()
            plan.set_strategy("test")
            plan.add_data("chap01", "test", "test")
            plan.save_to_json(path)
            loaded = Plan()
            loaded.load_from_json(path)
            loaded.update_status_done(1, 7)
            self.assertEqual(loaded.get_data().iloc[0]["ResultID"], 7)


if __name__ == "__main__":
    unittest.main()
