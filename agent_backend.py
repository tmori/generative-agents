"""Text requests to a user-selected, locally authenticated coding agent."""

import json
import os
from pathlib import Path
import subprocess
import tempfile


AGENT_PROVIDERS = ("codex", "claude-code")
PROVIDERS = (*AGENT_PROVIDERS, "openai")
INSTRUCTIONS = (
    "You are the language-model component of the Applaud reflection engine. "
    "Answer the supplied request using only its input; do not use tools, "
    "access files or modify anything. Follow the requested response format.\n\n"
)


class AgentError(RuntimeError):
    pass


def selected_provider():
    provider = os.environ.get("APPLAUD_PROVIDER")
    if provider not in PROVIDERS:
        raise AgentError("Select APPLAUD_PROVIDER=codex or claude-code (openai is legacy opt-in).")
    return provider


def _subscription_environment():
    env = os.environ.copy()
    for name in (
        "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        env.pop(name, None)
    return env


def _check_subscription(provider, directory):
    command = (["codex", "login", "status"] if provider == "codex"
               else ["claude", "--restricted", "auth", "status", "--json"])
    try:
        result = subprocess.run(
            command, cwd=directory, env=_subscription_environment(), text=True,
            encoding="utf-8", capture_output=True, timeout=20, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as error:
        raise AgentError(f"Could not check {provider} CLI login.") from error
    if provider == "codex":
        logged_in = "Logged in using ChatGPT" in result.stdout + result.stderr
    else:
        try:
            status = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise AgentError("Claude Code returned an invalid login status.") from error
        logged_in = (isinstance(status, dict) and status.get("loggedIn") is True
                     and status.get("authMethod") == "claude.ai"
                     and status.get("apiProvider", "firstParty") == "firstParty")
    if result.returncode or not logged_in:
        raise AgentError(f"{provider} requires a subscription-account login; no inference was requested.")


def _execute(command, prompt, directory):
    try:
        timeout = int(os.environ.get("APPLAUD_TIMEOUT_SECONDS", "300"))
        if timeout <= 0:
            raise ValueError
    except ValueError as error:
        raise AgentError("APPLAUD_TIMEOUT_SECONDS must be a positive integer.") from error
    try:
        result = subprocess.run(
            command, input=prompt, cwd=directory, env=_subscription_environment(),
            text=True, encoding="utf-8",
            capture_output=True, timeout=timeout, check=False,
        )
    except FileNotFoundError as error:
        raise AgentError(f"{command[0]} CLI is not installed or not on PATH.") from error
    except subprocess.TimeoutExpired as error:
        raise AgentError(f"{command[0]} timed out after {timeout} seconds.") from error
    if result.returncode:
        raise AgentError(
            f"{command[0]} exited with status {result.returncode}. "
            "Check CLI authentication and available usage; no other provider was called."
        )
    return result.stdout


def _codex_response(prompt, directory, model, schema):
    command = [
        "codex", "--ask-for-approval", "never", "exec", "--sandbox", "read-only",
        "--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "--json",
    ]
    if model:
        command.extend(["--model", model])
    if schema is not None:
        path = Path(directory) / "response-schema.json"
        path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
        command.extend(["--output-schema", str(path)])
    command.append("-")
    result = _execute(command, prompt, directory)
    answer = None
    completed = False
    for line in result.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as error:
            raise AgentError("Codex returned an invalid JSONL event.") from error
        if event.get("type") == "turn.completed":
            completed = True
        elif event.get("type") in {"turn.failed", "error"}:
            raise AgentError("Codex did not complete the requested turn.")
        elif event.get("type") == "item.completed":
            item = event.get("item", {})
            if item.get("type") == "agent_message":
                answer = item.get("text")
    if not completed or not isinstance(answer, str) or not answer.strip():
        raise AgentError("Codex did not return a completed text response.")
    return answer


def _claude_response(prompt, directory, model, schema):
    command = [
        "claude", "--print", "--output-format", "json", "--no-session-persistence",
        "--restricted", "--tools", "", "--strict-mcp-config", "--mcp-config",
        '{"mcpServers":{}}', "--disable-slash-commands",
    ]
    if model:
        command.extend(["--model", model])
    if schema is not None:
        command.extend(["--json-schema", json.dumps(schema, ensure_ascii=False)])
    result = _execute(command, prompt, directory)
    try:
        data = json.loads(result)
    except json.JSONDecodeError as error:
        raise AgentError("Claude Code returned invalid JSON.") from error
    if not isinstance(data, dict) or data.get("is_error") or data.get("subtype") != "success":
        raise AgentError("Claude Code did not complete the requested turn.")
    if schema is not None and data.get("structured_output") is not None:
        return json.dumps(data["structured_output"], ensure_ascii=False)
    answer = data.get("result")
    if not isinstance(answer, str) or not answer.strip():
        raise AgentError("Claude Code did not return a text response.")
    return answer


def request(prompt, *, provider=None, schema=None):
    """Send a prompt through the chosen CLI; return only its final answer."""
    provider = selected_provider() if provider is None else provider
    if provider not in AGENT_PROVIDERS:
        raise AgentError(f"Unsupported agent provider: {provider}")
    model = os.environ.get("APPLAUD_MODEL")
    backend = {"codex": _codex_response, "claude-code": _claude_response}[provider]
    with tempfile.TemporaryDirectory(prefix="applaud-agent-") as directory:
        _check_subscription(provider, directory)
        return backend(INSTRUCTIONS + prompt, directory, model, schema)
