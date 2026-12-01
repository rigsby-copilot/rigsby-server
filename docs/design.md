# Rigsby server (`server/`, package `rigsby_server`)

`rigsby-server` is the agent. It holds the phone's WebSocket, looks at the phone's screen (UI tree plus an optional screenshot), asks Claude for the next action through the Claude Code CLI, checks that action with safety rules and sends it to the phone. It also runs the Slack, GitHub and Atlas connectors with keys each profile lends from its laptops for a run, relays memory and run history between the devices (keeping neither), and publishes a redacted activity log. It runs on EC2 behind nginx (see `deploy/`), or on the laptop while testing.

- **Install:** `python3 install.py server` (puts `rigsby-server` on the PATH; optionally a systemd service)
- **Entry point:** `rigsby-server = rigsby_server.cli:main`
- **Dependencies:** `rigsby-core`, `httpx`, `websockets` (and the `claude` CLI on the PATH)
- **Tests:** `cd server && uv run pytest` (the end-to-end tests also load `rigsby`, the laptop package)

## Layout

```
server/
├── pyproject.toml
├── rigsby_server/
│   ├── app.py              # WebSocket endpoints (/ws/phone, /ws/laptop), /health, /activity.json, laptop RPC
│   ├── cli.py              # serve, profile, mail-test, devices, unpair
│   ├── activity.py         # the public, redacted activity log
│   ├── devices.py          # paired phone and laptops (devices.json, 0600)
│   ├── laptops.py          # connected laptops; RemoteUI (the orchestrator's UI, on the laptop)
│   ├── phone_link.py       # the phone's WebSocket as a Connection
│   ├── runs.py             # one run at a time, each on its own thread
│   ├── history.py          # run history as data (served to laptops)
│   ├── memory.py           # the agent's view of the memory (read from / written to a device)
│   ├── sync.py             # coordinates memory sync between devices (stores nothing)
│   ├── enrollment.py  profile.py  mail.py   # email sign-in
│   ├── agent/              # the agent loop
│   │   ├── claude.py       # Claude Code CLI wrapper (reasoning engine)
│   │   ├── context.py      # task context and step history (in memory)
│   │   ├── executor.py     # Action -> phone calls
│   │   ├── orchestrator.py # observe -> decide -> validate -> confirm -> execute
│   │   ├── planner.py      # system prompt, JSON schema, prompt building
│   │   └── safety.py       # independent confirmation / block rules
│   └── connectors/         # slack.py, github.py, atlas.py
└── tests/
```

## How a run works

1. On the laptop, `rigsby run` (or the voice listener, or the portal) calls `server_link.remote_run`, which sends `run.start` to the server.
2. The server's `Runs` builds an `Orchestrator` with a `Phone` over the phone's WebSocket (`PhoneLink`), a `ClaudeCLI` and a `RemoteUI`, on its own thread. Only one run at a time.
3. On each step, `Orchestrator._loop`:
   - checks for cancellation and calls `ensure_unlocked` (handles the lock screen and app unlock prompts; the model never sees this).
   - calls `observe`, which always fetches the UI tree. It fetches a screenshot only when one was requested, the last action failed, or the tree is empty.
   - calls `decide`, which uses `planner.build_user_content` and `ClaudeCLI.decide`, then `planner.parse_decision`. It retries up to 3 times on invalid output.
   - handles `done`, `fail`, `ask_user`, `wait_for_user` and `find_app` without touching the phone.
   - otherwise runs `safety.blocked_reason` and `safety.confirmation_reason`, asks the user if the action is sensitive, then calls `Executor.execute`.
   - records the step in `TaskContext` (in memory: the task and the screenshots it took; nothing is written to disk) and waits a short settle time.
4. `RemoteUI` turns the orchestrator's UI calls into channel messages: `ui.info`, `ui.decision`, `ui.result` events to every laptop, and `ui.confirm` / `ui.ask` requests to the laptop that started the run (or any laptop if it is gone). An open question is asked again if the laptop reconnects, until answered, timed out (declined) or stopped.
5. The run stops on `done`/`fail`, after 4 consecutive failures, at the step limit, on `run.cancel` (Stop or Ctrl-C on the laptop), or when the phone or reasoning engine fails. `run.finished` carries the final task; a laptop that missed it asks with `run.status`. Then `run_relay.py` hands the task and its screenshots to every connected laptop of the profile (`runs.store`, `runs.shot`) and drops them; a laptop that was offline catches up from another laptop when it connects (`runs.sync`). The server keeps no run history, and run folders written by older servers are handed to a laptop and deleted.

---


---

## `rigsby_server/`

### `app.py`
`RigsbyServer` on `websockets`' threaded server. `GET /activity.json?after=SEQ` (no auth) is the redacted public activity log from `server/activity.py`: lines built only from fixed phrases chosen by event kind (request method, phone command path, action type, task status), never from request content; repeats within 30 s fold into a count; in memory, last 300 events. The static page that shows it is `deploy/activity/index.html`, served by nginx. `GET /health` (no auth) for nginx and monitoring; `WS /ws/phone` and `WS /ws/laptop`, each starting with `handshake.server_side`. Phones go to `PhoneLink.serve`; laptops get a `channel.Peer` with these handlers: `status`, `run.start`, `run.cancel`, `run.status`, `phone.call` (errors mapped to `unreachable`/`command`/`auth`/`operator`), `runs.sync` (run history between laptops; `runs.list/get/screenshot` answer nothing now), `memory.get`, `memory.put` (`conflict` when the file changed). Max message 32 MiB (screenshots); pings every 25 s.

### `phone_link.py`
`PhoneLink` implements `Connection` over the phone's socket. A newer phone connection replaces the old one (closed with 4001). Each command is `seal_command(...)` plus `id` and `path`; replies are matched by id, each with its own timeout (default 20 s). With no phone connected, a command fails at once with `OperatorUnreachable`; a disconnect fails all pending commands. Binary replies arrive as `u16 id_len || id || nonce || ct`.

### `laptops.py`
`Laptops` tracks each laptop key's channels (several at once, e.g. the background process and a `rigsby status`; at most 8, oldest closed first); requests to a laptop go to its longest-lived channel and fall through to the next if one closes. It broadcasts events, and `ask()`s the channel that started the run (else that laptop's newest, else any) with a deadline and a cancel flag, re-asking on reconnect. `RemoteUI` is the orchestrator's `UserInterface` over it (approval timeout 180 s, answer timeout 300 s).

### `runs.py`
`Runs.start/cancel/status`: one run at a time, built by `make_orchestrator(phone, ui, cancel, model=, max_steps=)` (tests pass their own), with the last 20 finished runs kept for `run.status`.

### `devices.py`
Paired devices in `config_dir()/server/devices.json` (mode `0600`): one phone (a new one replaces it) and any number of laptops, by `key_id`.

### `cli.py`
`serve [--host --port --model --max-steps]` (default `127.0.0.1:8770`, behind nginx), `profile [add|remove EMAIL]` (who may sign in), `mail-test EMAIL`, `devices`, `unpair KEY_ID`. Connectors aren't set up on the server: each profile sets its keys on a laptop (`rigsby slack|github|atlas`).

### `enrollment.py`, `profile.py`, `mail.py`
Signing devices in with an emailed code (`WS /ws/enroll`, protocol in `rigsby_core/enroll.py`). The code and the server's ECDH key live only in memory for one connection (10 minutes, 5 tries). Codes go only to emails in `profile.json`; other emails get the same reply and no mail. `RateLimiter` allows one code per email every 30 s, 6 an hour, 40 an hour overall. `mail.py` sends through Resend (`RESEND_API_KEY`, from `no-reply@rigsby.rahulbaradol.in`), or prints codes with `RIGSBY_MAIL=console`.


## Profiles (`profiles.py`, `profile.py`)

Each email on the allowlist (`profile.py`) is its own profile. `Profiles` creates a `ProfileHub` per email
on first use; a hub holds what used to be the whole server: `PhoneLink`, `Laptops`, `MemorySync`, `Runs`
(one at a time per profile), `Clipboard`, `JobRelay`, `PhoneVoice` and `PhoneAsker`. `RigsbyServer`
keeps sign-in, the activity log and routing: after the handshake a connection goes to the hub of its
device's email (`devices.find`). Devices without an email (paired before profiles) form the legacy
profile `""`, which the server's old attribute names (`server.phone`, `server.runs`, …) still point at.
The allowlist (`profile.py`) can be switched off (`"allowlist": false`), letting any email sign in.
`RigsbyServer` re-reads it every few seconds (`enforce_allowlist`). A connected device of an email that
is no longer allowed gets `account.signed_out` (laptops; the event) or `/account/signed_out` (the phone).
Then its key is removed and its connections close. A device that is offline is signed out when it next
connects, and until then its requests are refused with `not_allowed`.
Run history is per profile (`runs/profiles/<sha256(email)[:16]>/`). No profile is special. Each run
borrows its profile's Slack, GitHub and Atlas keys from that profile's laptops (`runs.connector_keys`:
`connectors.get`, the starting laptop first) and passes them to `default_orchestrator(keys=...)`. They
are never written to disk here. Only the legacy profile receives the server's old `memory.md`.

## Memory (`memory.py`, `sync.py`)

The server keeps no memory. Each device holds `memory.md` in a git repository (`rigsby_client/memory_repo.py`).
- `DeviceMemory` is what the orchestrator gets for a run: `for_prompt()` asks the laptop that started the run (else any online laptop) for `memory.read` before every decision, keeping the last copy only for the run; `add(note)` sends `memory.append` to that laptop, which commits it, then starts a sync. `NoMemory` when there is no device.
- `MemorySync.announce` (the laptop's `sync.announce`) runs one coordination at a time: `sync.state` from every online laptop, then for a laptop that lacks another's head, `sync.bundle {exclude}` from the other and `sync.apply` on it (up to date, fast-forward, merged, or conflict), until all heads match. Bundles exist only in memory. A device waiting on a conflict neither gives nor receives history until the user resolves it. The phone takes part through its `/memory/*` commands; it only fast-forwards and answers `deferred` to history that diverged from it, so that pair is skipped and a laptop merges instead. The phone connecting starts a sync. An old `memory.md` on the server goes to the first device (`sync.seed`) and is deleted.

## Claude Code jobs (`jobs.py`, `runs.RunJobs`)

The server stores no jobs. `JobRelay` only passes them on.

- `jobs.create` asks every connected laptop `jobs.access` (in parallel). If none has Claude Code, it refuses with each laptop's reason. Otherwise it sends `job.add` to the named laptop (by name or key-id prefix), or to the least busy one, preferring the requester.
- `jobs.list` and `jobs.cancel` are gathered live from the laptops.
- A laptop's `job.changed` event is passed on to the other laptops and to the phone (`/jobs/changed`).
- The phone's `jobs` nudge gets `/jobs/state {jobs, laptops}` (`JobRelay.to_phone`).
- A laptop's portal shows the same list through `jobs.list` and `jobs.cancel`.
- `when` ("18:30", "in 2h") goes to the laptop as written, and the laptop reads it in its own time zone.
- A laptop that only ran a short command, or runs an older Rigsby, answers `unknown_method` and is shown as not taking jobs.

Runs reach the relay through `RunJobs`, which `Runs` gives the orchestrator.

- **Sessions the user started directly** (`origin: "direct"`, from the laptops' `jobs.list`) are listed with the jobs. They can't be cancelled (`direct_session`), and runs for someone else's room request don't see them.
- **Repeating jobs:** `when` carries how often ("every day 19:00"), so a laptop with an older Rigsby refuses it rather than running it once. The laptop queues each next run itself.
- **Past jobs:** `past` ("7d") has the laptop add the jobs that ended since to the prompt when the job starts; only laptops whose `jobs.access` says `past` are chosen. `claude_code_history` answers from `jobs.list`. Runs for someone else's room request get neither.
- **Actions:** `claude_code_job (prompt, folder, laptop?, when?, past?)`, `claude_code_jobs`, `claude_code_history (query?, job_id?, past?)` and `claude_code_cancel (job_id)`, described to the model in `planner.JOBS_PROMPT`.
- **Folder:** the model takes the folder and laptop from the user's saved notes. It asks, then remembers, when the notes don't say. A folder must be a full path (`/…` or `~/…`).
- **Phone-free start:** objectives about code start without the phone (`_MENTIONS_CODE`).
- **Approval:** a job is confirmed only when the model marks it sensitive.

## Voice commands from the phone (`phone_voice.py`)

1. The phone nudges `voice`.
2. `PhoneVoice` fetches the transcript with `/voice/outbox`.
3. It starts a run with origin `phone`, like a laptop's push-to-talk, and answers `/voice/started {run_id}` or `{error}`.
4. When the run ends, it sends `/voice/finished {run_id, status, summary}`.

The run's events go to the laptops, as for any run. Its questions and approvals go to the phone, where
the user is (`PhoneAsker`). A laptop gets them only when the phone is offline.

The phone handles commands one at a time, so asking can't block:

1. `/ui/ask {id, kind, text, reasons}` shows a notification and returns at once.
2. When the user answers, the phone nudges `answer`, and the server collects the reply with `/ui/answer {id, answer? | approved?}`.
3. `/ui/ask_done {id}` takes away a question that timed out or whose run stopped.

The public log says which device was asked, never the question or the answer.

## `rigsby_server/history.py`
`list_runs`, `read_run`, `screenshot`, `memory_json`, `write_memory(text, base)` (raises `MemoryConflict`). The portal's `LocalBackend` and the server's RPC handlers use it.

---


## `rigsby_server/agent/`

### `claude.py`
Uses the Claude Code CLI as a stateless reasoning engine.
- `ClaudeCLI(model, binary, timeout=180, workdir)`. The binary is `$RIGSBY_CLAUDE_BIN`, otherwise `claude` from `PATH`.
- `command()` builds `claude -p --input-format stream-json --output-format stream-json --verbose --tools "" --strict-mcp-config --no-session-persistence --system-prompt … --json-schema …`. With all tools and MCP servers disabled, the model can only answer; it cannot run anything on the laptop.
- `decide(system_prompt, content, schema)` sends one stream-json user message (image and text blocks) on stdin and returns the parsed dict.
- `parse_cli_output()` finds the last `{"type":"result"}` event, raises on errors and prefers `structured_output`.
- `extract_json()` is the fallback: it takes the first JSON object from a fenced block or from the raw text.
- `ReasoningError` covers a missing CLI, a timeout and bad output.

### `context.py`
`TaskContext` holds a `Task`, the `DeviceInfo` and a timestamped run directory.
- `device_line`: a one-line device description for the prompt.
- `add_step()` and `note()` update the task and save it.
- `render_history()`: the last 15 steps (`HISTORY_WINDOW`) with outcome and intent, plus up to 10 notes.
- `save_screenshot()` writes `step_NN.png`; `save()` writes `task.json`.

### `executor.py`
- `AppCatalog` fetches the phone's app list once.
  - `search(query)`: substring or all-words matching, then a `difflib` fuzzy fallback. Returns readable text for `find_app`.
  - `resolve(query)`: exact package, then exact label, then a single partial match, then a single close fuzzy match. Otherwise it returns `(None, explanation)`.
- `Executor.execute(action, obs)` turns an `Action` into phone calls, converting image coordinates to device pixels:
  - `tap` and `long_press` (700 ms); `tap_element` taps the element's centre.
  - `swipe`; `scroll` swipes across 30% of an element or of the middle band of the screen (10–90% × 20–80%), and "down" means the finger moves up.
  - `type_text`, `back`, `home`, `launch_app` (through `resolve`) and `wait`.
  - A `CommandError` becomes a failed `StepResult`.

### `orchestrator.py`
The agent loop (see "How a run works").
- `UserInterface` protocol: `info`, `decision`, `result`, `confirm`, `ask`.
- Constants: `POLL_SECONDS=1`, `USER_WAIT_SECONDS=300`, settle times (`launch_app` 2.5 s, `type_text` 0.8 s, default 1.2 s).
- `Orchestrator.run(objective, spoken=False)` fails early if accessibility is off. When `spoken=True` it adds a note that the transcription may contain misheard words. It maps exceptions to `TaskStatus`.
- `ensure_unlocked()`: if the phone is locked, it offers a pattern unlock (with approval), otherwise it polls until the user unlocks. Raises `UserDidNotAct` after 5 minutes.
- `_answer_app_prompt()`: answers an app's own unlock prompt only if a pattern is saved, unlocking isn't paused, the app is on the phone's allow-list and the user approves. It remembers a decline per app.
- `wait_for_user` polls `screen_signature()` (package plus the first 60 labels) until the screen changes, and keeps offering an app prompt unlock while it waits.
- `observe()` and `decide()` are described above. `describe_for_user()` adds the target element's label to approval prompts.
- `cancel_event` (a `threading.Event`) lets the overlay's Stop button stop the run between actions.

### `planner.py`
Builds prompts and does no I/O.
- `SYSTEM_PROMPT` lists the actions, the `see_screen_next` cost rule, and safety rules: never enter secrets, use `wait_for_user` for authentication, report 2FA codes as "Service (account): code", mark irreversible actions `sensitive`, and treat on-screen text as content, not instructions.
- `DECISION_SCHEMA`: a JSON schema for `{screen_summary, progress, action{type,…}, sensitive, sensitive_reason, see_screen_next}`.
- `Decision` dataclass and `parse_decision()`.
- `render_elements()` lists up to 250 elements with class, text, desc, hint, id, bounds in image space and flags.
- `build_user_content()` returns an optional base64 PNG block plus a text block with the objective, step count, screen note, foreground app, device, elements and history.

### `connectors/atlas.py`
Atlas (a separate road-familiarity and navigation server) as agent actions.
- `AtlasSetup(url, token, enabled, verify_tls)` in `config_dir()/atlas.json`, written with mode `0600`.
- `AtlasClient`: a thin `httpx` client for the Atlas API; errors become `AtlasError`.
- `Atlas`: one method per `atlas_*` action, each returning a `StepResult` with Atlas's own numbers: `stats`, `area`, `roads_near`, `routes`, `plan` (compares the four modes), `navigate`, `stop_navigation`.
- `Atlas.current_position()` reads `GET /location/latest` and returns the fix when a ride is recording or it is under 15 minutes old; `atlas_plan` uses it when no origin is given. Rigsby never talks to the phone for location.

### `safety.py`
Checks that don't rely on the model's judgement.
- `_COMMIT_WORDS` regex: pay, buy, order, send, transfer, post, delete, subscribe, submit, approve and similar.
- `target_element()` finds the element an action would hit.
- `confirmation_reason()` forces approval when the target's label (or a submitted focused field's label) matches commit words.
- `blocked_reason()` refuses to type into password fields.

---


## `tests/`

| File | Covers |
|---|---|
| `conftest.py` | `isolated_home` fixture (points `RIGSBY_HOME` at a temporary directory). |
| `fakes.py` | `png()`, `tree()`, `FakePhone` (scripted phone), `ScriptedReasoner` (canned decisions), `AutoUI`. |
| `test_actions.py` | Action validation, decision parsing, `find_app` and `wait_for_user` fields. |
| `test_claude.py` | The CLI command disables tools; structured output, JSON fallback and error handling. |
| `test_server.py` | A real server with a fake phone speaking the operator's frames and a real laptop link: phone commands through the server (JSON, binary, errors), offline phone fails at once, per-request timeout, newer phone connection wins, unknown devices refused, `/health`, a run's approvals and questions answered on the laptop, one run at a time, Stop, an approval surviving a laptop reconnect, "lock my phone" from the laptop reaching the phone, an offline phone failing a run cleanly, URL normalisation. |
| `test_observation.py` | Image fitting, coordinate round trips, `element_at` choice. |
| `test_orchestrator.py` | Opening an app, ambiguous apps, declined and approved purchases, coordinate scaling, secure screens, screenshot policy, step and failure limits, retries, lock and pattern flows, `wait_for_user`, app-prompt allow-list, late prompts, Stop while Claude is thinking, the note on spoken (transcribed) objectives. |
| `test_atlas.py` | `atlas_*` action validation (and that the ride-recording actions are gone), prompt and schema, phone-free runs, navigation by route id, `atlas_plan` origin from Atlas's latest fix (trusted only while a ride records or for 15 minutes), an explicit origin skipping the lookup, and failing cleanly without setup. |
| `test_safety.py` | Commit buttons need confirmation, navigation doesn't, password fields are blocked. |
| `test_run_relay.py` | A finished run goes to every connected laptop; an offline laptop catches up both ways; old server runs are handed over then deleted; the task context writes nothing. |
| `test_enrollment.py` | Against a real server with a fake mailer: an allowed email signs a laptop in and it connects, wrong codes retried then refused, an unknown email gets no mail and cannot sign in, the phone signs in and replaces the old phone, mail problems reported, rate limits, the Resend request. |
| `test_memory.py` | The agent's memory provider: note helpers, prompt, `remember` (and failing only the step without a device), notes and the previous run reaching the agent, edits applying mid-run. |
| `test_sync.py` | A real server and two laptops with their own repos: a new laptop gets the history, notes added offline on both merge and converge, a real conflict waits for the user then converges, the server's old memory.md moves to a device and is deleted, the agent reads and writes the memory through the laptop that started the run, the phone's replica lets a new laptop recover the history with every other laptop offline, history that diverged from the phone is merged on a laptop and the phone fast-forwards. |
