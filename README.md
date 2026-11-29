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
the server, so check Anthropic's terms before letting other people use yours. The server is a relay: it
keeps no runs, screenshots, notes or room contents. A run's steps and screenshots are held in memory while
it runs, then handed to the profile's laptops, which keep the history and sync it between themselves
through the server. What it stores on disk is the signed-in devices' keys and the allowlist (to know who
may connect), a hash of each room ID (so IDs stay unique), and its logs. The people who sign in still trust you
with what passes through, so tell them (see `rigsby-server --help` for the allowlist of who may sign in). Sign-in
codes are emailed through Resend, from `RIGSBY_MAIL_FROM` (a domain you have verified there).

To deploy it (nginx, TLS and systemd), see
[deploy/README.md](https://github.com/rigsby-copilot/rigsby-server/blob/main/deploy/README.md).

Licensed under the GNU Affero General Public License v3.0 or later.
