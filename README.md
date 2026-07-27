# Midas — Opening Range Breakout Auto-Trader

Automated trading bot for OANDA. Trades once a day at the NYSE cash open (9:30 AM ET) with a trailing
stop-loss and no take-profit.

## Strategy

**Opening Range Breakout (ORB)**

1. Reference candle is the one before the bell's own candle (9:28:00-9:28:59 ET, not 9:29:00-9:29:59)
   — it closes a full 30s+ ahead of 9:30, so brackets are sized and resting at OANDA before the
   open instead of being decided in a race against the opening burst
2. Places a **buy-stop 1.0 point above** that candle's high and a **sell-stop 1.0 point below** its
   low, on XAU/USD + NAS100 + US30 simultaneously
3. Whichever side triggers first **cancels the other** — at most one trade per symbol per day
4. Initial SL = **the opposite side of the opening range** (classic ORB stop placement)
5. **No take-profit** — exits are checkpoint-trail only:
   - Move SL to **breakeven at 25%** of initial risk gained — deliberately set above the first
     checkpoint (15%) so a trade clears checkpoint 1 before the safety net can trigger, instead
     of snapping to flat on the first post-fill tick and giving winners no room to develop
   - Beyond that, SL locks to the last-passed **0.15R checkpoint**, moved only once price
     gives back part of a checkpoint's distance from peak. That giveback fraction widens the
     further a trade has run (0.30 at checkpoint 1, 0.60 at checkpoint 2, 1.00 from checkpoint 3
     on) so proven trends get real room instead of every winner being clipped at the same
     tiny pullback
   - Breakeven/checkpoint SL levels include a live spread buffer so hitting them actually
     realizes the profit they claim instead of losing it to the round-trip spread
6. Any bracket still unfilled after 15 minutes is cancelled (also backed by a GTD expiry on
   the order itself, in case the bot process dies mid-window) — no re-entries, nothing outside
   the open window
7. Up to 3 trades a day, all at the same fixed time

## Symbols

| Symbol | 1-Year WR | Net R |
|--------|-----------|-------|
| XAU/USD | 63% | +101.1R |
| NAS100 | 53% | +342.7R |
| US30 | 62% | +349.6R |

## Backtest Results (1 year, 2025-07-06 to 2026-07-06)

- **Trades**: 771 (257 per symbol) — 100% of possible daily brackets filled
- **Win rate**: ~60%
- **Profit factor**: 3.68
- **Net R**: +793.4R
- **Max drawdown**: 7.1R

Every loss (100%) is a fast reversal that never reaches breakeven — avg hold time on a
losing trade is ~1.3 minutes, a stop-hunt spike through the buffer followed by an immediate
reverse across the whole opening range. This is priced into the edge (PF 3.68), not a bug.

Buffer size and SL distance were both swept against a year of 1-min data before settling on
1.0 point: net R rises monotonically as the buffer shrinks (3.0pt → 2.0pt → 1.5pt → 1.0pt →
0.5pt = 632R → 696R → 745R → 793R → 857R), confirmed to hold after charging round-trip spread
per trade. Didn't go all the way to 0.5 — that's inside typical live spread/slippage on a fast
opening spike, which a bar-data backtest can't model.

Run: `python backtest_orb.py --start 2025-07-06 --end 2026-07-06`

## Setup

### Environment Variables

```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
OANDA_API_KEY=your_oanda_api_key
OANDA_ACCOUNT_ID=your_account_id

# Optional
OANDA_PRACTICE=true        # true = practice account, false = live
ORB_RISK_PCT=0.03          # 3% risk per trade, flat across all 3 symbols
ORB_BUFFER_POINTS=1.0      # stop offset from the opening candle's wick
ORB_WINDOW_MINUTES=15      # cancel unfilled brackets after this long
```

### Run

```bash
python main.py
```

### Backtest

```bash
# Full year
python backtest_orb.py --start 2025-07-06 --end 2026-07-06

# Last 30 days
python backtest_orb.py --days 30

# Custom range
python backtest_orb.py --start 2026-06-01 --end 2026-06-30
```

## Telegram Commands

| Command | Description |
|---------|-------------|
| `/trade` | Start ORB auto-trader |
| `/fireorb` | Manually fire test ORB stop orders (3% off market, auto-expire in 15m) |
| `/stop` | Stop auto-trader |
| `/status` | Current status and open trades |
| `/trades` | Last 10 trades (ORB-era only, Jul 8 2026+) |
| `/stats` | Win rate and total P&L (ORB-era only, Jul 8 2026+) |
| `/account` | OANDA balance and account info |
| `/strategy` | How the ORB strategy works |
| `/connect` | Link your OANDA account |
| `/disconnect` | Unlink OANDA account |
| `/help` | Show all commands |

## OANDA Rollover Resilience

OANDA briefly returns `401 Unauthorized` around its daily account rollover (~5pm New York time),
even with a valid, non-expiring API token. `fetch_balance` and `fetch_all_open_trades` retry with
backoff over ~2 minutes before treating it as a genuine auth failure — this absorbed a real
incident where the rollover blip silently killed a full trading day. If a balance fetch still
fails at market open after retries, the bot sends a one-time alert instead of retrying silently.

## Key Parameters

| Parameter | Value | Effect |
|-----------|-------|--------|
| `ORB_BUFFER_POINTS` | 1.0 | Stop offset from the opening candle's wick |
| `ORB_RISK_PCT` | 0.03 | 3% risk per trade, flat across all 3 symbols |
| `ORB_WINDOW_MINUTES` | 15 | Cancel unfilled brackets after this long |
| `BREAKEVEN_PCT` | 0.25 | Move SL to entry after 25% of risk gained (above CHECKPOINT_PCT, so checkpoint 1 gets a chance first) |
| `CHECKPOINT_PCT` | 0.15 | Lock SL to the last-passed 0.15R checkpoint |
| `PULLBACK_FRAC` | 0.30 | Trail trigger at checkpoint 1: giveback fraction of one checkpoint from peak |
| `PULLBACK_FRAC_STEPS` | `{2: 0.60, 3: 1.00}` | Giveback fraction from checkpoint 2 onward — widens as a trade proves itself |

## Risk Warning

Trading involves significant risk. Past backtest results do not guarantee future performance.
