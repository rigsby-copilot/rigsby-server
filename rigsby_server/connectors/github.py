"""GitHub Actions through the `gh` CLI, without the phone.

The model never writes a command. It fills in structured fields (repo, workflow, ref, inputs),
which are validated in models/action.py, and Rigsby builds the `gh` argument list itself and runs
it without a shell. Only these commands exist:

    gh api user/repos ...              list repositories you can access   (read)
    gh workflow list -R REPO           list a repository's workflows      (read)
    gh run list -R REPO [-w WORKFLOW]  recent runs and their status       (read)
    gh workflow run -R REPO ...        trigger a workflow                 (needs your approval)

Inputs are passed with -f (raw strings); -F is never used because it reads files for "@path" values.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from rigsby_core.config import config_dir
from rigsby_core.models.task import StepResult

TIMEOUT = 60.0
MAX_LISTED = 30


class GitHubError(Exception):
    pass


@dataclass
class GitHubSetup:
    enabled: bool = True
    # Used when the user doesn't name a repository, e.g. "Rahul-Baradol/rigsby". Empty: ask.
    default_repo: str = ""


def setup_path() -> Path:
    return config_dir() / "github.json"


def load_setup() -> GitHubSetup | None:
    path = setup_path()
    if not path.exists():
        return None
    try:
        return GitHubSetup(**json.loads(path.read_text()))
    except (ValueError, TypeError):
        return None


def save_setup(setup: GitHubSetup) -> Path:
    path = setup_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(setup), indent=2))
    return path


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _run_gh(args: list[str]) -> subprocess.CompletedProcess:
    binary = shutil.which("gh")
    if binary is None:
        raise GitHubError("the GitHub CLI (gh) is not installed")
    try:
        return subprocess.run([binary, *args], capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        raise GitHubError(f"gh did not finish within {TIMEOUT:.0f}s") from e


def check_auth(runner: Runner = _run_gh) -> str:
    """The signed-in account, or raises GitHubError explaining what to do."""
    proc = runner(["api", "user", "--jq", ".login"])
    if proc.returncode != 0:
        raise GitHubError("gh is not signed in: run `gh auth login` (it needs the 'workflow' scope).")
    return proc.stdout.strip()


class GitHub:
    def __init__(self, setup: GitHubSetup, runner: Runner = _run_gh, run_lookup_delay: float = 3.0):
        self.setup = setup
        self.runner = runner
        # A new run takes a moment to appear in `gh run list` after `gh workflow run`.
        self.run_lookup_delay = run_lookup_delay

    @classmethod
    def from_config(cls) -> "GitHub | None":
        setup = load_setup()
        return cls(setup) if setup is not None and setup.enabled else None

    def _gh(self, args: list[str]) -> str:
        proc = self.runner(args)
        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise GitHubError(message[-1][:300] if message else f"gh exited with {proc.returncode}")
        return proc.stdout

    def _json(self, args: list[str]) -> Any:
        try:
            return json.loads(self._gh(args) or "null")
        except ValueError as e:
            raise GitHubError(f"unexpected output from gh: {e}") from e

    # --- reads -----------------------------------------------------------------------------

    def repos(self, query: str | None) -> StepResult:
        try:
            names = self._json(["api", "user/repos?per_page=100&sort=pushed", "--jq", "[.[].full_name]"])
        except GitHubError as e:
            return StepResult(False, f"GitHub: could not list repositories: {e}")
        names = [n for n in names or [] if isinstance(n, str)]
        if query:
            words = query.lower().split()
            names = [n for n in names if all(w in n.lower() for w in words)]
        if not names:
            return StepResult(True, f"No repository matches '{query}' among your 100 most recently pushed.")
        default = f" Default repository: {self.setup.default_repo}." if self.setup.default_repo else ""
        return StepResult(True, "Repositories (most recently pushed first): "
                          + ", ".join(names[:MAX_LISTED]) + default)

    def workflows(self, repo: str) -> StepResult:
        try:
            items = self._json(["workflow", "list", "-R", repo, "--all", "--json", "name,path,state"])
        except GitHubError as e:
            return StepResult(False, f"GitHub: could not list workflows in {repo}: {e}")
        if not items:
            return StepResult(True, f"{repo} has no workflows.")
        listed = "; ".join(f"{w['name']} (file {w['path'].rsplit('/', 1)[-1]}, {w['state']})" for w in items[:MAX_LISTED])
        return StepResult(True, f"Workflows in {repo}: {listed}")

    def runs(self, repo: str, workflow: str | None = None, limit: int = 5) -> StepResult:
        args = ["run", "list", "-R", repo, "-L", str(limit),
                "--json", "databaseId,workflowName,headBranch,event,status,conclusion,createdAt,url"]
        if workflow:
            args += ["-w", workflow]
        try:
            items = self._json(args)
        except GitHubError as e:
            return StepResult(False, f"GitHub: could not list runs in {repo}: {e}")
        if not items:
            return StepResult(True, f"No runs found in {repo}" + (f" for {workflow}." if workflow else "."))
        return StepResult(True, f"Recent runs in {repo}: " + "; ".join(_describe_run(r) for r in items))

    # --- trigger ---------------------------------------------------------------------------

    def trigger(self, repo: str, workflow: str, ref: str | None = None,
                inputs: dict[str, str] | None = None) -> StepResult:
        """Never retried: a failed trigger is reported, not repeated."""
        args = ["workflow", "run", "-R", repo]
        if ref:
            args.append(f"--ref={ref}")
        for key, value in (inputs or {}).items():
            args += ["-f", f"{key}={value}"]
        args += ["--", workflow]
        try:
            self._gh(args)
        except GitHubError as e:
            return StepResult(False, f"GitHub: workflow NOT started: {e}")
        message = f"Started workflow {workflow} in {repo}" + (f" on {ref}" if ref else "") + "."
        if self.run_lookup_delay:
            time.sleep(self.run_lookup_delay)
        try:
            latest = self._json(["run", "list", "-R", repo, "-w", workflow, "-L", "1",
                                 "--json", "databaseId,workflowName,headBranch,event,status,conclusion,createdAt,url"])
            if latest:
                message += f" Latest run: {_describe_run(latest[0])}"
        except GitHubError:
            pass  # the trigger itself worked; the link is a bonus
        return StepResult(True, message)


def _describe_run(run: dict[str, Any]) -> str:
    state = run.get("conclusion") or run.get("status") or "?"
    return (f"{run.get('workflowName', '?')} on {run.get('headBranch', '?')} ({run.get('event', '?')}): {state}, "
            f"started {run.get('createdAt', '?')} {run.get('url', '')}").strip()
