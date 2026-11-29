# rigsby-server

The [Rigsby](https://github.com/Rahul-Baradol/rigsby) server: the agent that does what you ask. It
drives your Android phone through the Rigsby Operator app, and uses Slack, GitHub, Atlas and Claude
Code jobs, for the laptops and phones signed in to it.

Laptops and phones dial out to it over `wss://`, and every message is also sealed with each device's
own key. It needs [Claude Code](https://claude.com/claude-code) installed and logged in.

```
pip install rigsby-server
rigsby-server allowlist           # who may sign in (rigsby-server --help for the rest)
rigsby-server serve
```

To deploy it (nginx, TLS and systemd), see
[deploy/README.md](https://github.com/Rahul-Baradol/rigsby/blob/main/deploy/README.md).

Licensed under the GNU Affero General Public License v3.0 or later.
