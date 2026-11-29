# Deploying the Rigsby server to EC2

The server runs the agent; the phone and your laptop both dial out to it over `wss://`, so the
instance needs only ports 80 and 443 open (80 is for Let's Encrypt). Every message is also sealed
with each device's pairing key, so nginx, which terminates TLS, cannot read or forge commands.

## 1. Instance

- Ubuntu 24.04, `t3.small` or larger (Rigsby itself is light; Claude Code needs Node).
- Security group: inbound 80 and 443 from anywhere, 22 from your IP only.
- A DNS A record for `server.rigsby.rahulbaradol.in` pointing at the instance's Elastic IP. Add it
  where `rahulbaradol.in`'s DNS is managed; the portfolio itself can stay wherever it is hosted.
  Check with `dig +short server.rigsby.rahulbaradol.in` before asking for a certificate.

## 2. Claude Code

As the user the server will run as (e.g. `ubuntu`):

```bash
curl -fsSL https://claude.ai/install.sh | bash
claude                                   # sign in once, then exit
```

Or use a long-lived token instead: run `claude setup-token` on your laptop and store it outside the
repo. The service reads this file if it exists:

```bash
sudo mkdir -p /etc/rigsby
echo 'CLAUDE_CODE_OAUTH_TOKEN=…' | sudo tee /etc/rigsby/env >/dev/null
sudo chown root:$(id -gn) /etc/rigsby/env && sudo chmod 640 /etc/rigsby/env
```

Slack actions use claude.ai connectors, so use a claude.ai login (not an API key) if you use Slack.

## 3. Rigsby

```bash
git clone https://github.com/Rahul-Baradol/rigsby.git ~/rigsby && cd ~/rigsby
python3 install.py server               # answer yes to the systemd service
curl http://127.0.0.1:8770/health       # the server answers locally
```

The installer installs uv if needed, puts `rigsby-server` on your PATH (an editable install of this
checkout), and writes `/etc/systemd/system/rigsby-server.service` from `deploy/rigsby-server.service`
for your user. To update later: `git pull && python3 install.py server -y` (or just
`git pull && sudo systemctl restart rigsby-server` when no dependencies changed).

## 4. nginx and HTTPS

Get the certificate while nginx still serves only its default site (the Rigsby site refers to the
certificate files, so it cannot load before they exist). certbot's nginx plugin also renews it:

```bash
sudo apt install -y nginx certbot python3-certbot-nginx
sudo certbot certonly --nginx -d server.rigsby.rahulbaradol.in
```

Then install the site:

```bash
sudo mkdir -p /var/www/certbot /var/www/rigsby
sudo cp deploy/activity/index.html /var/www/rigsby/index.html   # the public activity page
sudo cp deploy/nginx-rigsby.conf /etc/nginx/conf.d/rigsby.conf
sudo rm -f /etc/nginx/sites-enabled/default           # optional: nothing else on this instance
sudo nginx -t && sudo systemctl reload nginx
curl https://server.rigsby.rahulbaradol.in/health
sudo certbot renew --dry-run                           # renewal works with the site in place
```

`https://server.rigsby.rahulbaradol.in/` is now a public, live activity log: nginx serves the static
page, which polls `/activity.json` every few seconds. It shows only kinds of events ("Laptop started
a run", "Claude chose the next step: tap", "Rigsby asked the phone to lock"), never prompts, typed
text, apps, screen content, Slack or GitHub details, device names or IP addresses
(`server/rigsby_server/activity.py`). It does show *when* Rigsby is used. After pulling a new
version of the page, `python3 install.py server` copies it there again (or by hand:
`sudo cp deploy/activity/index.html /var/www/rigsby/`).

## 5. Email sign-in (Resend)

Devices sign in with a 6-digit code emailed from `no-reply@rigsby.rahulbaradol.in`.

1. In [Resend](https://resend.com), add the domain `rigsby.rahulbaradol.in` and create the DNS records
   it lists (SPF/DKIM `TXT` and `MX` under `rahulbaradol.in`); wait until Resend shows it verified.
2. Create an API key with *sending* access and add it to the service's environment file:

   ```bash
   sudo mkdir -p /etc/rigsby
   echo 'RESEND_API_KEY=re_…' | sudo tee -a /etc/rigsby/env >/dev/null
   sudo chown root:$(id -gn) /etc/rigsby/env && sudo chmod 640 /etc/rigsby/env
   sudo systemctl restart rigsby-server
   ```

3. Allow your email, and check that mail arrives:

   ```bash
   rigsby-server profile add you@example.com --owner
   set -a; . /etc/rigsby/env; set +a; rigsby-server mail-test you@example.com
   ```

## 6. Sign in the phone and the laptop

The clients have this server's URL built in (`RIGSBY_SERVER_URL`, default
`https://server.rigsby.rahulbaradol.in`), so neither asks for it.

- Phone: Rigsby Operator → **Start Rigsby** → your email → the code from the email.
- Laptop: `rigsby setup` (your email, then the code), then `rigsby start`.
- `rigsby status` shows the phone connected; `rigsby-server devices` lists both, with the email.

Devices paired with the older pairing codes keep working.

## 7. Connectors and memory

They live with the agent, so set them up on the server: `rigsby-server slack setup`,
`rigsby-server github setup` (after `gh auth login` as the service user), `rigsby-server atlas setup --url http://127.0.0.1:8000` (Atlas on the same instance; see its `deploy/README.md`).
The memory lives on your devices, not here: an old `~/.config/rigsby/memory.md` on the server is handed to the first laptop that syncs and then deleted.

Claude Code tasks now run against the server's copies of repositories, not your laptop's.

## Backups

`~/.config/rigsby` (device keys, the profile, connector setups) and `~/.local/share/rigsby/runs`
(run logs with screenshots). The keys are secrets: encrypt backups.
