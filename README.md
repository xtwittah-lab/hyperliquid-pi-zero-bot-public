# Hyperliquid Pi Zero Bot

A self-hosted Hyperliquid trading bot designed to run 24/7 on a **Raspberry Pi Zero W** (ARMv6) with Raspberry Pi OS Lite 32-bit. Pure Python, no pandas/numpy at runtime. Optional 3.2" ILI9341 TFT HUD and a local web dashboard.

This repository is a sanitized, public snapshot of the running system. It is **not** financial advice, it has **no guaranteed edge**, and you can lose money.

## Disclaimer

**This is not financial advice.** The software is provided as-is, under the MIT license, with **no warranties and no guarantees of profit, uptime, or correctness**. Markets, vaults, funding rates, and on-chain execution can all go against you. Use at your own risk, start small, and only trade capital you can afford to lose. Past backtests (including any numbers mentioned in comments or tests) do not predict future results.

## Security — read this first

- **Never commit** `.env`, `config.json`, key files, or screenshots of the live UI. See `SECURITY.md`.
- The Hyperliquid **API / agent wallet can place and cancel orders, but it cannot withdraw** or move funds to vaults. Vault deposits and perp↔spot transfers stay manual, signed by your main wallet. Create the agent in the Hyperliquid app (see below) and **never** put your main-wallet private key on the Pi.
- **Dashboard:** `dashboard_server.py` binds to **`127.0.0.1:8765`** by default. **Every route** (`GET /`, `GET /api/live`, `GET /pnl`, and all POST controls) requires `DASHBOARD_TOKEN` and fails closed if it is missing. Visit `http://127.0.0.1:8765/?key=YOUR_TOKEN` once to store a cookie.
  - LAN access is an **explicit opt-in**: `--host 0.0.0.0` (and the same flag in the systemd unit). The token is still required on every route.
  - **Do not port-forward** 8765 (or any bot port) on your router.
- **Raspberry Pi Connect is optional** and off by default. The unit lives in `systemd/optional/` and is not installed by the commands below. It can expose a remote sign-in URL. Leave it disabled unless you want that.
- The optional paper stocks tile (`stocks_status.py`) defaults to `127.0.0.1` and only accepts a single private/loopback IPv4 you set with `STOCKS_STATUS_HOST`. Do not point it at a public host.

## Hardware

- Raspberry Pi Zero W (ARMv6). Raspberry Pi OS **Lite 32-bit**.
- Optional: 3.2" SPI ILI9341 TFT with XPT2046 touch and three buttons (overlay `tft9341.dtbo` is included).
- A later Pi (3/4/5) will also run this, but the wheelhouse is built for ARMv6 / CPython 3.11.

## What it does

- **Perp bot** (`bot.py`): configurable 1h strategies (including a “smart vault copy + dip” profile and an I3 daily breakout sleeve), risk guards, on-chain stop-loss supervision.
- **Plan engine** (`plan.py`): portfolio sleeves (perp bot, optional BTC core, HLP vault, optional extra vault, dip ladder). Vault transfers are never signed by the agent — the bot writes Greek-language instructions for you instead.
- **Failsafe** (`failsafe_monitor.py`): process watchdog and stop-loss guard.
- **Dashboard** (`dashboard_server.py`): local web UI on port 8765.
- **TFT HUD** (`tft_hud.py`): account, plan, weather, optional paper-stocks tile.
- **Carry sleeve** (`carry.py`): optional delta-neutral funding sleeve (off by default). See `README_CARRY.md`.
- **HMM shadow** (`hmm_shadow.py`): log-only BTC regime estimate; it does not place orders.

Public Hyperliquid vault addresses (for example the official HLP vault `0xdfc24b077bc1425ad1dea75bcb6f8158e10df303`) appear in the example config. Point them at whatever vaults you actually use.

## Create a Hyperliquid API / agent wallet

1. Open [app.hyperliquid.xyz](https://app.hyperliquid.xyz) with your **main** wallet (the account that holds the funds).
2. Go to **More → API** (or API / Agent wallets).
3. Generate a new API wallet. Approve it for **trading only**.
4. Copy the agent address and its 64-hex private key into `.env` as `HL_AGENT_ADDRESS` and `HL_AGENT_PRIVATE_KEY`. Set `HL_ACCOUNT_ADDRESS` to your main account.
5. Confirm in the official UI that the key **cannot withdraw**. If you ever rotate the key, update `.env` and restart `hyperliquid-bot`.

Store the main wallet key offline. If the Pi is lost or copied, revoke the agent in the Hyperliquid app.

## Install (Raspberry Pi OS Lite 32-bit)

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-pip python3-venv python3-pil fonts-dejavu-core

sudo mkdir -p /home/pi/hyperliquid-bot
sudo chown -R pi:pi /home/pi/hyperliquid-bot
# copy this repository into /home/pi/hyperliquid-bot

cd /home/pi/hyperliquid-bot
python3 -m venv --system-site-packages .venv
# ARMv6: install the bundled wheels (no compiler needed)
.venv/bin/pip install --no-index --find-links wheelhouse -r requirements.txt
# On a later Pi you can instead:  .venv/bin/pip install -r requirements.txt

cp .env.example .env
cp config.example.json config.json
# edit .env and config.json  — set addresses, DASHBOARD_TOKEN, weather lat/lon, capital

sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hyperliquid-bot hyperliquid-failsafe hyperliquid-dashboard
sudo systemctl enable --now hyperliquid-wifi-keepalive.timer
# optional, and not required to trade:
# sudo systemctl enable --now hyperliquid-tft
# sudo systemctl enable --now hyperliquid-hmm-shadow.timer hyperliquid-hmm-signals.timer
# Raspberry Pi Connect is optional and lives in systemd/optional/. Do not enable it
# unless you want a remote sign-in path. Read systemd/optional/README.md first.
# sudo cp systemd/optional/hyperliquid-pi-connect-setup.service /etc/systemd/system/
# sudo systemctl enable --now hyperliquid-pi-connect-setup
```

If you use a venv, either change `ExecStart` in the unit files to `/home/pi/hyperliquid-bot/.venv/bin/python`, or install the dependencies on the system interpreter that the units already call (`/usr/bin/python3`).

### Optional TFT

Add to `/boot/firmware/config.txt` (or `/boot/config.txt`):

```
dtparam=spi=on
dtoverlay=tft9341,rotate=270
```

Copy `tft9341.dtbo` into `/boot/firmware/overlays/` (and `/boot/overlays/` if that directory exists), then reboot and enable `hyperliquid-tft`. Calibrate touch from the on-screen flow; values are stored under `config.json → tft.touch`.

## Configuration

| File | Role |
| --- | --- |
| `.env` | Account address, agent key, webhook, `DASHBOARD_TOKEN` |
| `config.json` | Strategies, risk guards, plan sleeves, weather, TFT, starting capital (`paper_initial_equity_usdc`, optional `extra_deposits`) |

`config.example.json` is a working template. `mode` defaults to **testnet**. Personal fields are empty, and the only filled vault address is the public HLP vault (add any other vault address yourself). The second vault is named `Extra vault` until you rename it. The dip ladder stays dry-run until you set `plan.dip.dry_run_orders` to `false` and replace the placeholder date in `live_not_before` (`2099-01-01`).

Display times follow `timezone` in `config.json` (any IANA name; the example is `Europe/Athens`). The dashboard, the plan reminders, and the Open-Meteo forecast all use that value. Weather still comes from Open-Meteo.

## Tests

Most unit tests are stdlib-only and do not need a live `.env` or `config.json`:

```bash
python3 -m py_compile *.py tests/*.py tools/*.py
python3 -m unittest discover -s tests -v
```

A few bot-routing tests are skipped if `hyperliquid-python-sdk` is not installed. An optional I3 backtest comparison runs only when `HL_BACKTEST_DIR` points at a compatible backtest tree.

## License

MIT © 2026 the contributors. See `LICENSE`.

---

## Ελληνικά (σύντομα)

Αυτό είναι ένα αυτοφιλοξενούμενο bot του Hyperliquid για **Raspberry Pi Zero W** (Raspberry Pi OS Lite 32-bit). Τρέχει τον perp bot, το πλάνο (HLP / προαιρετικός πυρήνας BTC / dip), failsafe, τοπικό dashboard (θύρα 8765) και προαιρετική οθόνη TFT.

**Δεν είναι επενδυτική συμβουλή.** Δεν υπάρχει εγγύηση κέρδους. Το χρησιμοποιείτε με δικό σας ρίσκο.

**Ασφάλεια:** το κλειδί API/agent **δεν μπορεί να κάνει ανάληψη**. Μην βάλετε ποτέ το κλειδί του κύριου πορτοφολιού στο Pi. Το dashboard ακούει στο `127.0.0.1` και **κάθε διαδρομή** (`GET /`, `/api/live`, `/pnl` και τα POST) θέλει `DASHBOARD_TOKEN`. Για LAN χρειάζεται ρητά `--host 0.0.0.0` και πάλι το token. **Μην κάνετε port-forward**. Το Raspberry Pi Connect είναι προαιρετικό (`systemd/optional/`). Λεπτομέρειες στο `SECURITY.md`.

Εγκατάσταση: αντιγράψτε το repo στο `/home/pi/hyperliquid-bot`, `cp .env.example .env` και `cp config.example.json config.json`, συμπληρώστε διευθύνσεις και το token, εγκαταστήστε τις μονάδες στο `systemd/`.
