"""Claude Code jobs: the server only passes them on (rigsby_core/models/job.py).

The server stores no jobs, not even running ones. A new job is handed at once to a connected laptop
that has Claude Code (it asks them, right then); that laptop keeps it, runs it and reports each change,
which the server passes on to your other devices. A list of jobs is gathered live from the laptops
online, so jobs on a laptop that is offline don't show until it is back.

    laptop -> server   jobs.create {prompt, laptop?, folder?, run_at? | when?, past?}  -> job   (laptop: a name or key id)
                       jobs.list                                        -> {jobs, laptops}
                       jobs.cancel {id}                                 -> job
                       event job.changed {job}                          (from the laptop running it)
    server -> laptop   jobs.access, job.add, jobs.list, job.cancel      (client/rigsby_client/jobs.py)
                       event job.changed {job}                          (passed on to the other laptops)
    server -> phone    /jobs/changed {job}                              (it tells the user when a job ends)
    phone  -> server   {"type": "event", "name": "jobs"}                "show me the jobs"
    server -> phone    /jobs/state {jobs, laptops}
    phone  -> server   {"type": "event", "name": "job_action"}          "I want to start or cancel a job"
    server -> phone    /jobs/outbox -> {action: "cancel", id}   (the phone views and cancels; jobs start by a command)
    server -> phone    /jobs/result {ok, message, job?}                 (what happened)

The list is shared: every laptop keeps a copy of the other laptops' jobs (client jobs.py), so `list()`
merges what the online laptops say, the owner's own copy first, else the newest; a job whose laptop
is offline is marked laptop_online false. Each job says which device triggered it (created_by) and
which laptop runs it (laptop, laptop_name).

Jobs are usually created by Rigsby's agent (runs.RunJobs) from a spoken or typed command: it takes the
project's folder from the user's memory. `when` ("18:30", "in 2h", "every day 19:00")
and `past` ("7d": give the job what ended since) are read by the laptop, `when` in its time zone.

The public activity log says only that a job was handed to a laptop or ended, never its prompt.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from rigsby_core.channel import ChannelClosed, RemoteError
from rigsby_core.connection import OperatorError
from rigsby_core.models.job import FINISHED, MAX_PROMPT, RUNNING
from rigsby_server import devices

log = logging.getLogger("rigsby.server")

ACCESS_TIMEOUT = 25.0   # `claude auth status` can take a few seconds on a cold laptop
LIST_TIMEOUT = 10.0
PHONE = "phone"


def laptop_name(key_id: str) -> str:
    device = devices.find("laptop", key_id)
    return (device.name if device and device.name else "laptop").strip() or "laptop"


class JobRelay:
    def __init__(self, laptops, phone, activity=None, email: str = ""):
        self.email = email   # the profile: only its laptops' jobs
        self.laptops = laptops
        self.phone = phone
        self.activity = activity

    # --- asking the laptops -----------------------------------------------------------------------

    def _ask_all(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        """{key_id: answer or the exception} from every connected laptop, asked in parallel."""
        keys = self.laptops.connected()
        if not keys:
            return {}

        def ask(key_id: str) -> Any:
            try:
                return self.laptops.request(key_id, method, params, timeout=timeout)
            except (RemoteError, ChannelClosed, TimeoutError) as e:
                return e

        with ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
            return dict(zip(keys, pool.map(ask, keys)))

    def laptops_state(self) -> list[dict[str, Any]]:
        """Each connected laptop and whether it takes jobs (and why not)."""
        out = []
        for key_id, answer in self._ask_all("jobs.access", {}, ACCESS_TIMEOUT).items():
            past = False   # can it give a job the past ones? (an older Rigsby would silently not)
            if isinstance(answer, dict):
                past = bool(answer.get("past"))
                available, reason, active = bool(answer.get("available")), str(answer.get("reason") or ""), int(answer.get("active") or 0)
            elif isinstance(answer, RemoteError) and answer.kind == "unknown_method":
                # Connected only by a short command (Rigsby isn't running there), or an older Rigsby.
                available, reason, active = False, "Rigsby isn't taking jobs there (update it, then rigsby start)", 0
            else:
                available, reason, active = False, f"Rigsby isn't running there ({_why(answer)})", 0
            out.append({"key_id": key_id, "name": laptop_name(key_id), "available": available, "reason": reason,
                        "active": active, "past": past})
        return sorted(out, key=lambda lap: lap["name"].lower())

    @staticmethod
    def _matches(laptop: dict[str, Any], wanted: str) -> bool:
        wanted = wanted.strip().lower()
        return laptop["name"].lower() == wanted or (len(wanted) >= 4 and laptop["key_id"].lower().startswith(wanted))

    def _choose(self, wanted: str, requester: str, past: bool = False) -> dict[str, Any]:
        state = self.laptops_state()
        if wanted:
            named = [lap for lap in state if self._matches(lap, wanted)]
            if not named:
                online = ", ".join(lap["name"] for lap in state) or "none"
                raise RemoteError("not_found", f"No laptop called {wanted!r} is online (online: {online})")
            if not named[0]["available"]:
                raise RemoteError("no_claude_code", f"{named[0]['name']} can't take jobs: {named[0]['reason']}")
            if past and not named[0]["past"]:
                raise RemoteError("outdated", f"{named[0]['name']} can't give a job your past jobs: update Rigsby there (rigsby update)")
            return named[0]
        able = [lap for lap in state if lap["available"]]
        if not able:
            why = "; ".join(f"{lap['name']}: {lap['reason']}" for lap in state) or "no laptop is online"
            raise RemoteError("no_claude_code", f"No laptop with Claude Code is online to take the job ({why})")
        if past:
            able = [lap for lap in able if lap["past"]]
            if not able:
                raise RemoteError("outdated", "No laptop online can give a job your past jobs: update Rigsby there (rigsby update)")
        return min(able, key=lambda lap: (lap["active"], lap["key_id"] != requester))

    # --- requests ---------------------------------------------------------------------------------

    def create(self, params: dict[str, Any], *, created_by: str, requester: str = "",
               from_phone: bool = False) -> dict[str, Any]:
        prompt = params.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise RemoteError("invalid", "The job has no prompt")
        if len(prompt) > MAX_PROMPT:
            raise RemoteError("too_large", f"The prompt is {len(prompt):,} characters; a job takes up to {MAX_PROMPT:,}.")
        past = str(params.get("past") or "")
        laptop = self._choose(str(params.get("laptop") or ""), requester, past=bool(past))
        try:
            job = self.laptops.request(laptop["key_id"], "job.add", {
                "prompt": prompt, "folder": str(params.get("folder") or ""), "run_at": float(params.get("run_at") or 0),
                "when": str(params.get("when") or ""), "past": past, "created_by": created_by}, timeout=ACCESS_TIMEOUT)
        except (ChannelClosed, TimeoutError) as e:
            raise RemoteError("unreachable", f"{laptop['name']} didn't take the job: {_why(e)}") from e
        if self.activity is not None:
            self.activity.job_handed("Phone" if from_phone or created_by == PHONE else "Laptop")
        return self._annotate(job, laptop["key_id"])

    def list(self) -> dict[str, Any]:
        own: dict[str, dict[str, Any]] = {}     # reported by the laptop that holds the job
        copies: dict[str, dict[str, Any]] = {}  # another laptop's copy (that laptop may be offline)
        for key_id, answer in self._ask_all("jobs.list", {}, LIST_TIMEOUT).items():
            if not isinstance(answer, list):
                continue
            for j in answer:
                if not isinstance(j, dict) or not j.get("id"):
                    continue
                job_id = str(j["id"])
                if not j.get("laptop") or j.get("laptop") == key_id:
                    own[job_id] = self._annotate(j, key_id)
                elif float(j.get("updated_at") or 0) >= float(copies.get(job_id, {}).get("updated_at") or -1):
                    copies[job_id] = self._annotate(j, str(j["laptop"]))
        online = set(self.laptops.connected())
        jobs = [{**j, "laptop_online": j.get("laptop") in online}
                for j in list(own.values()) + [c for k, c in copies.items() if k not in own]]
        active = sorted((j for j in jobs if j.get("status") not in FINISHED),
                        key=lambda j: (j.get("status") != RUNNING, j.get("run_at") or 0, j.get("created_at") or 0))
        done = sorted((j for j in jobs if j.get("status") in FINISHED), key=lambda j: j.get("finished_at") or 0, reverse=True)
        return {"jobs": active + done, "laptops": self.laptops_state()}

    def cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        job_id = str(params.get("id") or "").strip()
        if not job_id:
            raise RemoteError("invalid", "Which job? Give its id (rigsby jobs lists them)")
        direct: RemoteError | None = None   # a Claude Code session the user started: Rigsby doesn't stop those
        for key_id, answer in self._ask_all("job.cancel", {"id": job_id}, LIST_TIMEOUT).items():
            if isinstance(answer, dict):
                return self._annotate(answer, key_id)
            if isinstance(answer, RemoteError) and answer.kind == "direct_session":
                direct = answer
        if direct is not None:
            raise direct
        raise RemoteError("not_found", f"No job {job_id!r} on the laptops online")

    # --- events -----------------------------------------------------------------------------------

    def changed(self, key_id: str, params: dict[str, Any]) -> None:
        """A laptop reported a change to one of its jobs: pass it on to the other devices."""
        job = params.get("job")
        if not isinstance(job, dict):
            return
        job = self._annotate(job, key_id)
        if self.activity is not None and job.get("status") in FINISHED:
            self.activity.job_finished(str(job.get("status")))
        for other in self.laptops.connected():
            if other != key_id:
                self.laptops.notify_one(other, "job.changed", {"job": job})
        if self.phone.connected:
            threading.Thread(target=self._tell_phone, args=("/jobs/changed", {"job": job}), daemon=True,
                             name="rigsby-job-phone").start()

    def from_phone(self) -> None:
        """The phone wants to cancel a job: fetch which (sealed), do it, tell it how it went. (Jobs are started
        from the phone by a command, spoken or typed, through the agent.)"""
        try:
            action = self.phone.call("/jobs/outbox", {}) or {}
        except OperatorError as e:
            log.info("Job action from the phone not fetched: %s", e)
            return
        try:
            if action.get("action") == "cancel":
                job = self.cancel(action)
                result = {"ok": True, "job": job, "message": f"Job {job['id']} on {job['laptop_name']}: {job['status']}."}
            else:
                return
        except RemoteError as e:
            message = e.message
            if e.kind == "not_found":
                message = "That job's laptop isn't online, so it can't be cancelled right now."
            result = {"ok": False, "message": message}
        except Exception as e:  # noqa: BLE001 - never leave the phone waiting
            log.exception("Cancelling a job for the phone failed")
            result = {"ok": False, "message": f"The server couldn't do that: {type(e).__name__}"}
        self._tell_phone("/jobs/result", result)
        self.to_phone()  # the fresh list

    def to_phone(self) -> None:
        """The phone asked to see the jobs: send it the list from every laptop online."""
        try:
            state = self.list()
        except RemoteError as e:
            state = {"jobs": [], "laptops": [], "error": e.message}
        except Exception as e:  # noqa: BLE001 - never leave the phone on "Asking your laptops…"
            log.exception("Listing jobs for the phone failed")
            state = {"jobs": [], "laptops": [], "error": f"The server couldn't list the jobs ({type(e).__name__}); see its log."}
        self._tell_phone("/jobs/state", state)

    def _tell_phone(self, path: str, payload: dict[str, Any]) -> None:
        try:
            self.phone.call(path, payload, timeout=30)
        except OperatorError:
            pass

    @staticmethod
    def _annotate(job: dict[str, Any], key_id: str) -> dict[str, Any]:
        return {**job, "laptop": key_id, "laptop_name": laptop_name(key_id)}



def _why(e: Any) -> str:
    if isinstance(e, ChannelClosed):
        return "it disconnected"
    if isinstance(e, TimeoutError):
        return "it didn't answer in time"
    return str(e) or type(e).__name__
