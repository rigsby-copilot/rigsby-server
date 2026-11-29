"""Claude Code CLI as the reasoning engine.

Each decision is one stateless `claude -p` call with ALL tools disabled (`--tools ""`),
no MCP servers and no session persistence, so the model can only look and answer; it can
never run commands on the laptop. The screenshot is passed inline via stream-json input.

Starting `claude` takes over a second, so after each decision the next process is started
right away ("prewarmed") and waits for its input while the phone carries out the action.

With `mcp=True` and an explicit list of allowed connector tools, the class can also use claude.ai
connectors: built-in tools stay disabled and anything not listed is denied. (Rigsby's own Slack, GitHub
and Atlas actions don't: they call those services directly with the profile's keys.)
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# Sonnet: ~0.5s faster per step than the CLI's default model (measured on a typical step).
# Override with --model (e.g. opus) or RIGSBY_MODEL.
DEFAULT_MODEL = "sonnet"


class ReasoningError(Exception):
    pass


@dataclass
class CLIResult:
    output: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)


class ClaudeCLI:
    def __init__(
        self,
        model: str | None = None,
        binary: str | None = None,
        timeout: float = 180.0,
        workdir: Path | None = None,
        prewarm: bool = True,
        *,
        mcp: bool = False,
        allowed_tools: list[str] | tuple[str, ...] = (),
        ready_delay: float = 0.0,
    ):
        self.model = model or os.environ.get("RIGSBY_MODEL") or DEFAULT_MODEL
        self.binary = binary or os.environ.get("RIGSBY_CLAUDE_BIN") or shutil.which("claude") or "claude"
        self.timeout = timeout
        self.workdir = workdir
        self.prewarm = prewarm
        # mcp=False: no MCP servers at all. mcp=True: the user's claude.ai connectors load, but only
        # `allowed_tools` may be called (dontAsk denies everything else).
        self.mcp = mcp
        self.allowed_tools = tuple(allowed_tools)
        # Connectors connect in the background after `claude` starts; give them this long
        # (counted from the spawn, so a prewarmed process is usually ready at once).
        self.ready_delay = ready_delay
        self._warm: tuple[tuple, subprocess.Popen] | None = None

    def command(self, system_prompt: str, schema: dict[str, Any] | None) -> list[str]:
        cmd = [
            self.binary,
            "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--tools", "",
            "--no-session-persistence",
            "--system-prompt", system_prompt,
        ]
        if schema is not None:
            cmd += ["--json-schema", json.dumps(schema)]
        if self.mcp:
            cmd += ["--permission-mode", "dontAsk"]
            if self.allowed_tools:
                cmd += ["--allowedTools", ",".join(self.allowed_tools)]
        else:
            cmd.append("--strict-mcp-config")
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    def decide(self, system_prompt: str, content: list[dict[str, Any]], schema: dict[str, Any]) -> dict[str, Any]:
        return self.run(system_prompt, content, schema).output

    def run(self, system_prompt: str, content: list[dict[str, Any]],
            schema: dict[str, Any] | None) -> CLIResult:
        """One call; returns the structured answer plus every stream-json event (tool calls etc.)."""
        message = {"type": "user", "message": {"role": "user", "content": content}}
        cmd = self.command(system_prompt, schema)
        key = (tuple(cmd), str(self.workdir))
        proc = self._take_warm(key) or self._spawn(cmd)
        if self.ready_delay > 0:
            remaining = self.ready_delay - (time.monotonic() - _started.get(proc.pid, 0.0))
            if remaining > 0:
                time.sleep(remaining)
        try:
            stdout, stderr = proc.communicate(json.dumps(message) + "\n", timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            proc.kill()
            proc.communicate()
            raise ReasoningError(f"Claude did not answer within {self.timeout:.0f}s") from e
        finally:
            _live.discard(proc)
            _started.pop(proc.pid, None)
        if self.prewarm:
            # Ready for the next decision, which usually has the same system prompt.
            try:
                self._warm = (key, self._spawn(cmd))
            except ReasoningError:
                self._warm = None
        return CLIResult(parse_cli_output(stdout, stderr, proc.returncode), parse_events(stdout))

    def warm_up(self, system_prompt: str, schema: dict[str, Any] | None) -> None:
        """Start the process for a call that is likely to come soon, so it is ready by then."""
        cmd = self.command(system_prompt, schema)
        key = (tuple(cmd), str(self.workdir))
        if self._warm is not None and self._warm[0] == key and self._warm[1].poll() is None:
            return
        self.close()
        try:
            self._warm = (key, self._spawn(cmd))
        except ReasoningError:
            self._warm = None

    def close(self) -> None:
        """Stop the prewarmed process, if any (call when a run ends)."""
        if self._warm is not None:
            _, proc = self._warm
            self._warm = None
            _kill(proc)

    def _take_warm(self, key: tuple) -> subprocess.Popen | None:
        if self._warm is None:
            return None
        warm_key, proc = self._warm
        self._warm = None
        if warm_key == key and proc.poll() is None:
            return proc
        _kill(proc)  # the prompt changed (e.g. memory was edited) or it exited
        return None

    def _spawn(self, cmd: list[str]) -> subprocess.Popen:
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, cwd=self.workdir,
            )
        except FileNotFoundError as e:
            raise ReasoningError(f"Claude Code CLI not found ({self.binary}). Install it or set RIGSBY_CLAUDE_BIN.") from e
        _live.add(proc)
        _started[proc.pid] = time.monotonic()
        return proc


_live: set[subprocess.Popen] = set()
_started: dict[int, float] = {}


def _kill(proc: subprocess.Popen) -> None:
    _live.discard(proc)
    _started.pop(proc.pid, None)
    if proc.poll() is None:
        proc.kill()
    try:
        proc.communicate(timeout=2)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass


@atexit.register
def _kill_all() -> None:
    for proc in list(_live):
        _kill(proc)


def parse_events(stdout: str) -> list[dict[str, Any]]:
    events = []
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events


def parse_cli_output(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    result = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = event
    if result is None:
        raise ReasoningError(f"Claude CLI produced no result (exit {returncode}): {stderr.strip()[-500:]}")
    if result.get("is_error") or result.get("subtype") not in (None, "success"):
        raise ReasoningError(f"Claude CLI error ({result.get('subtype')}): {str(result.get('result'))[:500]}")

    structured = result.get("structured_output")
    if isinstance(structured, dict):
        return structured
    return extract_json(str(result.get("result", "")))


def extract_json(text: str) -> dict[str, Any]:
    """Fallback when structured output is absent: take the first JSON object in the text."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [fenced.group(1)] if fenced else []
    start = text.find("{")
    if start != -1:
        candidates.append(text[start : text.rfind("}") + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise ReasoningError(f"Could not find a JSON decision in Claude's reply: {text[:300]}")
