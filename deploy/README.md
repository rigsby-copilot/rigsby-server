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

## 2. Rigsby

```bash
sudo useradd --create-home --shell /bin/bash rigsby
sudo -iu rigsby
curl -LsSf https://astral.sh/uv/install.sh | sh
git clone https://github.com/Rahul-Baradol/rigsby.git && cd rigsby/laptop
uv sync --frozen
```

## 3. Claude Code (as the `rigsby` user)

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

Log in either way:

- **Interactively:** run `claude` once as the service user and sign in. Nothing else is needed.
- **With a token:** run `claude setup-token` on your laptop and store the token outside the repo.
  The service reads this file if it exists:

  ```bash
  sudo mkdir -p /etc/rigsby
  echo 'CLAUDE_CODE_OAUTH_TOKEN=…' | sudo tee /etc/rigsby/env >/dev/null
  sudo chown root:rigsby /etc/rigsby/env && sudo chmod 640 /etc/rigsby/env
  ```

Check it as the service user: `sudo -iu rigsby claude -p "say hi"`. Slack actions use claude.ai
connectors, so use a claude.ai login (not an API key) if you use Slack.

## 4. Service and nginx

```bash
sudo cp deploy/rigsby-server.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rigsby-server
curl http://127.0.0.1:8770/health                      # the server answers locally
```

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
(`laptop/rigsby/server/activity.py`). It does show *when* Rigsby is used. After pulling a new
version of the page, copy it again: `sudo cp deploy/activity/index.html /var/www/rigsby/`.

## 5. Pair the phone and the laptop

On the server (as `rigsby`, from `~/rigsby/laptop`):

```bash
uv run rigsby-server pair phone --import pairing.json   # copy ~/.config/rigsby/pairing.json from the laptop
# or: on the phone tap "Pair with server", then: uv run rigsby-server pair phone
uv run rigsby-server pair laptop                        # prints a code
```

- On the phone: Rigsby Operator → **Server URL** → `https://server.rigsby.rahulbaradol.in`, then **Start operator**.
- On the laptop: `rigsby connect https://server.rigsby.rahulbaradol.in` and enter the code.
- `rigsby status` shows the phone connected.

## 6. Connectors and memory

They live with the agent, so set them up on the server: `rigsby-server slack setup`,
`rigsby-server github setup` (after `gh auth login` as `rigsby`), `rigsby-server atlas setup --url http://127.0.0.1:8000` (Atlas on the same instance; see its `deploy/README.md`).
Copy `~/.config/rigsby/memory.md` from the laptop if you want to keep your notes.

Claude Code tasks now run against the server's copies of repositories, not your laptop's.

## Backups

`~/.config/rigsby` (pairing keys, connector setups, memory) and `~/.local/share/rigsby/runs`
(run logs with screenshots). The keys are secrets: encrypt backups.
