"""GitHub Actions through GitHub's REST API, with the profile's own token.

The token (a fine-grained personal access token with Actions read/write, or a classic one with
`repo` and `workflow`) lives on the profile's laptops (client connector_keys.py), never on the
server: a run asks the laptops for it (runs.py) and keeps it only in memory while it runs.

The model never writes a request. It fills in structured fields (repo, workflow, ref, inputs),
validated in models/action.py, and Rigsby builds the request itself. Only these exist:

    GET  /user/repos                                     list repositories you can access   (read)
    GET  /repos/REPO/actions/workflows                   list a repository's workflows      (read)
    GET  /repos/REPO/actions[/workflows/W]/runs          recent runs and their status       (read)
    POST /repos/REPO/actions/workflows/W/dispatches      trigger a workflow                 (needs your approval)
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from rigsby_core.connectors import valid_token
from rigsby_core.models.task import StepResult

API = "https://api.github.com"
TIMEOUT = 30.0
MAX_LISTED = 30


class GitHubError(Exception):
    pass


@dataclass
class GitHubSetup:
    token: str = ""
    # Used when the user doesn't name a repository, e.g. "Rahul-Baradol/rigsby". Empty: ask.
    default_repo: str = ""


def _path(value: str) -> str:
    return quote(value, safe="")


class GitHub:
    def __init__(self, setup: GitHubSetup, transport: httpx.BaseTransport | None = None,
                 run_lookup_delay: float = 3.0):
        self.setup = setup
        self.http = httpx.Client(base_url=API, timeout=TIMEOUT, transport=transport, follow_redirects=False,
                                 headers={"Authorization": f"Bearer {setup.token}",
                                          "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "rigsby"})
        # A new run takes a moment to appear in the runs list after a dispatch.
        self.run_lookup_delay = run_lookup_delay

    @classmethod
    def from_keys(cls, keys: Any, transport: httpx.BaseTransport | None = None) -> "GitHub | None":
        """From what a laptop sent ({"token", "default_repo"}); None without a token."""
        if not isinstance(keys, dict):
            return None
        if not valid_token(keys.get("token")):
            return None
        return cls(GitHubSetup(keys["token"].strip(), str(keys.get("default_repo") or "").strip()[:140]), transport=transport)

    def close(self) -> None:
        self.http.close()

    def _call(self, method: str, path: str, **kwargs) -> Any:
        try:
            res = self.http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise GitHubError(f"couldn't reach GitHub ({type(e).__name__})") from e
        if res.status_code == 401:
            raise GitHubError("GitHub rejected the token; set a new one with `rigsby github token`")
        if res.status_code >= 400:
            try:
                message = str(res.json().get("message") or "")
            except ValueError:
                message = ""
            raise GitHubError(f"HTTP {res.status_code}" + (f": {message[:200]}" if message else ""))
        if res.status_code == 204 or not res.content:
            return None
        try:
            return res.json()
        except ValueError as e:
            raise GitHubError("unexpected answer from GitHub") from e

    def _workflow_id(self, repo: str, workflow: str) -> str:
        """A workflow file name as is; an exact workflow name looked up to its file."""
        if workflow.endswith((".yml", ".yaml")) or workflow.isdigit():
            return workflow
        items = (self._call("GET", f"/repos/{repo}/actions/workflows", params={"per_page": 100}) or {}).get("workflows") or []
        for w in items:
            if str(w.get("name", "")).lower() == workflow.lower():
                return str(w.get("path", "")).rsplit("/", 1)[-1] or str(w.get("id"))
        raise GitHubError(f"no workflow called {workflow!r} in {repo}")

    # --- reads -----------------------------------------------------------------------------

    def repos(self, query: str | None) -> StepResult:
        try:
            items = self._call("GET", "/user/repos", params={"per_page": 100, "sort": "pushed"}) or []
        except GitHubError as e:
            return StepResult(False, f"GitHub: could not list repositories: {e}")
        names = [r["full_name"] for r in items if isinstance(r, dict) and isinstance(r.get("full_name"), str)]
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
            items = (self._call("GET", f"/repos/{repo}/actions/workflows", params={"per_page": 100}) or {}).get("workflows") or []
        except GitHubError as e:
            return StepResult(False, f"GitHub: could not list workflows in {repo}: {e}")
        if not items:
            return StepResult(True, f"{repo} has no workflows.")
        listed = "; ".join(f"{w.get('name', '?')} (file {str(w.get('path', '')).rsplit('/', 1)[-1]}, {w.get('state', '?')})"
                           for w in items[:MAX_LISTED])
        return StepResult(True, f"Workflows in {repo}: {listed}")

    def _runs(self, repo: str, workflow: str | None, limit: int) -> list[dict[str, Any]]:
        path = f"/repos/{repo}/actions/runs"
        if workflow:
            path = f"/repos/{repo}/actions/workflows/{_path(self._workflow_id(repo, workflow))}/runs"
        return (self._call("GET", path, params={"per_page": limit}) or {}).get("workflow_runs") or []

    def runs(self, repo: str, workflow: str | None = None, limit: int = 5) -> StepResult:
        try:
            items = self._runs(repo, workflow, limit)
        except GitHubError as e:
            return StepResult(False, f"GitHub: could not list runs in {repo}: {e}")
        if not items:
            return StepResult(True, f"No runs found in {repo}" + (f" for {workflow}." if workflow else "."))
        return StepResult(True, f"Recent runs in {repo}: " + "; ".join(_describe_run(r) for r in items))

    # --- trigger ---------------------------------------------------------------------------

    def trigger(self, repo: str, workflow: str, ref: str | None = None,
                inputs: dict[str, str] | None = None) -> StepResult:
        """Never retried: a failed trigger is reported, not repeated."""
        try:
            workflow_id = self._workflow_id(repo, workflow)
            if not ref:
                ref = str((self._call("GET", f"/repos/{repo}") or {}).get("default_branch") or "main")
            body: dict[str, Any] = {"ref": ref}
            if inputs:
                body["inputs"] = {str(k): str(v) for k, v in inputs.items()}
            self._call("POST", f"/repos/{repo}/actions/workflows/{_path(workflow_id)}/dispatches", json=body)
        except GitHubError as e:
            return StepResult(False, f"GitHub: workflow NOT started: {e}")
        message = f"Started workflow {workflow} in {repo} on {ref}."
        if self.run_lookup_delay:
            time.sleep(self.run_lookup_delay)
        try:
            latest = self._runs(repo, workflow_id, 1)
            if latest:
                message += f" Latest run: {_describe_run(latest[0])}"
        except GitHubError:
            pass  # the trigger itself worked; the link is a bonus
        return StepResult(True, message)


def _describe_run(run: dict[str, Any]) -> str:
    state = run.get("conclusion") or run.get("status") or "?"
    return (f"{run.get('name', '?')} on {run.get('head_branch', '?')} ({run.get('event', '?')}): {state}, "
            f"started {run.get('created_at', '?')} {run.get('html_url', '')}").strip()
