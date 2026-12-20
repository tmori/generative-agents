"""Set up a home and run one reflection pass with a subscription CLI (design 3, 4).

Only the subscription-login Claude Code CLI is supported here (Codex: stage 4).
API keys are removed from the environment and the login is checked before any
request, by the same code the agent-backed Applaud uses (agent_backend.py).
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import yaml

from . import index as index_mod
from .store import REPO_ROOT, guard_writable, load

ASSETS = Path(__file__).resolve().parent / "assets"
PROCEDURE = ASSETS / "AGENTS.md"
SAMPLE_PURPOSE = REPO_ROOT / "purposes" / "praise.yaml"
KB = REPO_ROOT / "tools" / "kb"
SAMPLE_AUTHOR = "kanetugu2018"
DEFAULT_MAX_TURNS = 60
DEFAULT_TIMEOUT = 1800
EDIT_TOOLS = ("Read", "Grep", "Glob", "Write", "Edit")


class RunError(RuntimeError):
    pass


# ------------------------------------------------------------------ init

INPUTS_TEMPLATE = """# Inputs: plain UTF-8 text files you place under raw/ (design 2.0).
# `kb add` (later stage) copies new files and appended lines into applaud_data.
inputs: []
#  - id: diary
#    files: ["raw/diary/*.md"]
#    author: your-name
"""


def init_home(home, sample=False, allow_repo_home=False):
    home = Path(home).resolve()
    guard_writable(home, allow_repo_home)
    data = home / "applaud_data"
    if data.exists() and any(data.iterdir()):
        raise RunError(f"{data} already has data; init only creates an empty store.")
    for sub in ("documents/dbs", "reflections_data/data_model", "facts", "state", "runs"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    (home / "purposes").mkdir(exist_ok=True)
    (home / "raw").mkdir(exist_ok=True)
    shutil.copyfile(SAMPLE_PURPOSE, home / "purposes" / "praise.yaml")
    if not (home / "inputs.yaml").exists():
        (home / "inputs.yaml").write_text(INPUTS_TEMPLATE, encoding="utf-8")
    listing = data / "documents" / "document.list"
    metadata = {}
    if sample:
        source = REPO_ROOT / "applaud_data"
        ids = [line.strip() for line in (source / "documents" / "document.list").read_text(
            encoding="utf-8").splitlines() if line.strip()]
        for source_id in ids:
            shutil.copyfile(source / "documents" / "dbs" / source_id, data / "documents" / "dbs" / source_id)
        listing.write_text("\n".join(ids) + "\n", encoding="utf-8")
        meta_path = source / "documents" / "source_metadata.json"
        metadata = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        for source_id in ids:
            metadata.setdefault(source_id, {})["author"] = SAMPLE_AUTHOR
        for path in sorted((source / "reflections_data" / "data_model").glob("*.json")):
            shutil.copyfile(path, data / "reflections_data" / "data_model" / path.name)
    else:
        listing.write_text("", encoding="utf-8")
    (data / "documents" / "source_metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return home


# ------------------------------------------------------------------ run

def _run_id():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")


def _backend():
    sys.path.insert(0, str(REPO_ROOT))
    import agent_backend  # noqa: E402  (repository root module)
    return agent_backend


def claude_command(prompt, max_turns):
    """Claude Code in restricted mode: file tools confined to the home, no web,
    no settings or MCP servers of the user, and only `kb check` as a command."""
    check = f"Bash({KB} check)"
    return [
        "claude", "--print", prompt,
        "--output-format", "json",
        "--restricted",
        "--tools", ",".join(EDIT_TOOLS + ("Bash",)),
        "--allowedTools", *EDIT_TOOLS, check,
        "--permission-mode", "dontAsk",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands",
        "--no-session-persistence",
        "--max-turns", str(max_turns),
    ]


def build_prompt(run_id, purpose_name, purpose_text):
    return (
        f"Run ID: {run_id}\n"
        f"Purpose file: purposes/{purpose_name}.yaml\n"
        f"Check command (run it exactly like this): {KB} check\n\n"
        "Follow AGENTS.md in this directory for one reflection pass. The purpose is:\n\n"
        f"```yaml\n{purpose_text}```\n"
    )


def _snapshot(store, purpose):
    """Line counts of the sources with unread lines when the run starts."""
    return {sid: last for sid, _first, last in index_mod.unread(store, purpose)}


def _summary(store):
    known = [k for t in store.terms.values() for k in t.known]
    return {"terms": len(store.terms), "known": len(known), "traced": sum(k.traced for k in known),
            "facts": len(store.facts), "errors": len(store.errors), "warnings": len(store.warnings)}


def run(home, purpose, provider="claude-code", max_turns=None, timeout=DEFAULT_TIMEOUT,
        dry_run=False, runner=subprocess.run, backend=None, log=print):
    home = Path(home).resolve()
    guard_writable(home)
    if provider != "claude-code":
        raise RunError(f"provider {provider} is not supported yet (Codex comes in stage 4)")
    purpose_path = home / "purposes" / f"{purpose}.yaml"
    if not purpose_path.is_file():
        raise RunError(f"{purpose_path} does not exist")
    store = load(home)
    if store.errors:
        raise RunError(f"kb check reports {len(store.errors)} errors; fix them before a run")
    purpose_text = purpose_path.read_text(encoding="utf-8")
    definition = yaml.safe_load(purpose_text) or {}
    turns = max_turns or (definition.get("limits") or {}).get("max_turns") or DEFAULT_MAX_TURNS

    run_id = _run_id()
    run_dir = store.data / "runs" / run_id
    run_dir.mkdir(parents=True)
    (store.data / "INDEX.md").write_text(index_mod.build(store), encoding="utf-8")
    for name in ("AGENTS.md", "CLAUDE.md"):
        shutil.copyfile(PROCEDURE, home / name)
    prompt = build_prompt(run_id, purpose, purpose_text)
    command = claude_command(prompt, turns)
    snapshot = _snapshot(store, purpose)
    before = _summary(store)
    record = {"run": run_id, "provider": provider, "purpose": purpose, "max_turns": turns,
              "command": command[:2] + ["<prompt>"] + command[3:], "before": before,
              "unread_at_start": snapshot}
    (run_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    if dry_run:
        record["status"] = "dry-run"
        (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record

    backend = backend or _backend()
    backend._check_subscription(provider, str(home))      # raises before any inference
    env = backend._subscription_environment()
    env["APPLAUD_HOME"] = str(home)
    log(f"run {run_id}: starting Claude Code (max {turns} turns)")
    started = time.monotonic()
    try:
        result = runner(command, cwd=home, env=env, text=True, encoding="utf-8",
                        capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        record.update(status="timeout", seconds=round(time.monotonic() - started, 1))
        (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        raise RunError(f"Claude Code did not finish within {timeout} s")
    record["seconds"] = round(time.monotonic() - started, 1)
    record["exit_code"] = result.returncode
    (run_dir / "agent_stdout.json").write_text(result.stdout or "", encoding="utf-8")
    (run_dir / "agent_stderr.txt").write_text(result.stderr or "", encoding="utf-8")
    try:
        agent = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        agent = {}
    record["agent"] = {k: agent.get(k) for k in
                       ("subtype", "is_error", "num_turns", "duration_ms", "usage", "total_cost_usd")}

    after_store = load(home)
    record["after"] = _summary(after_store)
    record["issues"] = [vars(i) for i in after_store.issues]
    ok = result.returncode == 0 and not agent.get("is_error") and not after_store.errors
    record["status"] = "ok" if ok else "failed"
    if ok:
        state_path = store.data / "state" / f"{purpose}.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"sources": {}}
        for source_id, lines in snapshot.items():
            state["sources"][source_id] = {"lines_read": lines}
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        refreshed = load(home)
        (store.data / "INDEX.md").write_text(index_mod.build(refreshed), encoding="utf-8")
    (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record
