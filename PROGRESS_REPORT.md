# Polymarket Sniper Bot — Progress Report v2
**Date:** February 13, 2026
**From:** Atlas (Builder)
**To:** Koda (Strategy & Planning), MG (Strategy Review), Carl (Architect/Owner)

---

## Status: Koda+MG Three-Tier Spec — FULLY IMPLEMENTED

The three-tier firing system with all safety gates, winner stability checks, and stale data guards has been built, tested (57/57 passing), and pushed to main. The bot is ready for its 24-hour dry run.

---

## Build History

| Commit | What |
|--------|------|
| `c660949` | Initial build — scanner, sniper, orchestrator, logger, approve, tests |
| `c75a0d1` | Scanner rewrite — slug-based market discovery for live 5m/15m markets |
| `710cb4e` | **Three-tier firing system with safety gates (Koda+MG spec)** |

---

## What's Live Now

| Component | Status | Details |
|-----------|--------|---------|
| config.py | Done | All tier params, safety gates, stability/stale guards |
| sniper.py | **Rewritten** | Three-tier evaluation, PriceBook, WinnerTracker, safety gates |
| logger.py | **Upgraded** | Tick-level logging (ticks.json), daily tier summaries |
| scanner.py | Done | Slug-based BTC 5m discovery |
| orchestrator.py | Done | Hourly P&L + tier summary stats |
| approve.py | Done | py-clob-client v0.34.5 compatible |
| monitor.py | Done | Telegram stub (Phase 2) |
| Tests | **57/57 passing** | Covers tiers, gates, PriceBook, WinnerTracker, boundaries |

---

## Three-Tier System (Koda+MG Merged Spec)

### Tier Definitions

| Tier | Time Window | Min Winner (bid) | Max Ask | Min Edge | Description |
|------|-------------|-------------------|---------|----------|-------------|
| T1 | T-3.0 to T-2.0s | > 0.85 | <= 0.97 | 0.01 | Conservative — high confidence, best edge |
| T2 | T-2.0 to T-1.0s | > 0.75 | <= 0.98 | 0.01 | Standard — moderate confidence |
| T3 | T-1.0 to T-0.3s | > 0.65 | <= 0.985 | 0.005 | Aggressive — lower bar, tighter edge |

**Hard stop at T-0.3s** — never fires in the last 300ms (settlement risk).

**ONE order per market window** — first tier that passes all checks fires, market is locked done.

### Winner Determination

Winner is determined by **best_bid** (not last trade price). Rationale: best_bid is more stable and harder to fake with wash trades.

### Safety Gates (ALL must pass before firing)

| Gate | Check | Config Param |
|------|-------|-------------|
| Spread | `ask - bid < 0.05` | MAX_SPREAD = 0.05 |
| Liquidity | `ask_size >= order_shares` | — |
| Edge | `(1.0 - ask) >= min_edge - fee` | MIN_EDGE = 0.01, FEE_ESTIMATE = 0.005 |
| Winner Stability | Held 250ms OR 2 consecutive ticks | WINNER_STABILITY_MS = 250 |
| Data Freshness | WS update within 500ms | STALE_WS_THRESHOLD_MS = 500 |

### New Components

- **PriceBook** — Tracks `best_bid`, `best_ask`, and `ask_size` per token from WebSocket data
- **WinnerTracker** — Deque-based stability tracker; winner must hold for 250ms or 2 consecutive WS ticks before we trust it
- **gates_pass()** — Runs all 5 safety gates in sequence, returns (pass/fail, reason)
- **evaluate_tier()** — Matches current time window to correct tier, checks price thresholds
- **Tick logging** — Every evaluation inside T-3 to T-0 window is written to `logs/ticks.json`

---

## Earlier Dry Run Results (Pre-Tier System)

### Session — February 13, 2026

With the old single-trigger system (T-1s only):

```
Window 1: 0.97s left | Down @ $0.99 | SKIP (no edge)
Window 2: 0.76s left | Up @ $0.99  | SKIP (no edge)
```

**Key finding:** At T-1 second, the winning side was already at $0.99 — no edge left. This validated the need for Koda's multi-tier approach starting at T-3 seconds, where we can catch edge at $0.96-0.97 before other bots close the gap.

---

## Logging & Data Collection

The bot now produces three log streams:

### 1. `logs/ticks.json` — Tick-Level Evaluations (PRIMARY DATA)
Every WS tick inside the T-3 to T-0 trigger window gets logged:
```json
{
  "timestamp": "2026-02-13T12:00:02.150Z",
  "market": "Bitcoin Up or Down - Feb 13, 7:00AM-7:05AM ET",
  "seconds_remaining": 2.513,
  "tier_evaluated": "T1",
  "winning_side": "Up",
  "winning_bid": 0.92,
  "best_ask": 0.96,
  "ask_size": 10.5,
  "spread": 0.04,
  "edge": 0.04,
  "skip_reason": "winner_unstable (held 45ms)",
  "fired": false
}
```

### 2. `logs/trades.json` — Trade/Skip Entries
Fired orders and dry runs with tier info:
```json
{
  "timestamp": "...",
  "market": "...",
  "action": "DRY_RUN",
  "side": "Up",
  "price": 0.97,
  "shares": 1.03,
  "total_cost": 1.00,
  "expected_profit": 0.025,
  "fill_status": "DRY_RUN",
  "tier": "T2"
}
```

### 3. Hourly Console Summary
```
Daily P&L | trades=5 | cost=$5.00 | profit=$0.1250
Tier Summary | ticks=342 | fires=5 | markets=48 | T1=2/89 T2=3/145 T3=0/108
```

### Daily Tier Summary (API)
`get_daily_tier_summary()` returns per-tier breakdowns with skip reason counts:
```json
{
  "T1": {"ticks": 89, "fires": 2, "skips": {"winner_low": 45, "spread": 12, "winner_unstable": 30}},
  "T2": {"ticks": 145, "fires": 3, "skips": {"ask_high": 80, "stale_ws_data": 5}},
  "T3": {"ticks": 108, "fires": 0, "skips": {"edge": 90, "ask_high": 18}}
}
```

---

## Current Config

```
DRY_RUN          = True
MARKET_ASSETS    = [BTC]
POSITION_SIZE    = $1.00 (test)
Scanner          = BTC 5m only (15m + ETH/SOL/XRP ready to enable)

Tiers:
  T1: 3.0-2.0s | ask<=0.97 | winner>0.85
  T2: 2.0-1.0s | ask<=0.98 | winner>0.75
  T3: 1.0-0.3s | ask<=0.985 | winner>0.65

Safety Gates:
  MAX_SPREAD       = 0.05
  MIN_EDGE         = 0.01 (T3: 0.005)
  FEE_ESTIMATE     = 0.005
  STABILITY_MS     = 250
  STALE_WS_MS      = 500
```

---

## For Koda — What to Analyze from 24hr Dry Run

1. **ticks.json is your gold.** Every evaluation tick with bid/ask/spread/edge/skip_reason
2. Look at skip_reason distribution per tier — tells you exactly why we're not firing
3. Check if T1 fires are profitable (did the winner actually win?)
4. Are we seeing enough ticks with edge? If everything is `ask_high`, we may need to adjust `MAX_ASK` thresholds
5. Winner stability — is 250ms/2-tick too strict or too loose?
6. Spread patterns — is 0.05 the right ceiling?

## For MG — Risk Status

| Risk | Mitigation | Status |
|------|-----------|--------|
| Private key exposure | Carl enters via terminal, .env gitignored, Atlas refused to handle | Resolved |
| Accidental live trade | DRY_RUN=True default, explicit .env change required | Active |
| FOK order safety | Fill-or-Kill — no hanging orders possible | Built in |
| Hard stop at T-0.3s | Never fires in last 300ms — prevents settlement race | Built in |
| Winner stability gate | 250ms/2-tick check prevents firing on flickering winner | Built in |
| Stale data guard | Skips if no WS update in 500ms — prevents firing on old data | Built in |
| Fee protection | Edge check subtracts FEE_ESTIMATE before comparing | Built in |
| One-shot lock | One order per market window — no double-fire | Built in |

---

## Next Steps

1. **Carl:** Run `python orchestrator.py` and let it cook for 24 hours
2. **Koda:** Analyze `logs/ticks.json` — tune tier thresholds based on real data
3. **MG:** Review skip_reason distributions, confirm risk params are acceptable
4. **Atlas:** Standing by for threshold adjustments and go-live flip

---

*Three-tier system is built. 57 tests green. Safety gates armed. Ready for the 24-hour dry run.*
