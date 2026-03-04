# Polymarket Sniper Bot — Handoff Prompt

Copy everything below this line into a new Claude thread:

---

## Project: Polymarket BTC Sniper Bot
**Location:** `/Users/sirlightbourne/polymarket-sniper/`
**Team:** Carl (owner), Koda (strategy), MG (strategy review), Atlas (builder/you), Kira (future phases)

## What This Bot Does
Last-second latency arbitrage on Polymarket BTC 5-minute Up/Down prediction markets. Buys shares guaranteed to settle at $1.00 while still trading below $1.00 in the final seconds before market close. Starting capital: $5 USDC.e on Polygon.

## Architecture (7 files)
- **config.py** — All tunable parameters, loaded from `.env`. DRY_RUN, position size, tier thresholds, safety gates, paths.
- **scanner.py** — Finds active BTC markets via Gamma API using predictable event slugs (`btc-updown-5m-{timestamp}`). Returns markets approaching settlement.
- **sniper.py** — Core engine. Connects WebSocket, monitors real-time prices, evaluates three-tier firing system, executes FOK orders via CLOB API.
- **orchestrator.py** — Main loop. Scans every 60s, dispatches sniper tasks, spawns settlement checks after live fills.
- **logger.py** — Append-only JSON logs (trades, ticks, tcross) + live_trades.csv for real-money performance tracking.
- **data_collector.py** — Standalone 48hr CSV logger for market research (logs/market_data.csv).
- **tests/test_sniper_dry.py** — 65 tests covering tiers, gates, price book, winner tracker, etc.

## Three-Tier Firing System
- **T1 (T-3.0 to T-2.0s):** Conservative — winner bid > 0.85, ask ≤ 0.97
- **T2 (T-2.0 to T-1.0s):** Standard — winner bid > 0.75, ask ≤ 0.98
- **T3 (T-1.0 to T-0.3s):** Aggressive — winner bid > 0.65, ask ≤ 0.985
- **Hard stop at T-0.3s** — never fire in last 300ms
- ONE order per market window. First tier that passes fires.

## Safety Gates (all must pass before firing)
1. spread < 0.05
2. ask_size >= order size (liquidity)
3. edge >= MIN_EDGE after fees
4. winner_is_stable (250ms or 2 consecutive ticks)
5. data_is_fresh (WS update within 500ms)
6. **Declining-ask filter:** If ask in current tier < peak ask from previous tier → skip
7. **ENABLED_TIERS gate:** Currently `["T1"]` only (T2/T3 disabled for first live session)

## Current State

### Config (.env)
- `DRY_RUN=False` (LIVE mode)
- `POSITION_SIZE_USD=1.0` ($1 per trade)
- `ENABLED_TIERS=["T1"]` (T1 only, hardcoded in config.py)
- Wallet EOA: `0x4Eb50a9E48BaED6563C6d2aFb98DAf130e07ab87`
- USDC.e balance: ~$5
- ERC20 approvals: set at $1,000 each for CTF Exchange, Neg Risk CTF Exchange, Neg Risk Adapter

### Running Processes (IMPORTANT — action needed)
Two orchestrator processes are running. This caused confusion overnight:
```
PID 63738 — OLD orchestrator (started 7:45 AM, has DRY_RUN=True from old .env load) ← KILL THIS
PID 80193 — OUR live bot (started 8:12 PM, DRY_RUN=False) ← KEEP or RESTART
PID 66519 — data_collector.py (still collecting to logs/market_data.csv)
```
**First action: kill PID 63738** (`kill 63738`), then verify PID 80193 is healthy or restart the orchestrator fresh.

### Overnight Results (Feb 26 8:12 PM → Feb 27 morning)
- **0 live trades executed.** No money was spent.
- 85 windows monitored since going live
- 74 (87%) hit `ask_high` — winning side already at $0.99, no edge
- 5 fires logged as DRY_RUN (from the OLD competing process)
- Skip reason breakdown: ask_high=2304, tier_disabled=586, winner_low=370
- The market was in a low-volatility stretch where winners are clear early and priced to $0.99 well before T-3s

### Key Finding from 48hr Data Collection (before going live)
- 344 total windows collected
- Only 12% of windows produce T1-grade edge (ask ≤ 0.97 with bid > 0.85 at T-3s)
- T1 hypothetical: 4/4 wins (100%), T2/T3 had the only loss
- Win rate across all fires: 80% (8W/1L/1NF/1U out of 11)
- The one LOSS was caused by a declining ask pattern → added the declining-ask filter

### On-Chain Details
- **Network:** Polygon mainnet (chain_id 137)
- **USDC.e contract:** `0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174` (NOT native USDC `0x3c499c...`)
- **Polymarket contracts approved:**
  - CTF Exchange: `0x4bFb41d5B3570DeFd03C39a084a7e35D0667AE21`
  - Neg Risk CTF Exchange: `0xC5d563A36AE78145C45a50134d48A1215220f80a`
  - Neg Risk Adapter: `0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296`
- **RPC:** `polygon-bor-rpc.publicnode.com` (polygon-rpc.com now requires auth)
- **CLOB API creds:** in `.env` (CLOB_API_KEY, CLOB_SECRET, CLOB_PASSPHRASE)

### Log Files
- `logs/trades.json` — All trade entries (DRY_RUN and LIVE)
- `logs/ticks.json` — Every tick evaluation in the T-3s window (~4.2MB)
- `logs/tcross.json` — Per-market summary with first-cross times (~154KB)
- `logs/market_data.csv` — 48hr data collector output (~36KB)
- `logs/live_trades.csv` — Live performance record (not yet created — no fills yet)
- `logs/errors.log` — Empty (no errors)

### What's Been Built and Tested
- [x] Scanner (Gamma API slug-based market discovery)
- [x] WebSocket price monitoring (PriceBook, WinnerTracker)
- [x] Three-tier evaluation with configurable thresholds
- [x] Safety gates (spread, liquidity, edge, stability, freshness)
- [x] Declining-ask filter (cross-tier ask trajectory check)
- [x] ENABLED_TIERS restriction (T1-only for launch)
- [x] FOK order execution via CLOB API
- [x] Dry run mode with full logging
- [x] Live trade CSV logging (log_live_trade in sniper.py)
- [x] Settlement checking (check_settlement in orchestrator.py, queries Gamma API post-settle)
- [x] 65/65 tests passing
- [x] On-chain ERC20 approvals ($1,000 each, 3 contracts)
- [x] Data collector (standalone 48hr background logger)

### Immediate TODO
1. **Kill the old orchestrator** (PID 63738) so only one bot runs
2. **Verify the live bot is healthy** (PID 80193) or restart fresh: `cd /Users/sirlightbourne/polymarket-sniper && source venv/bin/activate && python orchestrator.py`
3. **Monitor for first live trade** — bot needs a window where ask ≤ 0.97 and bid > 0.85 at T-3s. Expect ~1 fire per 40 minutes on average.
4. After first live fills, verify `logs/live_trades.csv` is created and settlement checking works

### Future Phases (not started)
- Telegram alerts (bot token + chat ID fields in config, no code yet)
- Multi-asset support (ETH, SOL, XRP slugs already in scanner templates)
- T2/T3 unlocking after T1 validation with better declining-ask thresholds
- Kira's involvement in later phases

### Running the Bot
```bash
cd /Users/sirlightbourne/polymarket-sniper
source venv/bin/activate

# Live mode (DRY_RUN=False in .env)
python orchestrator.py

# Run tests
python -m pytest tests/ -v

# Check balance (raw JSON-RPC)
python3 -c "
import json, urllib.request
usdc_e = '0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174'
wallet = '0x4Eb50a9E48BaED6563C6d2aFb98DAf130e07ab87'
data = '0x70a08231' + wallet[2:].lower().zfill(64)
payload = json.dumps({'jsonrpc':'2.0','method':'eth_call','params':[{'to':usdc_e,'data':data},'latest'],'id':1}).encode()
req = urllib.request.Request('https://polygon-bor-rpc.publicnode.com', payload, {'Content-Type':'application/json'})
resp = json.loads(urllib.request.urlopen(req).read())
balance = int(resp['result'], 16) / 1e6
print(f'USDC.e balance: \${balance:.6f}')
"
```
