# Deploying the Rigsby server to EC2

The server runs the agent; the phone and your laptop both dial out to it over `wss://`, so the
instance needs only ports 80 and 443 open (80 is for Let's Encrypt). Every message is also sealed
with each device's pairing key, so Caddy, which terminates TLS, cannot read or forge commands.

## 1. Instance

- Ubuntu 24.04, `t3.small` or larger (Rigsby itself is light; Claude Code needs Node).
- Security group: inbound 80 and 443 from anywhere, 22 from your IP only.
- A DNS A record, e.g. `rigsby.example.com`, pointing at the instance's Elastic IP.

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

Log in with a long-lived token from your laptop (`claude setup-token`), stored outside the repo:

```bash
sudo mkdir -p /etc/rigsby
echo 'CLAUDE_CODE_OAUTH_TOKEN=…' | sudo tee /etc/rigsby/env >/dev/null
sudo chown root:rigsby /etc/rigsby/env && sudo chmod 640 /etc/rigsby/env
```

Check it as the service user: `sudo -iu rigsby env $(sudo cat /etc/rigsby/env) claude -p "say hi"`.
Slack actions use claude.ai connectors, so use the token (not an API key) if you use Slack.

## 4. Service and Caddy

```bash
sudo cp deploy/rigsby-server.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rigsby-server
sudo apt install -y caddy
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile   # set your domain first
sudo systemctl reload caddy
curl https://rigsby.example.com/health
```

## 5. Pair the phone and the laptop

On the server (as `rigsby`, from `~/rigsby/laptop`):

```bash
uv run rigsby-server pair phone --import pairing.json   # copy ~/.config/rigsby/pairing.json from the laptop
# or: on the phone tap "Pair with server", then: uv run rigsby-server pair phone
uv run rigsby-server pair laptop                        # prints a code
```

- On the phone: Rigsby Operator → **Server URL** → `https://rigsby.example.com`, then **Start operator**.
- On the laptop: `rigsby connect https://rigsby.example.com` and enter the code.
- `rigsby status` shows the phone connected.

## 6. Connectors and memory

They live with the agent, so set them up on the server: `rigsby-server slack setup`,
`rigsby-server github setup` (after `gh auth login` as `rigsby`), `rigsby-server city setup --url …`.
Copy `~/.config/rigsby/memory.md` from the laptop if you want to keep your notes.

Claude Code tasks now run against the server's copies of repositories, not your laptop's.

## Backups

`~/.config/rigsby` (pairing keys, connector setups, memory) and `~/.local/share/rigsby/runs`
(run logs with screenshots). The keys are secrets: encrypt backups.
