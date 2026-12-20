"""Set up a home and run one reflection pass with a subscription CLI (design 3, 4).

Providers: Claude Code (restricted mode) and Codex (workspace-write sandbox).
API keys are removed from the environment and the subscription login is checked
before any request (agent_backend.py, plus the stricter checks below).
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


INHERITED_PREFIXES = ("CLAUDE_CODE_", "ANTHROPIC_", "CLAUDECODE", "CLAUDE_AGENT_", "OPENAI_", "CODEX_")
KEEP = ("CODEX_HOME",)   # where Codex keeps its ChatGPT login
CODEX_MODEL = "gpt-6.2-sol"
CODEX_EFFORT = "high"


def clean_environment(env):
    """Drop every Claude/Anthropic/OpenAI variable inherited from the caller.

    Launched from inside another Claude Code session, the child would otherwise
    inherit that host's settings, e.g. CLAUDE_CODE_SIMPLE=1, which skips the
    OAuth (subscription) login and authenticates with API credentials only.
    """
    return {k: v for k, v in env.items() if k in KEEP or not k.startswith(INHERITED_PREFIXES)}


class PlanError(RuntimeError):
    pass


def require_subscription_plan(directory, env, runner=subprocess.run):
    """Refuse unless the CLI reports a claude.ai login with a subscription plan.

    `loggedIn` with `authMethod: claude.ai` is not enough: an account without a
    plan sends requests to API credits ("Credit balance is too low").
    """
    try:
        result = runner(["claude", "auth", "status", "--json"], cwd=directory, env=env, text=True,
                        encoding="utf-8", capture_output=True, timeout=20, check=False)
        status = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError) as e:
        raise PlanError(f"could not read the Claude Code login status: {e}") from e
    plan = status.get("subscriptionType") if isinstance(status, dict) else None
    # "apiKeySource" (e.g. "/login managed key") means the CLI holds an API key
    # created by a Console login: requests are billed per token.
    key_source = status.get("apiKeySource") if isinstance(status, dict) else None
    if not (isinstance(status, dict) and status.get("loggedIn") is True
            and status.get("authMethod") == "claude.ai"
            and status.get("apiProvider", "firstParty") == "firstParty" and plan and not key_source):
        raise PlanError(
            "Claude Code does not report a subscription plan for this login "
            f"(authMethod={status.get('authMethod') if isinstance(status, dict) else None}, "
            f"subscriptionType={plan}, apiKeySource={key_source}); "
            "requests could be billed to API credits, so nothing was sent. "
            "Log in with the subscription account (claude auth login) and check `claude auth status`."
        )
    return plan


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


def require_codex_chatgpt(directory, env, runner=subprocess.run):
    """Codex must be logged in with ChatGPT (subscription), not an API key."""
    try:
        result = runner(["codex", "login", "status"], cwd=directory, env=env, text=True,
                        encoding="utf-8", capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PlanError(f"could not read the Codex login status: {e}") from e
    text = (result.stdout or "") + (result.stderr or "")
    if result.returncode or "Logged in using ChatGPT" not in text:
        raise PlanError("Codex is not logged in with ChatGPT; requests could be billed to an API key, "
                        "so nothing was sent. Run `codex login` with the ChatGPT account.")
    return "chatgpt"


def codex_command(home, prompt, model=CODEX_MODEL, effort=CODEX_EFFORT):
    """Codex in the workspace-write sandbox: writes only inside the home, no
    network, no user config or exec rules, nothing persisted."""
    return [
        "codex", "exec", "--json",
        "--sandbox", "workspace-write",
        "-c", "sandbox_workspace_write.network_access=false",
        "-c", "approval_policy=\"never\"",
        "-c", f"model_reasoning_effort=\"{effort}\"",
        "--model", model,
        "-C", str(home),
        "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
        prompt,
    ]


def parse_codex_events(stdout):
    """Sum token usage and count turns from `codex exec --json` events."""
    usage, turns, failed, last = {}, 0, False, None
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "turn.completed":
            turns += 1
            for key, value in (event.get("usage") or {}).items():
                if isinstance(value, (int, float)):
                    usage[key] = usage.get(key, 0) + value
        elif kind in ("turn.failed", "error"):
            failed = True
        elif kind == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
            last = event["item"].get("text")
    return {"num_turns": turns, "usage": usage, "is_error": failed, "result": last}


MODES = ("read", "consolidate")


def build_prompt(run_id, purpose_name, purpose_text, mode="read"):
    task = ("Follow AGENTS.md in this directory for one reflection pass."
            if mode == "read" else
            "Follow the section 'Consolidation pass' of AGENTS.md in this directory: "
            "do not read new material; reorganise and re-judge what the store already holds.")
    return (
        f"Run ID: {run_id}\n"
        f"Mode: {mode}\n"
        f"Purpose file: purposes/{purpose_name}.yaml\n"
        f"Check command (run it exactly like this): {KB} check\n\n"
        f"{task} The purpose is:\n\n"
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
        dry_run=False, runner=subprocess.run, backend=None, log=print, plan_runner=subprocess.run,
        mode="read"):
    home = Path(home).resolve()
    guard_writable(home)
    if provider not in ("claude-code", "codex"):
        raise RunError(f"unknown provider {provider}; use claude-code or codex")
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
    suffix = 1
    while run_dir.exists():                       # two runs in the same second
        suffix += 1
        run_dir = store.data / "runs" / f"{run_id}-{suffix}"
    run_id = run_dir.name
    run_dir.mkdir(parents=True)
    (store.data / "INDEX.md").write_text(index_mod.build(store), encoding="utf-8")
    for name in ("AGENTS.md", "CLAUDE.md"):
        shutil.copyfile(PROCEDURE, home / name)
    if mode not in MODES:
        raise RunError(f"unknown mode {mode}; use {' or '.join(MODES)}")
    prompt = build_prompt(run_id, purpose, purpose_text, mode)
    if provider == "codex":
        command = codex_command(home, prompt)
        shown = command[:-1] + ["<prompt>"]
    else:
        command = claude_command(prompt, turns)
        shown = command[:2] + ["<prompt>"] + command[3:]
    snapshot = _snapshot(store, purpose)
    before = _summary(store)
    record = {"run": run_id, "provider": provider, "purpose": purpose, "mode": mode, "max_turns": turns,
              "command": shown, "before": before,
              "unread_at_start": snapshot}
    (run_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    if dry_run:
        record["status"] = "dry-run"
        (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return record

    backend = backend or _backend()
    env = clean_environment(backend._subscription_environment())
    try:                                                 # both raise before any inference
        backend._check_subscription(provider, str(home))
        if provider == "codex":
            record["plan"] = require_codex_chatgpt(home, env, runner=plan_runner)
        else:
            record["plan"] = require_subscription_plan(home, env, runner=plan_runner)
    except Exception as e:
        record.update(status="refused", reason=str(e))
        (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        raise
    env["APPLAUD_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    log(f"run {run_id}: starting {provider}" + (f" (max {turns} turns)" if provider == "claude-code" else ""))
    started = time.monotonic()
    try:
        result = runner(command, cwd=home, env=env, text=True, encoding="utf-8",
                        capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        record.update(status="timeout", seconds=round(time.monotonic() - started, 1))
        (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        raise RunError(f"{provider} did not finish within {timeout} s")
    record["seconds"] = round(time.monotonic() - started, 1)
    record["exit_code"] = result.returncode
    suffix = "jsonl" if provider == "codex" else "json"
    (run_dir / f"agent_stdout.{suffix}").write_text(result.stdout or "", encoding="utf-8")
    (run_dir / "agent_stderr.txt").write_text(result.stderr or "", encoding="utf-8")
    if provider == "codex":
        agent = parse_codex_events(result.stdout)
    else:
        try:
            agent = json.loads(result.stdout)
        except (json.JSONDecodeError, TypeError):
            agent = {}
    record["agent"] = {k: agent.get(k) for k in
                       ("subtype", "is_error", "num_turns", "duration_ms", "usage", "total_cost_usd", "result")}

    after_store = load(home)
    record["after"] = _summary(after_store)
    record["issues"] = [vars(i) for i in after_store.issues]
    ok = result.returncode == 0 and not agent.get("is_error") and not after_store.errors
    record["status"] = "ok" if ok else "failed"
    if ok and mode == "read":
        state_path = store.data / "state" / f"{purpose}.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"sources": {}}
        for source_id, lines in snapshot.items():
            state["sources"][source_id] = {"lines_read": lines}
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if ok:
        refreshed = load(home)
        (store.data / "INDEX.md").write_text(index_mod.build(refreshed), encoding="utf-8")
    (run_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record
