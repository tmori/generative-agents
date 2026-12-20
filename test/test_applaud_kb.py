"""Tests for the knowledge store checker and index (stage 1). No AI is called."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from applaud_kb import index, run as run_mod, space, view
from applaud_kb.__main__ import main
from applaud_kb.store import REPO_ROOT, HomeError, guard_writable, load
from applaud_kb.view import OutputError, guard_output

SOURCE = "\n".join([
    "2025-03-14T10:22 kanetugu2018: 最小ケース作ったので置いておきます",
    "2025-03-14T10:30 hanako: おかげで同じ不具合を再現できました",
    "2025-03-15T09:00 kanetugu2018: 手順も README に書きました",
    "2025-03-16T09:00 kanetugu2018: 次は CI でも回します",
]) + "\n"


def codes(store, level="error"):
    return sorted(i.code for i in store.issues if i.level == level)


class Home:
    """A throwaway APPLAUD_HOME built from small pieces."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="applaud-home-"))
        self.data = self.dir / "applaud_data"
        (self.data / "documents" / "dbs").mkdir(parents=True)
        (self.data / "reflections_data" / "data_model").mkdir(parents=True)
        (self.data / "facts").mkdir()
        self.source("chat", SOURCE, {"speakerPattern": r"^\S+ (?P<speaker>[^:]+): "})

    def cleanup(self):
        shutil.rmtree(self.dir)

    def json(self, relative, value):
        path = self.data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def source(self, source_id, text, metadata=None):
        (self.data / "documents" / "dbs" / source_id).write_text(text, encoding="utf-8")
        listing = self.data / "documents" / "document.list"
        old = listing.read_text(encoding="utf-8") if listing.exists() else ""
        listing.write_text(old + source_id + "\n", encoding="utf-8")
        meta_path = self.data / "documents" / "source_metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        meta[source_id] = metadata or {}
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    def fact(self, fact_id, lines, quote, speaker="kanetugu2018", kind="self", source="chat"):
        self.json(f"facts/{fact_id}.json", {
            "id": fact_id, "source": source, "lines": lines, "quote": quote,
            "speaker": speaker, "kind": kind, "claim": "test claim",
        })

    def term(self, name, known=(), **contents):
        body = {"Term": name, "Kind": "trait", "Purpose": "praise", "Subjects": ["kanetugu2018"],
                "KnownInfos": list(known), "UnknownInfo": [], "Relations": []}
        body.update(contents)
        self.json(f"reflections_data/data_model/{name}.json", {"name": name, "contents": body})


def known(known_id, point, fact_ids, documents=("chat",)):
    return {"ID": known_id, "KnownInfo": "text", "Point": point,
            "DocumentIDs": list(documents), "FactIDs": list(fact_ids)}


class LegacyDataTests(unittest.TestCase):
    def test_2023_sample_loads_without_errors(self):
        home = Path(tempfile.mkdtemp(prefix="applaud-legacy-"))
        try:
            shutil.copytree(REPO_ROOT / "applaud_data", home / "applaud_data")
            store = load(home)
            self.assertEqual(codes(store), [])
            self.assertEqual(len(store.terms), 8)
            self.assertEqual(len(store.sources), 2)
            known_infos = [k for t in store.terms.values() for k in t.known]
            self.assertEqual(len(known_infos), 5)
            self.assertTrue(all(not k.traced for k in known_infos))
            self.assertTrue(all(t.legacy and t.kind == "unclassified" and t.purpose == "praise"
                                for t in store.terms.values()))
            self.assertIn("relation-case", codes(store, "warning"))
        finally:
            shutil.rmtree(home)


class FactTests(unittest.TestCase):
    def setUp(self):
        self.home = Home()

    def tearDown(self):
        self.home.cleanup()

    def test_traced_known_info_passes(self):
        self.home.fact("f1", [1, 1], "最小ケース作ったので置いておきます")
        self.home.term("sharing", [known("k1", 40, ["f1"])])
        store = load(self.home.dir)
        self.assertEqual(codes(store), [])
        self.assertTrue(store.terms["sharing"].known[0].traced)

    def test_quote_must_be_literal(self):
        self.home.fact("f1", [1, 1], "最小のケースを作った")
        self.assertIn("quote-not-found", codes(load(self.home.dir)))

    def test_multi_line_quote(self):
        self.home.fact("f1", [1, 2], "置いておきます\n2025-03-14T10:30 hanako: おかげで")
        self.assertEqual(codes(load(self.home.dir)), [])

    def test_lines_out_of_range(self):
        self.home.fact("f1", [4, 5], "CI")
        self.assertIn("lines-out-of-range", codes(load(self.home.dir)))

    def test_speaker_must_match_line(self):
        self.home.fact("f1", [2, 2], "再現できました", speaker="kanetugu2018")
        self.assertIn("speaker-mismatch", codes(load(self.home.dir)))

    def test_speaker_alias_from_people(self):
        self.home.json("people.json", {"people": [{"id": "hanako-yamada", "aliases": ["hanako"]}]})
        self.home.fact("f1", [2, 2], "再現できました", speaker="hanako-yamada", kind="reaction")
        self.assertEqual(codes(load(self.home.dir)), [])

    def test_author_used_without_pattern(self):
        self.home.source("diary", "今日は README を直した\n", {"author": "kanetugu2018"})
        self.home.fact("f1", [1, 1], "README を直した", source="diary")
        self.assertEqual(codes(load(self.home.dir)), [])

    def test_source_without_speaker_rule_is_a_warning(self):
        self.home.source("note", "メモ\n")
        self.home.fact("f1", [1, 1], "メモ", source="note")
        store = load(self.home.dir)
        self.assertEqual(codes(store), [])
        self.assertIn("speaker-unverified", codes(store, "warning"))

    def test_fact_id_must_match_file(self):
        self.home.json("facts/f1.json", {"id": "f2", "source": "chat", "lines": [1, 1],
                                         "quote": "最小", "speaker": "kanetugu2018",
                                         "kind": "self", "claim": "c"})
        self.assertIn("fact-id-file", codes(load(self.home.dir)))

    def test_non_utf8_source_is_an_error(self):
        (self.home.data / "documents" / "dbs" / "chat").write_bytes("最小".encode("shift_jis"))
        self.assertIn("not-utf8", codes(load(self.home.dir)))


class TermTests(unittest.TestCase):
    def setUp(self):
        self.home = Home()
        self.home.fact("f1", [1, 1], "最小ケース")
        self.home.fact("f2", [3, 3], "README")
        self.home.fact("f3", [4, 4], "CI")
        self.home.fact("r1", [2, 2], "再現できました", speaker="hanako", kind="reaction")

    def tearDown(self):
        self.home.cleanup()

    def test_trait_label_rules(self):
        self.home.term("a", [known("k1", 30, ["f1"])])
        self.home.term("b", [known("k2", 30, ["f2"])], Label="手順の入口まで想像する人")
        self.home.term("c", [known("k3", 30, ["f3"])], Label=["x"])
        self.home.term("d", [known("k4", 30, ["f1"])], Kind="concept")
        self.home.term("e", [known("k5", 30, ["f2"])], Label="あ" * 41)
        store = load(self.home.dir)
        where = {i.code: [] for i in store.issues}
        for i in store.issues: where[i.code].append(i.where)
        self.assertEqual(sorted(where.get("label-missing", [])),
                         ["applaud_data/reflections_data/data_model/a.json",
                          "applaud_data/reflections_data/data_model/c.json"])   # c: not a string
        self.assertIn("bad-label", where)
        self.assertIn("label-long", where)
        self.assertEqual(store.terms["b"].label, "手順の入口まで想像する人")

    def test_unknown_fact_reference(self):
        self.home.term("t", [known("k1", 30, ["f9"])])
        self.assertIn("unknown-fact", codes(load(self.home.dir)))

    def test_duplicate_known_id_across_terms(self):
        self.home.term("a", [known("k1", 30, ["f1"])])
        self.home.term("b", [known("k1", 30, ["f2"])])
        self.assertIn("duplicate-known-id", codes(load(self.home.dir)))

    def test_point_rubric(self):
        self.home.term("t", [known("high", 85, ["f1", "f2"]), known("ok", 85, ["f1", "f2", "f3", "r1"])])
        warnings = [i for i in load(self.home.dir).warnings if i.code == "point-rubric"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("high", warnings[0].message)

    def test_resolved_unknown_must_point_to_known(self):
        self.home.term("t", [known("k1", 30, ["f1"])],
                       ResolvedUnknowns=[{"UnknownInfo": "q", "ByKnownInfo": "k404", "Run": "r"}])
        self.assertIn("unknown-known-id", codes(load(self.home.dir)))

    def test_point_as_string_is_a_warning(self):
        self.home.term("t", [{"KnownInfo": "x", "Point": "70", "DocumentIDs": ["chat"]}])
        store = load(self.home.dir)
        self.assertEqual(codes(store), [])
        self.assertIn("point-is-string", codes(store, "warning"))
        self.assertEqual(store.terms["t"].known[0].point, 70.0)

    def test_point_out_of_range(self):
        self.home.term("t", [{"KnownInfo": "x", "Point": 140, "DocumentIDs": ["chat"]}])
        self.assertIn("bad-point", codes(load(self.home.dir)))

    def test_unknown_kind_needs_a_purpose_that_defines_it(self):
        self.home.term("t", [], Kind="habit")
        self.assertIn("bad-kind", codes(load(self.home.dir)))
        purposes = self.home.dir / "purposes"
        purposes.mkdir()
        (purposes / "praise.yaml").write_text(
            "name: praise\nquestion: q\nterms:\n  kinds: [habit]\n", encoding="utf-8")
        self.assertEqual(codes(load(self.home.dir)), [])

    def test_purpose_name_must_match_file(self):
        purposes = self.home.dir / "purposes"
        purposes.mkdir()
        (purposes / "praise.yaml").write_text("name: other\nquestion: q\nterms: {kinds: [trait]}\n",
                                              encoding="utf-8")
        self.assertIn("bad-purpose", codes(load(self.home.dir)))

    def test_document_ids_follow_facts(self):
        self.home.source("diary", "README を直した\n", {"author": "kanetugu2018"})
        self.home.fact("d1", [1, 1], "README", source="diary")
        self.home.term("t", [known("k1", 30, ["d1"], documents=["chat"])])
        self.assertIn("document-ids-incomplete", codes(load(self.home.dir), "warning"))


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.home = Home()
        self.home.fact("f1", [1, 1], "最小ケース")
        self.home.term("sharing", [known("k1", 40, ["f1"])], UnknownInfo=["会話でも同じか"])

    def tearDown(self):
        self.home.cleanup()

    def test_index_is_deterministic_and_lists_unknowns(self):
        first = index.build(load(self.home.dir))
        self.assertEqual(first, index.build(load(self.home.dir)))
        self.assertIn("- sharing — known 1 (traced 1)", first)
        self.assertIn("- sharing: 会話でも同じか", first)
        self.assertIn("- chat: lines 1-4", first)

    def test_unread_follows_state(self):
        self.home.json("state/praise.json", {"sources": {"chat": {"lines_read": 3}}})
        self.assertIn("- chat: lines 4-4", index.build(load(self.home.dir)))
        self.home.json("state/praise.json", {"sources": {"chat": {"lines_read": 4}}})
        self.assertNotIn("- chat: lines", index.build(load(self.home.dir)))

    def test_cli_writes_index_outside_repo(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["index", "--home", str(self.home.dir)]), 0)
        self.assertTrue((self.home.data / "INDEX.md").is_file())

    def test_cli_refuses_errors(self):
        self.home.fact("bad", [1, 1], "存在しない引用")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["index", "--home", str(self.home.dir)]), 1)
        self.assertFalse((self.home.data / "INDEX.md").exists())


class GuardTests(unittest.TestCase):
    def test_repository_is_not_a_writable_home(self):
        with self.assertRaises(HomeError):
            guard_writable(REPO_ROOT)
        with self.assertRaises(HomeError):
            guard_writable(REPO_ROOT / "applaud_data")
        guard_writable(REPO_ROOT, allow_repo_home=True)
        guard_writable(Path(tempfile.gettempdir()))

    def test_cli_index_refuses_repo_home(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["index", "--home", str(REPO_ROOT)]), 2)
        self.assertFalse((REPO_ROOT / "applaud_data" / "INDEX.md").exists())


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.home = Home()
        self.home.fact("f1", [2, 2], "再現できました", speaker="hanako", kind="reaction")
        self.home.fact("bad", [1, 1], "書かれていない言葉")
        self.home.term("sharing", [known("k1", 40, ["f1"])],
                       Relations=[{"Term": "SHARING2", "RelationReason": "case"},
                                  {"Term": "nowhere", "RelationReason": "missing"}])
        self.home.term("sharing2", [{"KnownInfo": "legacy text", "Point": 80, "DocumentIDs": ["chat"]}])

    def tearDown(self):
        self.home.cleanup()

    def data(self):
        return view.build_data(load(self.home.dir))

    def test_page_has_crest_tab(self):
        page = (Path(view.__file__).parent / "assets" / "view.html").read_text(encoding="utf-8")
        self.assertIn('data-tab="crest"', page)
        self.assertIn("function panelCrest", page)
        self.assertNotIn("Math.random", page)   # the crest must be deterministic

    def test_traced_and_untraced_known(self):
        terms = {t["name"]: t for t in self.data()["terms"]}
        self.assertTrue(terms["sharing"]["known"][0]["traced"])
        self.assertFalse(terms["sharing2"]["known"][0]["traced"])

    def test_fact_context_and_problems(self):
        facts = self.data()["facts"]
        self.assertEqual(facts["f1"]["status"], "ok")
        self.assertEqual(facts["f1"]["context"]["start"], 1)
        self.assertEqual(len(facts["f1"]["context"]["lines"]), 4)
        self.assertEqual(facts["bad"]["status"], "error")
        self.assertTrue(any("quote" in p["message"] for p in facts["bad"]["problems"]))

    def test_relation_matches(self):
        relations = {r["term"]: r for t in self.data()["terms"] for r in t["relations"]}
        self.assertEqual(relations["SHARING2"]["match"], "case")
        self.assertEqual(relations["SHARING2"]["target"], "sharing2")
        self.assertEqual(relations["nowhere"]["match"], "missing")
        self.assertIsNone(relations["nowhere"]["target"])

    def test_render_embeds_safe_json(self):
        self.home.source("tricky", "</script><b>&</b>\n", {"author": "kanetugu2018"})
        self.home.fact("t1", [1, 1], "</script>", source="tricky")
        html = view.render(load(self.home.dir))
        start = html.index('id="applaud-data">') + len('id="applaud-data">')
        payload = html[start:html.index("</script>", start)]
        self.assertNotIn("<", payload)
        data = json.loads(payload)
        self.assertEqual(data["facts"]["t1"]["quote"], "</script>")
        self.assertNotIn("__APPLAUD_VIEW_DATA__", html)

    def test_render_is_deterministic(self):
        self.assertEqual(view.render(load(self.home.dir)), view.render(load(self.home.dir)))

    def test_2023_sample_renders(self):
        data = view.build_data(load(REPO_ROOT))
        self.assertEqual(data["summary"]["terms"], 8)
        self.assertEqual(data["summary"]["traced"], 0)
        self.assertEqual(data["summary"]["errors"], 0)

    def test_output_guard(self):
        with self.assertRaises(OutputError):
            guard_output(REPO_ROOT / "applaud.html")
        with self.assertRaises(OutputError):
            guard_output(REPO_ROOT / "applaud_data" / "view.html")
        guard_output(REPO_ROOT / "build" / "applaud" / "view.html")
        guard_output(self.home.dir / "applaud.html")

    def test_cli_view_writes_default_path(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["view", "--home", str(self.home.dir)]), 0)
        self.assertTrue((self.home.dir / "applaud.html").is_file())

    def test_cli_view_refuses_repo_path(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["view", "--home", str(self.home.dir),
                                   "--output", str(REPO_ROOT / "applaud.html")]), 2)
        self.assertFalse((REPO_ROOT / "applaud.html").exists())


class FakeBackend:
    def __init__(self, logged_in=True):
        self.logged_in = logged_in
        self.checked = []

    def _check_subscription(self, provider, directory):
        self.checked.append(provider)
        if not self.logged_in:
            raise RuntimeError("requires a subscription-account login; no inference was requested")

    def _subscription_environment(self):
        return {"PATH": "/usr/bin"}


def plan_status(plan="max", method="claude.ai", key_source=None):
    def runner(command, **kwargs):
        body = {"loggedIn": True, "authMethod": method, "apiProvider": "firstParty", "subscriptionType": plan}
        if key_source:
            body["apiKeySource"] = key_source
        return subprocess.CompletedProcess(command, 0, json.dumps(body), "")
    return runner


class RunTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="applaud-run-"))
        self.home = self.root / "home"
        run_mod.init_home(self.home, sample=True)

    def tearDown(self):
        shutil.rmtree(self.root)

    def agent(self, quote="地道にコツコツやっていればいつか実現できるはずですよ〜．", fail=False):
        calls = []

        def runner(command, cwd, env, **kwargs):
            calls.append((command, cwd, env))
            data = Path(cwd) / "applaud_data"
            (data / "facts" / "f0001.json").write_text(json.dumps({
                "id": "f0001", "source": "chap02", "lines": [37, 37], "quote": quote,
                "speaker": "kanetugu2018", "kind": "self", "claim": "c", "run": "r"},
                ensure_ascii=False), encoding="utf-8")
            (data / "reflections_data" / "data_model" / "steady.json").write_text(json.dumps({
                "name": "steady", "contents": {"Term": "steady", "Kind": "trait", "Purpose": "praise",
                "KnownInfos": [{"ID": "k0001", "KnownInfo": "x", "Point": 30,
                                "DocumentIDs": ["chap02"], "FactIDs": ["f0001"]}],
                "UnknownInfo": [], "Relations": []}}, ensure_ascii=False), encoding="utf-8")
            out = {"subtype": "success", "is_error": fail, "num_turns": 7, "duration_ms": 1000,
                   "usage": {"input_tokens": 10, "output_tokens": 5}}
            return subprocess.CompletedProcess(command, 0, json.dumps(out), "")
        return runner, calls

    def test_init_refuses_repository_and_existing_data(self):
        with self.assertRaises(HomeError):
            run_mod.init_home(REPO_ROOT / "tmp-home")
        with self.assertRaises(run_mod.RunError):
            run_mod.init_home(self.home, sample=True)

    def test_sample_home_checks_clean(self):
        store = load(self.home)
        self.assertEqual(codes(store), [])
        self.assertEqual(len(store.terms), 8)
        self.assertEqual(store.sources["chap01"].metadata["author"], "kanetugu2018")

    def test_successful_run_updates_state_and_index(self):
        runner, calls = self.agent()
        backend = FakeBackend()
        record = run_mod.run(self.home, "praise", runner=runner, backend=backend, log=lambda *_: None,
                              plan_runner=plan_status())
        self.assertEqual(record["status"], "ok")
        self.assertEqual(backend.checked, ["claude-code"])
        self.assertEqual(record["after"]["facts"], 1)
        self.assertEqual(record["after"]["traced"], 1)
        self.assertEqual(record["agent"]["num_turns"], 7)
        state = json.loads((self.home / "applaud_data" / "state" / "praise.json").read_text())
        self.assertEqual(state["sources"]["chap02"]["lines_read"], 219)
        self.assertIn("### Unread\n- (none)", (self.home / "applaud_data" / "INDEX.md").read_text())
        self.assertTrue((self.home / "AGENTS.md").is_file() and (self.home / "CLAUDE.md").is_file())
        command, cwd, env = calls[0]
        self.assertEqual(Path(cwd), self.home.resolve())
        self.assertEqual(env["APPLAUD_HOME"], str(self.home.resolve()))
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_command_is_restricted(self):
        command = run_mod.claude_command("p", 10)
        self.assertIn("--restricted", command)
        self.assertEqual(command[command.index("--permission-mode") + 1], "dontAsk")
        self.assertIn(f"Bash({run_mod.KB} check)", command)
        self.assertNotIn("Bash", command[command.index("--allowedTools") + 1:command.index("--permission-mode")][:-1])
        self.assertIn('{"mcpServers":{}}', command)

    def test_bad_fact_fails_the_run_and_keeps_state(self):
        runner, _ = self.agent(quote="原文にない言葉")
        record = run_mod.run(self.home, "praise", runner=runner, backend=FakeBackend(), log=lambda *_: None,
                              plan_runner=plan_status())
        self.assertEqual(record["status"], "failed")
        self.assertFalse((self.home / "applaud_data" / "state" / "praise.json").exists())
        self.assertTrue(any(i["code"] == "quote-not-found" for i in record["issues"]))

    def test_agent_error_fails_the_run(self):
        runner, _ = self.agent(fail=True)
        record = run_mod.run(self.home, "praise", runner=runner, backend=FakeBackend(), log=lambda *_: None,
                              plan_runner=plan_status())
        self.assertEqual(record["status"], "failed")

    def test_no_subscription_means_no_request(self):
        runner, calls = self.agent()
        with self.assertRaises(RuntimeError):
            run_mod.run(self.home, "praise", runner=runner, backend=FakeBackend(logged_in=False),
                        log=lambda *_: None)
        self.assertEqual(calls, [])

    def test_missing_plan_means_no_request(self):
        runner, calls = self.agent()
        with self.assertRaises(run_mod.PlanError):
            run_mod.run(self.home, "praise", runner=runner, backend=FakeBackend(), log=lambda *_: None,
                        plan_runner=plan_status(plan=None))
        self.assertEqual(calls, [])
        runs = list((self.home / "applaud_data" / "runs").iterdir())
        self.assertEqual(json.loads((runs[0] / "run.json").read_text())["status"], "refused")

    def test_console_api_key_login_means_no_request(self):
        runner, calls = self.agent()
        with self.assertRaises(run_mod.PlanError):
            run_mod.run(self.home, "praise", runner=runner, backend=FakeBackend(), log=lambda *_: None,
                        plan_runner=plan_status(plan="max", key_source="/login managed key"))
        self.assertEqual(calls, [])

    def test_inherited_host_variables_are_removed(self):
        env = run_mod.clean_environment({"PATH": "/bin", "HOME": "/h", "CLAUDE_CODE_SIMPLE": "1",
                                         "ANTHROPIC_BASE_URL": "x", "CLAUDECODE": "1", "OPENAI_API_KEY": "k",
                                         "CODEX_API_KEY": "k", "CODEX_HOME": "/c"})
        self.assertEqual(env, {"PATH": "/bin", "HOME": "/h", "CODEX_HOME": "/c"})

    def test_consolidate_keeps_unread_state(self):
        runner, calls = self.agent()
        record = run_mod.run(self.home, "praise", runner=runner, backend=FakeBackend(), log=lambda *_: None,
                             plan_runner=plan_status(), mode="consolidate")
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["mode"], "consolidate")
        self.assertFalse((self.home / "applaud_data" / "state" / "praise.json").exists())
        prompt = calls[0][0][calls[0][0].index("--print") + 1]
        self.assertIn("Consolidation pass", prompt)
        with self.assertRaises(run_mod.RunError):
            run_mod.run(self.home, "praise", backend=FakeBackend(), mode="rewrite", dry_run=True)

    def test_dry_run_calls_nothing(self):
        runner, calls = self.agent()
        record = run_mod.run(self.home, "praise", dry_run=True, runner=runner, backend=FakeBackend())
        self.assertEqual(record["status"], "dry-run")
        self.assertEqual(calls, [])

    def test_refuses_store_with_errors_and_other_providers(self):
        with self.assertRaises(run_mod.RunError):
            run_mod.run(self.home, "praise", provider="gemini", backend=FakeBackend())
        (self.home / "applaud_data" / "facts" / "bad.json").write_text("{", encoding="utf-8")
        with self.assertRaises(run_mod.RunError):
            run_mod.run(self.home, "praise", backend=FakeBackend())


def codex_login(text="Logged in using ChatGPT", code=0):
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, code, text, "")
    return runner


class CodexRunTests(RunTests):
    """The same store and checks, with the Codex provider."""

    def codex_agent(self, quote="地道にコツコツやっていればいつか実現できるはずですよ〜．", failed=False):
        runner, calls = self.agent(quote=quote)

        def codex_runner(command, cwd, env, **kwargs):
            runner(command, cwd, env, **kwargs)
            events = [{"type": "thread.started"},
                      {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                      {"type": "turn.failed"} if failed else
                      {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40,
                                                           "output_tokens": 20}}]
            return subprocess.CompletedProcess(command, 0, "\n".join(json.dumps(e) for e in events), "")
        return codex_runner, calls

    def test_codex_run_succeeds(self):
        runner, calls = self.codex_agent()
        backend = FakeBackend()
        record = run_mod.run(self.home, "praise", provider="codex", runner=runner, backend=backend,
                             log=lambda *_: None, plan_runner=codex_login())
        self.assertEqual(record["status"], "ok")
        self.assertEqual(backend.checked, ["codex"])
        self.assertEqual(record["agent"]["usage"]["input_tokens"], 100)
        self.assertEqual(record["agent"]["num_turns"], 1)
        self.assertEqual(record["after"]["traced"], 1)
        command, cwd, env = calls[0]
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertTrue((self.home / "applaud_data" / "runs" / record["run"] / "agent_stdout.jsonl").is_file())

    def test_codex_command_is_sandboxed(self):
        command = run_mod.codex_command(self.home, "P")
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=false", command)
        self.assertIn("--ignore-user-config", command)
        self.assertEqual(command[command.index("-C") + 1], str(self.home))
        self.assertEqual(command[-1], "P")

    def test_codex_api_key_login_means_no_request(self):
        runner, calls = self.codex_agent()
        with self.assertRaises(run_mod.PlanError):
            run_mod.run(self.home, "praise", provider="codex", runner=runner, backend=FakeBackend(),
                        log=lambda *_: None, plan_runner=codex_login("Logged in using an API key"))
        self.assertEqual(calls, [])

    def test_codex_turn_failure_fails_the_run(self):
        runner, _ = self.codex_agent(failed=True)
        record = run_mod.run(self.home, "praise", provider="codex", runner=runner, backend=FakeBackend(),
                             log=lambda *_: None, plan_runner=codex_login())
        self.assertEqual(record["status"], "failed")



class SpaceTests(unittest.TestCase):
    def test_sample_space_is_deterministic_and_bounded(self):
        store = load(REPO_ROOT)
        a, b = space.build(store), space.build(store)
        self.assertEqual(a, b)
        sp = a["praise"]
        self.assertEqual(len(sp["names"]), len(sp["xyz"]))
        for p in sp["xyz"]:
            self.assertLessEqual(sum(x * x for x in p), 1.0001)

    def test_shared_evidence_brings_themes_closer(self):
        class K:
            def __init__(s, ids, text): s.fact_ids, s.text = ids, text
        class T:
            def __init__(s, name, ids, text): s.name, s.known, s.relations = name, [K(ids, text)], []
        facts = {f"f{i}": {"source": "s"} for i in range(6)}
        terms = [T("a", ["f0", "f1"], "仲間と作る"), T("b", ["f0", "f1"], "仲間と作る"), T("c", ["f4", "f5"], "命令を実装")]
        sim, _ = space.similarity(terms, facts)
        self.assertGreater(sim[0][1], sim[0][2])
        xyz = space.coordinates(sim)
        d = lambda i, j: sum((xyz[i][k] - xyz[j][k]) ** 2 for k in range(3))
        self.assertLess(d(0, 1), d(0, 2))

    def test_page_has_3d_mode(self):
        page = (Path(view.__file__).parent / "assets" / "view.html").read_text(encoding="utf-8")
        self.assertIn('data-mode="3d"', page)
        self.assertIn("function renderSpace", page)


if __name__ == "__main__":
    unittest.main()
