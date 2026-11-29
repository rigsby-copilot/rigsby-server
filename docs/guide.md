# The Rigsby server: the guide

Setting up and running `rigsby-server`. Deploying it on a server with nginx and TLS: [deploy/README.md](../deploy/README.md).

### Server (Python 3.10+, [Claude Code](https://claude.com/claude-code) logged in)

For EC2, follow [deploy/README.md](../deploy/README.md). To try it on your laptop first:

```
python3 install.py
rigsby-server profile add you@example.com   # an email that may sign devices in
RIGSBY_MAIL=console rigsby-server serve --host 0.0.0.0   # ws://<laptop-ip>:8770; codes print here
```

**Profiles.** Each email on the allowlist is its own Rigsby profile: the devices it signs in (one phone,
any number of laptops), its memory, runs and run history, Claude Code jobs and shared clipboard. Profiles
never see each other's; only rooms connect them (see "Rooms"). Add other people with
`rigsby-server profile add their@email.com`.

**The allowlist switch.** `rigsby-server allowlist off` lets any email sign in, each as its own
profile; `rigsby-server allowlist on` (the default) allows only the emails on the list again. Before
turning it on, it lists the devices of emails that aren't on the list and asks. Those devices are
then signed out: within a few seconds if they're online, otherwise when they next connect. Each one
deletes its key and its Slack, GitHub and Atlas keys, keeps its memory, rooms and jobs (for that
email only), and tells its user why, with a desktop notification on a laptop and a notification on
the phone. `rigsby-server allowlist` shows the state.

No profile is special: Slack, GitHub and Atlas use each
profile's own keys, which stay on its laptops (see "Your keys"). Everyone's runs use the server's Claude Code.

Devices sign in with a 6-digit code emailed through [Resend](https://resend.com) from
`no-reply@rigsby.rahulbaradol.in` (set `RESEND_API_KEY`; see [deploy/README.md](../deploy/README.md)).
`RIGSBY_MAIL=console` prints the codes in the server's output instead, for testing.

```
```


## Safety

- **No unauthenticated control.** Only `/health`, the redacted `/activity.json` and sign-in are open.
  A device signs in with a 6-digit code emailed to an address on the server's profile: the device and
  server run an ECDH (P-256) exchange and derive the device's key from it *and* the code (HKDF), so
  neither the key nor the code crosses the network; 5 tries per code, 10 minutes, rate-limited sends.
  Every later message is AES‑256‑GCM encrypted under that key, bound to its endpoint and timestamp,
  and rejected if replayed. Responses are bound to their request. Signing the phone in again
  replaces its old key; `rigsby-server unpair KEY_ID` signs any device out.
- **Confirmation for irreversible actions.** Claude must flag purchases, payments, sends, posts and
  deletions; independently, the laptop forces confirmation when the tapped element's label looks
  like a commit button ("Place order", "Pay", "Send", …). You must type `yes`.
- **No app secrets.** The operator refuses to type into password fields. When an app asks for a
  fingerprint, PIN, password, pattern or OTP, Claude uses `wait_for_user`: Rigsby tells you what to
  do on the phone and carries on by itself once the screen changes.
- **Lock screen (optional).** Tap **Set unlock pattern** in the app and draw your pattern twice. It is
  encrypted with an Android Keystore key and never leaves the phone (that screen is also blocked from
  screenshots). When a run finds the phone locked, the laptop asks you, and on `yes` the phone draws the
  pattern on the lock screen. Under **Apps allowed to use the pattern** you can also list apps (e.g.
  `com.azure.authenticator`) whose own unlock prompt it may answer, again only after your `yes`; that list
  can only be edited on the phone. Prompts an app delegates to Android Settings (Microsoft Authenticator does
  this on Samsung) count as Settings' and are left to you; Rigsby resumes once you approve. It is never used
  on other apps' prompts, Claude cannot trigger it, and one
  failed attempt pauses it until you save the pattern again, so it cannot lock you out. Without a saved
  pattern (or if you say no), unlock the phone yourself and the run resumes automatically.
  Pattern locks only; PIN and password lock screens are not supported. `rigsby unlock` does it on demand.
  Nothing is drawn while you record the pattern in the app. To keep the lock screen from drawing it while
  Rigsby unlocks, turn off Android's **Make pattern visible** (Screen lock settings; on Samsung, Lock
  screen → Secure lock settings).
- **No laptop access for the model.** Claude is invoked with `--tools ""` (no Bash, no file tools,
  no MCP), so it can only look at the screen and answer. Slack posts and GitHub requests are made by
  Rigsby from validated fields, never written by the model (see "Slack without the phone" and "GitHub Actions").
- **Commands from Slack** count only from the Slack user who owns the user token; anyone else is refused.
- On-screen text is treated as untrusted content, not instructions.

