"""The agent loop: observe -> decide -> validate -> (confirm) -> execute -> record."""

from __future__ import annotations

import inspect
import re
import threading
import time
from typing import Protocol

from rigsby_server.memory import MemoryUnavailable, NoMemory
from rigsby_core.connection import CommandError, OperatorError
from rigsby_core.phone import Phone
from rigsby_core.models.action import (Action, ATLAS_ACTIONS, GITHUB_ACTIONS, JOB_ACTIONS, NEEDS_PHONE, ROOM_ACTIONS,
                                      SLACK_ACTIONS, ActionValidationError)
from rigsby_core.models.observation import Observation, fit_dimensions, resize_for_model
from rigsby_core.models.task import Step, StepResult, Task, TaskStatus
from rigsby_server.agent import planner, safety
from rigsby_server.agent.claude import ClaudeCLI, ReasoningError
from rigsby_server.agent.context import TaskContext
from rigsby_server.agent.executor import Executor
from rigsby_server.connectors.atlas import Atlas
from rigsby_server.connectors.github import GitHub
from rigsby_server.connectors.slack import SlackConnector


class UserInterface(Protocol):
    def info(self, message: str) -> None: ...
    def decision(self, step: Step, decision: planner.Decision) -> None: ...
    def result(self, step: Step) -> None: ...
    def confirm(self, action: str, reasons: list[str]) -> bool: ...
    def ask(self, question: str) -> str: ...


POLL_SECONDS = 1.0
USER_WAIT_SECONDS = 300.0


# Commands that start without the phone when the connector is set up. Generous on purpose: if a
# command does need the phone, the model picks a phone action and Rigsby connects then (one extra
# decision), whereas a miss here wakes and unlocks the phone for a laptop-only task.
# Spoken commands are transcribed, so include common mishearings ("git hub", "slag").
_MENTIONS_SLACK = re.compile(r"\b(slack|slag|slacks)\b", re.IGNORECASE)
# Words for a message that often mean Slack without naming it ("put a message on channel hq", "DM Ravi").
_MENTIONS_MESSAGE = re.compile(
    r"\b(channels?|messages?|messaging|msgs?|dms?|ping|post(?:s|ed|ing)?)\b|(?<!\w)#[a-z][\w-]+", re.IGNORECASE)
# "…on my phone": the user asked for the phone itself, e.g. the Slack app there.
_MENTIONS_PHONE = re.compile(r"\b(phone|mobile|android)\b", re.IGNORECASE)
SLACK_NOT_SET_UP = ("Slack isn't set up for your profile, so Rigsby didn't use your phone's Slack app instead. "
                    "Set it up on a laptop: rigsby slack setup. To use the Slack app on your phone, say so "
                    "(e.g. \u201con my phone\u201d).")
# Talking to the people in a room (only when the profile is in one; room IDs and member names count too).
_MENTIONS_ROOM = re.compile(r"\b(rooms?|team(?:mates?)?|collaborat\w*)\b", re.IGNORECASE)
# Commands that only ask to lock the phone: done directly, without asking Claude (saves ~5s).
_ONLY_LOCK = re.compile(
    r"^(?:please\s+)?(?:lock|lock up|turn off)\s+(?:the\s+|my\s+)?(?:phone|screen|device|mobile)"
    r"(?:\s+(?:now|please))?[.!]?$",
    re.IGNORECASE,
)
_MENTIONS_GITHUB = re.compile(
    r"\b(github|git\s+hub|gh|workflows?|ci|cd|ci/cd|pipelines?|actions|"
    r"deploy\w*|redeploy\w*|releases?|builds?|repos?|repository|repositories)\b",
    re.IGNORECASE,
)
# Coding work for Claude Code on a laptop ("claude" is often heard as "cloud" or "clawed").
_MENTIONS_CODE = re.compile(
    r"\b(claude|cloud code|clawed|clod|jobs?|codebase|coding|projects?|bugs?|refactor\w*|tests?|"
    r"every (?:day|week\w*|morning|evening|night|hour|\d+)|daily|weekly|hourly|"
    r"pull requests?|prs?|branch\w*|commit\w*|implement\w*|fix(?:es|ing)? (?:the|a|my) (?:bug|build|test)s?)\b",
    re.IGNORECASE,
)
_MENTIONS_ATLAS = re.compile(
    r"\b(atlas|city\s*explorer|explor\w*|familiar\w*|routes?|rides?|riding|navigat\w*|roads?|streets?|"
    r"commute\w*|neighbou?rhoods?|gps|location tracking|re-?route\w*|take me|way (?:home|back))\b",
    re.IGNORECASE,
)


class UserDidNotAct(Exception):
    pass


class TaskCancelled(Exception):
    pass


class PhoneUnavailable(Exception):
    pass


# After an action, wait until the screen stops changing instead of a fixed pause: poll the
# (cheap) element tree and move on once it looks the same twice in a row.
# action -> (minimum wait, maximum wait) in seconds
SETTLE_LIMITS = {"launch_app": (0.8, 3.0), "type_text": (0.15, 1.0), "wait": (0.0, 0.0)}
DEFAULT_SETTLE_LIMITS = (0.25, 1.5)
SETTLE_POLL = 0.15
SETTLE_STABLE_READS = 2
SHOW_MESSAGE = "phone_message"   # the run's source: a laptop's "new message" prompt was accepted
UNLOCK_ACTION = "unlock the phone's lock screen with your saved pattern"   # laptops match this text (voice/ui.py)
DEFAULT_SETTLE = 0.6  # after unlocking or the user acting on the phone


class Orchestrator:
    def __init__(
        self,
        phone: Phone | None,
        reasoner: ClaudeCLI,
        ui: UserInterface,
        *,
        max_steps: int = 25,
        max_consecutive_failures: int = 4,
        dry_run: bool = False,
        always_screenshot: bool = False,
        cancel_event: threading.Event | None = None,
        slack: SlackConnector | None = None,
        github: GitHub | None = None,
        atlas: Atlas | None = None,
        memory=None,
        jobs=None,
        user: str = "",
    ):
        self.user = user  # who this run is for ("Name <email>"), so the model never takes someone else for them
        self.phone = phone
        # The last run's context (task + in-memory screenshots), for the relay to the laptops (run_relay.py).
        self.last_context: TaskContext | None = None
        # Where the user's notes come from and go to (on the server: their devices, see memory.py).
        self.memory = memory or NoMemory()
        self.reasoner = reasoner
        self.ui = ui
        self.max_steps = max_steps
        self.max_consecutive_failures = max_consecutive_failures
        self.dry_run = dry_run
        self.always_screenshot = always_screenshot
        # Set from another thread (e.g. the overlay's Stop button) to stop between actions.
        self.cancel_event = cancel_event or threading.Event()
        self._declined_app_prompt: str | None = None
        self._source = "cli"
        self._explained_app_prompt: str | None = None
        self.executor = Executor(phone) if phone is not None else None
        self.slack = slack
        self.github = github
        self.atlas = atlas
        # Claude Code jobs on the user's laptops (server jobs.py, through runs.RunJobs); None = not offered.
        self.jobs = jobs
        # False while a Slack run has not needed the phone yet (see run()).
        self.phone_active = True

    def run(self, objective: str, spoken: bool = False, selected_text: str | None = None,
            source: str = "cli", previous: str | None = None) -> Task:
        self._source = source   # "room_request": someone else's task the user accepted (more is asked)
        task = Task(objective=objective, max_steps=self.max_steps, selected_text=selected_text, source=source,
                    memory=self.memory.for_prompt())
        # A Slack task usually needs no phone: start without it and connect only if the model asks.
        self.phone_active = not (
            (self.slack is not None and _MENTIONS_SLACK.search(objective))
            or (self.slack is not None and _MENTIONS_MESSAGE.search(objective) and not _MENTIONS_PHONE.search(objective))
            or (self.github is not None and _MENTIONS_GITHUB.search(objective))
            or (self.atlas is not None and _MENTIONS_ATLAS.search(objective))
            or (self.jobs is not None and _MENTIONS_CODE.search(objective))
            or self._mentions_room(objective)
        ) or source == SHOW_MESSAGE
        device = problem = None
        if self.phone_active:
            try:
                device = self._phone_device()
            except PhoneUnavailable as e:
                problem = str(e)
        if problem is not None:
            # The words above can miss a task that needs no phone: if there is anything else it could be done
            # with, let the model say whether it needs the phone (then _activate_phone fails with the reason).
            if not self._may_do_without_phone(objective, source):
                task.finish(TaskStatus.FAILED, problem)
                return task
            self.phone_active = False
        ctx = TaskContext(task, device)
        self.last_context = ctx
        if problem is not None:
            ctx.note(f"The phone can't be used now ({problem}). If the objective needs the phone, fail and say so.")
        if spoken:
            ctx.note(
                "The objective was spoken and transcribed automatically, so words (especially app, product "
                "and account names) may be misheard, e.g. 'unblink it' for 'Blinkit'. Interpret it sensibly "
                "and use find_app to check app names."
            )
        if previous:
            ctx.note(f"The previous run, in case the user refers to it ('that', 'last time'): {previous}")
        self.ui.info(f"Run log: {ctx.run_id}")
        if self.phone_active and _ONLY_LOCK.match(objective.strip()):
            self._lock_directly(ctx)
            return task
        try:
            if source == SHOW_MESSAGE:
                self._show_notifications(ctx)
            else:
                self._loop(ctx)
        except (KeyboardInterrupt, TaskCancelled):
            task.finish(TaskStatus.CANCELLED, "Cancelled by the user.")
        except OperatorError as e:
            task.finish(TaskStatus.FAILED, f"Lost contact with the phone: {e}")
        except ReasoningError as e:
            task.finish(TaskStatus.FAILED, f"Reasoning engine failed: {e}")
        except UserDidNotAct as e:
            task.finish(TaskStatus.FAILED, str(e))
        except PhoneUnavailable as e:
            task.finish(TaskStatus.FAILED, str(e))
        finally:
            close = getattr(self.reasoner, "close", None)
            if close is not None:
                close()
            for connector in (self.slack, self.github, self.atlas):
                if connector is not None:
                    connector.close()
        return task

    def _loop(self, ctx: TaskContext) -> None:
        task = ctx.task
        consecutive_failures = 0
        # Start text-only: the element list and foreground app are often enough (e.g. to open an app).
        want_screenshot = self.always_screenshot
        while len(task.steps) < self.max_steps:
            self._check_cancel()
            obs = None
            if self.phone_active:
                self.ensure_unlocked(ctx)
                obs = self.observe(ctx, want_screenshot)
            decision = self.decide(ctx, obs)
            step = Step(
                index=len(task.steps) + 1,
                screen_summary=decision.screen_summary,
                progress=decision.progress,
                action=decision.action,
                sensitive=decision.sensitive,
                foreground_package=obs.tree.package if obs is not None and obs.tree else None,
            )
            self.ui.decision(step, decision)
            action = decision.action

            if obs is None and action.type == "wait":
                # E.g. waiting for a triggered workflow to finish: a pause on the laptop, no phone needed.
                if not self.dry_run:
                    self._sleep(action["seconds"])
                step.result = StepResult(True, "waited (on the laptop; the phone was not used)")
                ctx.add_step(step)
                self.ui.result(step)
                if self.dry_run:
                    task.finish(TaskStatus.COMPLETED, "Dry run: one decision made, nothing executed.")
                    return
                want_screenshot = self.always_screenshot or decision.see_screen_next
                continue

            if self._slack_missing(action, task.objective):
                # Never fall back to driving the phone's Slack app unasked: stop and say what to set up.
                step.result = StepResult(False, SLACK_NOT_SET_UP)
                ctx.add_step(step)
                self.ui.result(step)
                task.finish(TaskStatus.FAILED, SLACK_NOT_SET_UP)
                return

            if obs is None and action.type in NEEDS_PHONE:
                # The model has not seen the phone yet, so it cannot have aimed this action: connect,
                # show it the screen, and let it choose again.
                self._activate_phone(ctx)
                step.result = StepResult(False, "not executed: Rigsby had not looked at the phone yet. "
                                                "Here is its screen now; choose again.")
                ctx.add_step(step)
                want_screenshot = True
                continue

            if action.type in SLACK_ACTIONS or action.type in GITHUB_ACTIONS or action.type in ATLAS_ACTIONS \
                    or action.type in JOB_ACTIONS or action.type in ROOM_ACTIONS:
                if action.type in ROOM_ACTIONS:
                    step.result = self._room(action, decision)
                elif action.type in SLACK_ACTIONS:
                    step.result = self._slack(action, decision)
                elif action.type in GITHUB_ACTIONS:
                    step.result = self._github(action, decision)
                elif action.type in JOB_ACTIONS:
                    step.result = self._job(action, decision)
                else:
                    step.result = self._city(action, decision)
                ctx.add_step(step)
                self.ui.result(step)
                if self.dry_run:
                    task.finish(TaskStatus.COMPLETED, "Dry run: one decision made, nothing executed.")
                    return
                consecutive_failures = 0 if step.result.ok else consecutive_failures + 1
                if consecutive_failures >= self.max_consecutive_failures:
                    task.finish(TaskStatus.FAILED, f"{consecutive_failures} actions failed in a row; stopping.")
                    return
                want_screenshot = self.always_screenshot or decision.see_screen_next
                continue

            if action.type in ("done", "fail"):
                step.result = StepResult(True, "")
                ctx.add_step(step)
                status = TaskStatus.COMPLETED if action.type == "done" else TaskStatus.FAILED
                task.finish(status, action["summary"])
                return

            if action.type == "ask_user":
                answer = self.ui.ask(action["question"])
                step.result = StepResult(True, f"user answered: {answer}")
                ctx.add_step(step)
                want_screenshot = self.always_screenshot or decision.see_screen_next
                continue

            if action.type == "wait_for_user":
                self.ui.info(
                    f"Waiting for you on the phone: {action['reason']}\n"
                    "    Rigsby continues by itself once the screen changes (Ctrl-C to cancel)."
                )
                before = screen_signature(obs.tree)
                changed = self._poll(lambda: self._user_acted(ctx, before))
                step.result = StepResult(
                    changed,
                    "the user acted and the screen changed" if changed
                    else f"nothing changed within {USER_WAIT_SECONDS:.0f}s",
                )
                ctx.add_step(step)
                self.ui.result(step)
                if changed:
                    time.sleep(DEFAULT_SETTLE)
                want_screenshot = self.always_screenshot or decision.see_screen_next or not changed
                continue

            if action.type == "remember":
                try:
                    note = self.memory.add(action["note"])
                    step.result = StepResult(True, f"saved to memory: {note}")
                    self.ui.info(f"Noted: {note}")
                except (OSError, ValueError, MemoryUnavailable) as e:
                    step.result = StepResult(False, f"could not save the note: {e}")
                ctx.add_step(step)
                self.ui.result(step)
                want_screenshot = self.always_screenshot or decision.see_screen_next
                continue

            if action.type == "find_app":
                step.result = StepResult(True, self.executor.apps.search(action.get("query")))
                ctx.add_step(step)
                self.ui.result(step)
                want_screenshot = self.always_screenshot or decision.see_screen_next
                continue

            if blocked := safety.blocked_reason(action, obs):
                step.result = StepResult(False, blocked)
            else:
                reasons = []
                if decision.sensitive:
                    reasons.append(decision.sensitive_reason or "the model marked this action as sensitive")
                if guard := safety.confirmation_reason(action, obs):
                    reasons.append(f"safety check: {guard}")
                if reasons and not self.ui.confirm(self.describe_for_user(action, obs), reasons):
                    step.result = self._not_approved("this action")
                elif self.dry_run:
                    step.result = StepResult(True, "dry run: not executed")
                else:
                    self._check_cancel()
                    step.result = self.executor.execute(action, obs)
                    if action.type == "lock_phone" and step.result.ok:
                        # Looking again would only find the lock screen and offer to unlock it.
                        ctx.add_step(step)
                        self.ui.result(step)
                        task.finish(TaskStatus.COMPLETED, "Locked the phone.")
                        return

            ctx.add_step(step)
            self.ui.result(step)
            if self.dry_run:
                task.finish(TaskStatus.COMPLETED, "Dry run: one decision made, nothing executed.")
                return

            consecutive_failures = 0 if step.result.ok else consecutive_failures + 1
            # After a failure, always look: the model's picture of the screen was probably wrong.
            want_screenshot = self.always_screenshot or decision.see_screen_next or not step.result.ok
            if consecutive_failures >= self.max_consecutive_failures:
                task.finish(TaskStatus.FAILED, f"{consecutive_failures} actions failed in a row; stopping.")
                return
            self.settle(action.type)

        task.finish(TaskStatus.STEP_LIMIT, f"Stopped after {self.max_steps} steps without finishing.")

    def _show_notifications(self, ctx: TaskContext) -> None:
        """A message arrived and the user chose to see it: unlock (approved as always) and open the phone's
        notifications. Fixed steps without the model, which sees nothing of the screen."""
        def end(status: TaskStatus, summary: str) -> None:
            ctx.task.finish(status, summary)

        try:
            state = self.phone.lock_state()
            if state.get("locked"):
                if not state.get("pattern_saved") or state.get("pattern_paused"):
                    why = ("pattern unlock is paused after a failed attempt; set the pattern again in the Rigsby app"
                           if state.get("pattern_saved") else "no unlock pattern is saved in the Rigsby app")
                    return end(TaskStatus.FAILED, f"The phone is locked and {why}.")
                if not self._approve_pattern(UNLOCK_ACTION, ["the phone is locked"]):
                    problem = getattr(self.ui, "approval_problem", "")
                    return end(TaskStatus.FAILED if problem else TaskStatus.CANCELLED,
                               f"Not unlocked: {problem or 'you declined'}.")
                self._check_cancel()
                self.phone.unlock()
                time.sleep(DEFAULT_SETTLE)
            self._check_cancel()
            self.phone.conn.call("/input/notifications")
        except CommandError as e:
            return end(TaskStatus.FAILED, f"Couldn't show the notifications: {e.message} "
                                          "(this needs Rigsby Android 0.3.5 or newer).")
        end(TaskStatus.COMPLETED, "The phone is showing its notifications.")

    def _lock_directly(self, ctx: TaskContext) -> None:
        decision = planner.Decision(screen_summary="", progress="The command only asks to lock the phone.",
                                    action=Action("lock_phone"), sensitive=False, sensitive_reason=None)
        step = Step(index=1, screen_summary="", progress=decision.progress, action=decision.action, sensitive=False)
        self.ui.decision(step, decision)
        if self.dry_run:
            step.result = StepResult(True, "dry run: not executed")
        else:
            step.result = self.executor.execute(decision.action, None)
        ctx.add_step(step)
        self.ui.result(step)
        if step.result.ok:
            ctx.task.finish(TaskStatus.COMPLETED, "Locked the phone.")
        else:
            ctx.task.finish(TaskStatus.FAILED, f"Could not lock the phone: {step.result.message}")

    def _mentions_room(self, objective: str) -> bool:
        rooms = getattr(self.memory, "rooms", "") or ""
        if not rooms:
            return False
        words = re.findall(r"^Room ([a-z0-9-]+)", rooms, re.MULTILINE)
        words += [n.strip() for n in re.findall(r"^- (.+?) <[^>]+>:", rooms, re.MULTILINE)]
        return bool(_MENTIONS_ROOM.search(objective)) or any(
            re.search(rf"\b{re.escape(w)}\b", objective, re.IGNORECASE) for w in words if len(w) >= 3)

    def _not_approved(self, what: str) -> StepResult:
        if problem := getattr(self.ui, "approval_problem", ""):
            return StepResult(False, f"not done: no approval was given for {what} because {problem}. The user did NOT "
                                     "decline it. Do not retry it; tell the user this.")
        return StepResult(False, f"the user declined {what}; do not retry it, ask or finish")

    def _room(self, action, decision: planner.Decision) -> StepResult:
        """A message (or request) to the people in a room: always approved by the user, then sent by their laptop."""
        request = action.type == "room_request"
        reasons = [f"asks {action['to']}'s Rigsby in {action['room']} to do this (it runs only if they accept)"
                   if request else f"sends a message to the people in {action['room']}"]
        if decision.sensitive_reason:
            reasons.append(decision.sensitive_reason)
        if not self.ui.confirm(self.describe_for_user(action, None), reasons):
            return self._not_approved("this message")
        if self.dry_run:
            return StepResult(True, "dry run: not executed")
        self._check_cancel()
        try:
            sent = self.memory.room_message(action["room"], action.get("to"), action["text"],
                                            "request" if request else "message")
        except (ValueError, MemoryUnavailable) as e:
            return StepResult(False, f"not sent: {e}")
        to = ", ".join(sent.get("to") or []) or "everyone"
        if request:
            return StepResult(True, f"asked {to}'s Rigsby in {action['room']} (request {str(sent.get('id', ''))[:8]}); "
                                    "it runs only if they accept, and their reply comes to the room. Do not ask again.")
        return StepResult(True, f"sent to {to} in {action['room']}; do not send it again")

    def _slack_missing(self, action, objective: str) -> bool:
        """A Slack action, or opening Slack on the phone, while Slack isn't set up and the user didn't ask
        for the phone."""
        if self.slack is not None or _MENTIONS_PHONE.search(objective):
            return False
        if action.type in SLACK_ACTIONS:
            return True
        target = str(action.get("app") or action.get("query") or "") if action.type in ("launch_app", "find_app") else ""
        return "slack" in target.lower()

    def _slack(self, action, decision: planner.Decision) -> StepResult:
        if self.slack is None:
            return StepResult(False, "Slack is not set up for this profile (on a laptop: `rigsby slack setup`); "
                                     "the user asked for the phone, so use the Slack app there.")
        if action.type == "slack_lookup":
            if self.dry_run:
                return StepResult(True, "dry run: not executed")
            return self.slack.lookup(action["query"])
        # Added by Rigsby, not the model, so it is always there and the approval shows the exact text.
        action.params["text"] = self.slack.final_text(action["to"], action["text"])
        reasons = ["sends a Slack message as you" if getattr(self.slack, "as_user", True)
                   else "sends a Slack message from your Rigsby app"]
        if decision.sensitive_reason:
            reasons.append(decision.sensitive_reason)
        if not self.ui.confirm(self.describe_for_user(action, None), reasons):
            return self._not_approved("this message")
        if self.dry_run:
            return StepResult(True, "dry run: not executed")
        self._check_cancel()
        return self.slack.send(action["to"], action["text"])

    def _github(self, action, decision: planner.Decision) -> StepResult:
        if self.github is None:
            return StepResult(False, "GitHub is not set up for this profile (on a laptop: `rigsby github token`).")
        if action.type != "github_run_workflow":
            if self.dry_run:
                return StepResult(True, "dry run: not executed")
            if action.type == "github_repos":
                return self.github.repos(action.get("query"))
            if action.type == "github_workflows":
                return self.github.workflows(action["repo"])
            return self.github.runs(action["repo"], action.get("workflow"))
        reasons = ["starts a GitHub Actions workflow"]
        if decision.sensitive_reason:
            reasons.append(decision.sensitive_reason)
        if not self.ui.confirm(self.describe_for_user(action, None), reasons):
            return self._not_approved("starting this workflow")
        if self.dry_run:
            return StepResult(True, "dry run: not executed")
        self._check_cancel()
        return self.github.trigger(action["repo"], action["workflow"], action.get("ref"), action.get("inputs"))

    def _job(self, action, decision: planner.Decision) -> StepResult:
        """Claude Code jobs: handed to a laptop with Claude Code, which runs them; the server keeps none."""
        if self.jobs is None:
            return StepResult(False, "Claude Code jobs are not available here.")
        if self.dry_run:
            return StepResult(True, "dry run: not executed")
        if action.type == "claude_code_job" and (decision.sensitive or self._source == "room_request"):
            reasons = ["hands work to Claude Code on a laptop"] + ([decision.sensitive_reason] if decision.sensitive_reason else [])
            if not self.ui.confirm(self.describe_for_user(action, None), reasons):
                return self._not_approved("this job")
        self._check_cancel()
        if action.type == "claude_code_job":
            return self.jobs.create(action["prompt"], action["folder"], action.get("laptop", ""), action.get("when", ""),
                                    action.get("past", ""))
        if action.type == "claude_code_history":
            return self.jobs.history(action.get("query", ""), action.get("job_id", ""), str(action.get("past", "")))
        if action.type == "claude_code_cancel":
            return self.jobs.cancel(action["job_id"])
        return self.jobs.list()

    def _city(self, action, decision: planner.Decision) -> StepResult:
        """Atlas actions: plain HTTP calls to Atlas, never the phone."""
        if self.atlas is None:
            return StepResult(False, "Atlas is not set up for this profile (on a laptop: `rigsby atlas setup URL`).")
        atlas = self.atlas
        t = action.type
        if self.dry_run:
            return StepResult(True, "dry run: not executed")
        self._check_cancel()
        if t == "atlas_stats":
            return atlas.stats()
        if t == "atlas_area":
            return atlas.area(action["lat"], action["lon"], action.get("radius_m"))
        if t == "atlas_roads_near":
            return atlas.roads_near(action["lat"], action["lon"])
        if t == "atlas_routes":
            return atlas.routes()
        if t == "atlas_navigation_stop":
            return atlas.stop_navigation()
        origin = (action["origin_lat"], action["origin_lon"]) if "origin_lat" in action.params else None
        dest = (action["lat"], action["lon"]) if "lat" in action.params else None
        if t == "atlas_plan":
            if origin is None:
                origin, why = atlas.current_position()
                if origin is None:
                    return StepResult(False, f"No origin: {why} Give origin_lat/origin_lon, or ask_user where they are.")
            return atlas.plan(origin, dest)
        return atlas.navigate(action["mode"], action.get("route_id"), dest, origin)

    def _phone_device(self):
        """The phone, ready to be used; PhoneUnavailable says why not."""
        if self.phone is None:
            raise PhoneUnavailable("This task needs the phone, but no phone is signed in to the Rigsby server "
                                   "yet (in Rigsby Operator: Sign in with email).")
        try:
            device = self.phone.device_info()
        except OperatorError as e:
            raise PhoneUnavailable(f"Can't reach the phone: {e}") from e
        if not device.accessibility_connected:
            raise PhoneUnavailable("The Rigsby accessibility service is not enabled on the phone.")
        return device

    def _may_do_without_phone(self, objective: str, source: str) -> bool:
        if source == SHOW_MESSAGE or _MENTIONS_PHONE.search(objective) or _ONLY_LOCK.match(objective.strip()):
            return False
        return any(c is not None for c in (self.slack, self.github, self.atlas, self.jobs))

    def _activate_phone(self, ctx: TaskContext) -> None:
        ctx.device = self._phone_device()
        self.phone_active = True
        self.ui.info("Connecting to the phone for this step.")

    def ensure_unlocked(self, ctx: TaskContext) -> None:
        """Handle the lock screen before the model looks. The model never sees or triggers this.

        With a saved pattern, the user approves each unlock in the terminal and the phone draws
        it. Otherwise (or if declined/failed) the user unlocks by hand and Rigsby resumes by itself.
        """
        try:
            state = self.phone.lock_state()
        except CommandError:
            return  # operator without lock support
        if not state.get("locked"):
            self._answer_app_prompt(ctx, state)
            return

        if state.get("pattern_saved") and not state.get("pattern_paused") and not self.dry_run:
            if self._approve_pattern(UNLOCK_ACTION, ["the phone is locked"]):
                try:
                    self.phone.unlock()
                    ctx.note("The phone was locked; it was unlocked with the saved pattern (user approved).")
                    time.sleep(DEFAULT_SETTLE)
                    return
                except CommandError as e:
                    self.ui.info(f"Pattern unlock failed: {e.message}")
        elif state.get("pattern_paused"):
            self.ui.info("Pattern unlock is paused after a failed attempt; save the pattern again in the Rigsby app.")

        self.ui.info("The phone is locked. Unlock it on the phone; Rigsby continues by itself (Ctrl-C to cancel).")
        if not self._poll(lambda: not self.phone.lock_state().get("locked")):
            raise UserDidNotAct(f"The phone stayed locked for {USER_WAIT_SECONDS:.0f}s.")
        ctx.note("The phone was locked; the user unlocked it.")
        time.sleep(DEFAULT_SETTLE)

    def _approve_pattern(self, action: str, reasons: list[str]) -> bool:
        """Drawing the saved pattern: approved with the user's fingerprint on the laptop where it has a
        reader (RemoteUI passes biometric=True), else with a click."""
        confirm = self.ui.confirm
        if "biometric" in inspect.signature(confirm).parameters:
            return confirm(action, reasons, biometric=True)
        return confirm(action, reasons)

    def settle(self, action_type: str) -> None:
        """Wait until the screen has settled after an action (or its maximum wait)."""
        minimum, maximum = SETTLE_LIMITS.get(action_type, DEFAULT_SETTLE_LIMITS)
        if maximum <= 0:
            return
        time.sleep(minimum)
        previous, stable = settle_signature(self._tree_or_none()), 0
        for _ in range(max(1, round((maximum - minimum) / SETTLE_POLL))):
            self._check_cancel()
            time.sleep(SETTLE_POLL)
            current = settle_signature(self._tree_or_none())
            stable = stable + 1 if current == previous else 0
            if stable >= SETTLE_STABLE_READS - 1 and current is not None:
                return
            previous = current

    def _answer_app_prompt(self, ctx: TaskContext, state: dict) -> None:
        """An app's own unlock prompt is showing: offer the saved pattern, approved each time (with the
        user's fingerprint on the laptop); declined, the model sees the prompt and waits for the user."""
        app = state.get("app_prompt")
        if not app:
            self._declined_app_prompt = None
            return
        why_not = (
            "no unlock pattern is saved in the Rigsby app" if not state.get("pattern_saved")
            else "pattern unlock is paused after a failed attempt (set the pattern again)" if state.get("pattern_paused")
            else None
        )
        if why_not:
            if self._explained_app_prompt != app:
                self._explained_app_prompt = app
                self.ui.info(f"Unlock prompt over {app}, but not using the saved pattern: {why_not}.")
            return
        if self.dry_run or self._declined_app_prompt == app:
            return
        if not self._approve_pattern(
            f"enter your saved pattern in {app}'s unlock prompt",
            [f"{app} is asking for your screen lock"],
        ):
            self._declined_app_prompt = app
            return
        try:
            self.phone.unlock("app_prompt")
            ctx.note(f"{app}'s unlock prompt was answered with the saved pattern (user approved).")
            time.sleep(DEFAULT_SETTLE)
        except CommandError as e:
            self.ui.info(f"Could not enter the pattern in {app}: {e.message}")

    def _user_acted(self, ctx: TaskContext, before: tuple | None) -> bool:
        """While waiting: an app's unlock prompt often appears a moment after the app
        opens, so keep offering the saved pattern; then check whether the screen changed."""
        try:
            state = self.phone.lock_state()
        except CommandError:
            state = None
        if state is not None and not state.get("locked"):
            self._answer_app_prompt(ctx, state)
        return screen_signature(self._tree_or_none()) != before

    def _poll(self, done, timeout: float = USER_WAIT_SECONDS) -> bool:
        for _ in range(max(1, int(timeout / POLL_SECONDS))):
            self._check_cancel()
            if done():
                return True
            time.sleep(POLL_SECONDS)
        return done()

    def _sleep(self, seconds: float) -> None:
        """Sleep, but stop promptly if the user cancels."""
        if self.cancel_event.wait(max(0.0, seconds)):
            raise TaskCancelled()

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise TaskCancelled()

    def _tree_or_none(self):
        try:
            return self.phone.ui_tree()
        except CommandError:
            return None

    def observe(self, ctx: TaskContext, want_screenshot: bool = True) -> Observation:
        tree = None
        tree_error = None
        try:
            tree = self.phone.ui_tree()
        except CommandError as e:
            tree_error = e.message
        # Text alone is useless when there are no accessible elements (games, canvases, some web views).
        if tree is None or not tree.elements:
            want_screenshot = True

        image = None
        screenshot_error = None
        shot = None
        if want_screenshot:
            try:
                shot = self.phone.screenshot()
            except CommandError as e:
                screenshot_error = e.message
        if shot is not None:
            image, image_w, image_h = resize_for_model(shot.png)
            device_w, device_h = shot.width, shot.height
            ctx.save_screenshot(len(ctx.task.steps) + 1, shot.png)
        else:
            info = self.phone.device_info()  # refresh in case the screen rotated
            device_w, device_h = info.width, info.height
            image_w, image_h = fit_dimensions(device_w, device_h)

        if image is None and tree is None:
            raise OperatorError(f"Cannot observe the screen: {screenshot_error}; {tree_error}")
        return Observation(
            device_width=device_w,
            device_height=device_h,
            image_png=image,
            image_width=image_w,
            image_height=image_h,
            tree=tree,
            screenshot_error=screenshot_error,
            tree_error=tree_error,
        )

    def decide(self, ctx: TaskContext, obs: Observation | None, attempts: int = 3) -> planner.Decision:
        last_error: Exception | None = None
        for _ in range(attempts):
            content = planner.build_user_content(ctx, obs)
            try:
                # Read the notes every time so edits apply immediately, even mid-run.
                ctx.task.memory = self.memory.for_prompt()
                prompt = planner.system_prompt(
                    ctx.task.memory, slack=self.slack is not None, github=self.github is not None,
                    slack_as_user=self.slack.as_user if self.slack is not None else True,
                    github_default_repo=self.github.setup.default_repo if self.github is not None else "",
                    jobs=self.jobs is not None,
                    atlas=self.atlas is not None, rooms=bool(getattr(self.memory, "rooms", "")),
                    user=self.user)
                raw = self.reasoner.decide(prompt, content, planner.DECISION_SCHEMA)
                return planner.fill_selection(planner.parse_decision(raw), ctx.task.selected_text)
            except ActionValidationError as e:
                last_error = e
                ctx.note(f"Your previous reply was rejected as invalid ({e}); choose a valid action.")
            except ReasoningError as e:
                last_error = e
                self.ui.info(f"Reasoning failed, retrying: {e}")
        raise ReasoningError(f"No valid decision after {attempts} attempts: {last_error}")

    @staticmethod
    def describe_for_user(action, obs: Observation | None) -> str:
        if action.type == "slack_send":
            who = action.get("to_name") or action["to"]
            return f"Slack message to {who}: “{action['text']}”"
        if action.type == "room_message":
            return f"Message in room {action['room']} to {action.get('to') or 'everyone'}: “{action['text']}”"
        if action.type == "room_request":
            return f"Ask {action['to']}'s Rigsby in room {action['room']}: “{action['text']}”"
        if action.type == "github_run_workflow":
            where = f"{action['repo']}" + (f" on {action['ref']}" if action.get("ref") else " (default branch)")
            inputs = action.get("inputs") or {}
            with_inputs = (" with " + ", ".join(f"{k}={v}" for k, v in inputs.items())) if inputs else ""
            return f"Run GitHub workflow “{action['workflow']}” in {where}{with_inputs}"
        if obs is None:
            return action.describe()
        element = safety.target_element(action, obs)
        if element is not None and element.label:
            return f"{action.describe()} -> '{element.label[:80]}'"
        return action.describe()


def settle_signature(tree) -> tuple | None:
    """Finer than screen_signature: positions too, so scrolling and animations count as change."""
    if tree is None:
        return None
    return tree.package, tuple((e.label, e.bounds) for e in tree.elements[:80])


def screen_signature(tree) -> tuple | None:
    """Coarse fingerprint of what is on screen, used to notice when the user has acted."""
    if tree is None:
        return None
    return tree.package, tuple(e.label for e in tree.elements[:60])
