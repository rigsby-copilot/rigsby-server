# rigsby-server

The [Rigsby](https://github.com/rigsby-copilot) server: the agent that does what you ask. It
drives your Android phone through the
[Rigsby Android](https://github.com/rigsby-copilot/rigsby-android) app, and uses Slack, GitHub, Atlas and Claude
Code jobs, for the laptops and phones signed in to it.

Laptops and phones dial out to it over `wss://`, and every message is also sealed with each device's
own key. It needs [Claude Code](https://claude.com/claude-code) installed and logged in.

```
pip install rigsby-server
rigsby-server allowlist           # who may sign in (rigsby-server --help for the rest)
rigsby-server serve
```

Whoever runs a server is responsible for it. Every run uses the Claude account logged in to Claude Code on
the server, so check Anthropic's terms before letting other people use yours. The server keeps a log
of every run (the task, each step and screenshots of the phone) under `~/.local/share/rigsby/runs`, and the
people who sign in trust you with that and with their notes and rooms passing through, so tell them what
you keep (see `rigsby-server --help` for the allowlist of who may sign in). Sign-in
codes are emailed through Resend, from `RIGSBY_MAIL_FROM` (a domain you have verified there).

To deploy it (nginx, TLS and systemd), see
[deploy/README.md](https://github.com/rigsby-copilot/rigsby-server/blob/main/deploy/README.md).

Licensed under the GNU Affero General Public License v3.0 or later.
