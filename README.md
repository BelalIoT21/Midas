# Midas — Opening Range Breakout Auto-Trader

Automated trading bot for OANDA. Trades once a day at the NYSE cash open (9:30 AM ET) with a trailing
stop-loss and no take-profit.

## Strategy

**Opening Range Breakout (ORB)**

1. Reference candle is the one before the bell's own candle (9:28:00-9:28:59 ET, not 9:29:00-9:29:59)
   — it closes a full 30s+ ahead of 9:30, so brackets are sized and resting at OANDA before the
   open instead of being decided in a race against the opening burst
2. Places a **buy-stop** above that candle's high and a **sell-stop** below its low, on NAS100 +
   US30 simultaneously, offset by each symbol's own buffer (auto-tuned daily, not a flat value —
   see [Live Auto-Tuning](#live-auto-tuning))
3. Whichever side triggers first **cancels the other** — at most one trade per symbol per day
4. Initial SL = **the opposite side of the opening range** (classic ORB stop placement)
5. **No take-profit** — exits are checkpoint-trail only:
   - Move SL to **breakeven** once price reaches `BREAKEVEN_PCT` of initial risk — set above
     the first checkpoint so a trade clears checkpoint 1 before the safety net can trigger,
     instead of snapping to flat on the first post-fill tick and giving winners no room to
     develop
   - Beyond that, SL locks to the last-passed **`CHECKPOINT_PCT`×R checkpoint**, moved only
     once price gives back part of a checkpoint's distance from peak. That giveback fraction
     widens the further a trade has run, so proven trends get real room instead of every
     winner being clipped at the same tiny pullback
   - Breakeven/checkpoint SL levels include a live spread buffer so hitting them actually
     realizes the profit they claim instead of losing it to the round-trip spread
   - A hard £-denominated ceiling caps how much unrealized profit can slip away from peak
     regardless of position size
6. Any bracket still unfilled after 15 minutes is cancelled (also backed by a GTD expiry on
   the order itself, in case the bot process dies mid-window) — no re-entries, nothing outside
   the open window
7. Up to 2 trades a day (one per symbol), all at the same fixed time

## Symbols

| Symbol | Status |
|--------|--------|
| NAS100 | Live |
| US30 | Live |
| XAU/USD | **Paused** (2026-09-14) — consistent net loser across every backtest window tested; re-add once a walk-forward run clears the same gate NAS100/US30 pass |

## Live Auto-Tuning

`mt4/auto_tuner.py` runs daily (22:15 UTC), walk-forward validating each symbol's entry buffer
and exit-trail parameters (`buffer`, `checkpoint_pct`, `pullback_frac`) against real OANDA
history — fits on a rolling window, only applies a candidate if it also holds up on data it
wasn't fitted on. Live values are per-symbol, persisted in `data/tuned_params.json`, and read
by both the live trader and `backtest_orb.py` (so a backtest reflects whatever's actually
trading, not stale constants). `BREAKEVEN_PCT`/`CHECKPOINT_PCT`/`PULLBACK_FRAC` in
`mt4/scalp_trader.py` and `ORB_BUFFER_BY_SYMBOL` in `config.py` are just the seed defaults for
a symbol's first run, not what's live once the tuner has adjusted it.

## Backtest

Buffer size, SL distance, and the checkpoint-trail parameters have all been swept against a
year+ of S5-resolution data over the project's history — see git log / inline comments in
`mt4/scalp_trader.py` and `backtest_orb.py` for the numbers behind each tuned value. Because
buffers are now auto-tuned per symbol and change over time, there's no single fixed "backtest
result" to quote here — run the command below for current numbers against live parameters.

Run: `python backtest_orb.py --start 2025-07-06 --end 2026-09-15 --s5 --breakdown`

A prior-day trend/bias filter (only arm the side agreeing with yesterday's daily candle
direction) was tried 2026-09-14 and reverted 2026-09-15 after one live day: a single close-
vs-open reading proved too noisy a signal to gate out an entire side (see git log). The
filter's backtest code is still in `backtest_orb.py`, opt-in via `--trend-filter` (default
off, matching live), in case a stronger-signal version is worth testing later.

## Setup

### Environment Variables

```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
OANDA_API_KEY=your_oanda_api_key
OANDA_ACCOUNT_ID=your_account_id

# Optional
OANDA_PRACTICE=true        # true = practice account, false = live
ORB_RISK_PCT=0.03          # 3% risk per trade, flat across symbols
ORB_BUFFER_POINTS=3.0      # fallback stop offset for a symbol with no per-symbol buffer set
ORB_BUFFER_XAU=4.0         # per-symbol seed buffer (see config.py's ORB_BUFFER_BY_SYMBOL) —
ORB_BUFFER_NAS=9.0         # only used to seed mt4/tuned_params.py the first time; the
ORB_BUFFER_US30=37.0       # auto-tuner owns these values after that
ORB_WINDOW_MINUTES=15      # cancel unfilled brackets after this long
```

### Run

```bash
python main.py
```

### Backtest

```bash
# Full year, S5-resolution fills (matches live placement latency)
python backtest_orb.py --start 2025-07-06 --end 2026-09-15 --s5

# Last 30 days
python backtest_orb.py --days 30 --s5

# Custom range, with weekday/symbol breakdown
python backtest_orb.py --start 2026-06-01 --end 2026-06-30 --s5 --breakdown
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

Per-symbol `buffer`/`checkpoint_pct`/`breakeven_pct`/`pullback_frac` are auto-tuned daily and
live in `data/tuned_params.json` (see [Live Auto-Tuning](#live-auto-tuning)) — the values below
are the seed defaults a symbol falls back to before it has any tuned state.

| Parameter | Value | Effect |
|-----------|-------|--------|
| `ORB_RISK_PCT` | 0.03 | 3% risk per trade, flat across symbols |
| `ORB_WINDOW_MINUTES` | 15 | Cancel unfilled brackets after this long |
| `ORB_BUFFER_BY_SYMBOL` | XAU 4.0 / NAS100 9.0 / US30 37.0 | Seed stop offset from the opening candle's wick, per symbol |
| `BREAKEVEN_PCT` | 0.25 | Move SL to entry after 25% of risk gained (above CHECKPOINT_PCT, so checkpoint 1 gets a chance first) |
| `CHECKPOINT_PCT` | 0.25 | Lock SL to the last-passed 0.25R checkpoint |
| `PULLBACK_FRAC` | 0.80 | Trail trigger at checkpoint 1: giveback fraction of one checkpoint from peak |
| `PULLBACK_FRAC_STEPS` | `{2: 1.60, 3: 2.66}` | Giveback fraction from checkpoint 2 onward — widens as a trade proves itself |
| `MAX_PULLBACK_GBP` | 100.0 | Hard ceiling on unrealized £ profit allowed to slip away from peak, regardless of position size |

## Risk Warning

Trading involves significant risk. Past backtest results do not guarantee future performance.
