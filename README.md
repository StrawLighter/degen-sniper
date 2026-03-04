# Polymarket Sniper Bot

Last-second latency arbitrage bot for Polymarket 15-minute crypto prediction markets.

## Strategy

Polymarket runs 15-minute "Up or Down?" markets for BTC, ETH, and SOL every 15 minutes. Each market settles at $1.00 (winning side) or $0.00 (losing side).

In the final ~1 second before settlement, the outcome is already decided but shares still trade below $1.00 due to order book latency. This bot buys winning shares at $0.97-0.99 and collects $1.00 at settlement.

**Trigger conditions (ALL must be true):**
1. Time remaining ≤ 1.0 second
2. Winning side price > $0.50 (outcome is clear)
3. Best ask price < $0.99 (edge exists)

All orders are **Fill or Kill (FOK)** — fills instantly or cancels. No hanging orders.

## Setup

```bash
# Clone and install
git clone <repo-url>
cd polymarket-sniper
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Configure
cp .env.example .env
# Edit .env with your keys
```

## Configuration

Edit `.env`:

| Variable | Default | Description |
|----------|---------|-------------|
| `PRIVATE_KEY` | — | Your Polygon wallet private key |
| `CLOB_API_KEY` | — | Polymarket CLOB API key |
| `CLOB_SECRET` | — | CLOB API secret |
| `CLOB_PASSPHRASE` | — | CLOB API passphrase |
| `DRY_RUN` | `True` | Log trades without executing |
| `POSITION_SIZE_USD` | `1` | USD per snipe |

## Usage

```bash
# 1. Approve USDC allowance (one time)
python approve.py

# 2. Test the scanner
python scanner.py

# 3. Run in dry-run mode (default)
python orchestrator.py

# 4. Go live (after validating dry runs)
# Set DRY_RUN=False in .env
python orchestrator.py
```

## Project Structure

```
polymarket-sniper/
├── config.py          # Central configuration
├── approve.py         # One-time USDC allowance
├── scanner.py         # Find active 15-min markets
├── sniper.py          # Core trading logic (THE MONEY SCRIPT)
├── orchestrator.py    # Main loop: scan → snipe → repeat
├── logger.py          # Trade logging & P&L tracking
├── monitor.py         # Telegram alerts (Phase 2)
├── tests/             # Test suite
└── logs/              # Trade and error logs
```

## Deployment (Hostinger VPS)

```bash
# Install
apt update && apt install python3 python3-pip python3-venv git -y
cd /home && git clone <repo-url> && cd polymarket-sniper
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env

# Validate
python approve.py
python scanner.py
python orchestrator.py  # dry run first

# systemd service
sudo cp polysniper.service /etc/systemd/system/
sudo systemctl enable polysniper
sudo systemctl start polysniper
```

## Safety Rules

- **DRY_RUN=True** by default — always validate first
- **FOK orders only** — no hanging orders, ever
- **$1 test trade** before scaling position size
- **Never commit .env** — verify with `git log --all -- .env`
