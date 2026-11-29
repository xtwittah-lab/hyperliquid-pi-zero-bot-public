# Security

Read this before you copy the example config onto a machine that can trade.

## The agent key cannot withdraw

The Hyperliquid agent / API key can place and cancel orders. It cannot withdraw funds, and it cannot sign vault deposits or a perp-to-spot `usdClassTransfer`. Those actions stay manual and are signed by your main wallet in the Hyperliquid app.

Create the agent under **More → API**, approve it for trading only, and confirm in the official UI that it cannot withdraw. Put only `HL_AGENT_PRIVATE_KEY` on the Pi. Keep the main-wallet key offline. If the Pi is lost or copied, revoke the agent in the app.

## Never commit `.env`

Do not commit `.env`, `config.json`, or any private key. Copy `.env.example` and `config.example.json` and keep the real files only on the machine that runs the bot.

`.gitignore` ignores `.env`, `.env.*` (`.env.example` stays tracked), `*.pem`, `*.key`, `id_rsa`, `id_rsa.pub`, `id_ed25519`, and `id_ed25519.pub`. Runtime state (`state.json`, trade logs, `rpi_connect_url.txt`) is ignored too. Do not force-add those files.

## Dashboard bind and authentication

`dashboard_server.py` listens on **127.0.0.1:8765** unless you pass another `--host`.

Every data route requires `DASHBOARD_TOKEN`:

- `GET /` and `GET /index.html`
- `GET /api/live`
- `GET /pnl`
- every `POST` route (`/api/toggle_bot`, `/api/check_now`, `/api/tft`, `/api/plan_action`)

If the token is missing, those routes return 401. Send it as `X-Dashboard-Token`, `Authorization: Bearer <token>`, `?key=<token>`, or the `dash_key` cookie set by opening `/?key=<token>` once.

LAN access is an explicit opt-in. Change the process and the systemd unit to `--host 0.0.0.0` only when you want other machines on your network to connect. The token is still required on every route.

## No port forwarding

Do not port-forward 8765, or any other bot port, on your router. Do not publish the dashboard on the public internet. Use loopback, or your LAN after the opt-in above, or a VPN such as Tailscale.

## Raspberry Pi Connect is optional

`systemd/optional/hyperliquid-pi-connect-setup.service` is not part of the default install. It turns on Raspberry Pi Connect and may place a remote sign-in URL on disk and in your webhook. Leave it disabled unless you want that remote-access path. Treat the sign-in URL as a secret.

## Redact screenshots

Before you share a screenshot, photo, or log, remove:

- account and agent addresses
- balances, order sizes, and PnL
- hostnames, LAN IPs, and the dashboard URL if it contains a token
- webhook URLs and Raspberry Pi Connect sign-in links

The example config uses round placeholders (equity `1000`, a `2099-01-01` dip go-live date, vault name `Extra vault`). Replace them with your own values only in the untracked `config.json`.
