# Midas — OANDA Auto-Trader

Automated trading bot for OANDA, driven from Telegram. Pick the strategy with
`MIDAS_STRATEGY`:

| Value | Strategy | Status |
|---|---|---|
| `trend` (default) | Monthly trend-following portfolio | Backtested 1972-2026, practice-only by default |
| `nowick` | No-wick candle forex scalper | Backtested **negative**, kept for reference |

The old 9:30 ORB index strategy (`mt4/scalp_trader.py`, `backtest_orb.py`) is retired.

## Trend Portfolio (default)

Once a month, for each market: if it's up over the last 12 months, hold it;
if not, get out (USD/JPY can also go short). Each market is sized to the same
volatility (10%/yr, split across the markets), total exposure capped at 3×
NAV. No stops or targets: the trend is the exit.

Markets (`TREND_INSTRUMENTS`): S&P 500, Nasdaq 100, Gold, US 10Y T-Note
(long or flat), USD/JPY (long or short).

**Backtest** (`python backtest_longhistory.py`, 54 years of free public data,
textbook settings, monthly):

| | Sharpe | Worst drop | Worst year | 2008 |
|---|---|---|---|---|
| This basket, trend | 1.29 | 17% | -11% | +13% |
| Same markets, always long | 1.11 | 23% | -17% | -4% |
| 12-market trend (FX, commodities too) | 0.65 | 29% | -16% | +25% |
| S&P 500 alone | 0.90 | 41% | -32% | -39% |

Caveats: the basket was chosen after seeing results; trend following has been
weak since 2010 outside crash years; OANDA overnight financing isn't modelled.
Small accounts may be below OANDA's minimum size for the indices, which the
bot reports rather than skipping silently.

Refuses live accounts unless `TREND_ALLOW_LIVE=true`.

```env
MIDAS_STRATEGY=trend
TREND_INSTRUMENTS=SPX500_USD:long,NAS100_USD:long,XAU_USD:long,USB10Y_USD:long,USD_JPY:both
TREND_TARGET_VOL=0.10
TREND_REBALANCE=monthly      # or weekly
TREND_MAX_LEVERAGE=3.0
TREND_ALLOW_LIVE=false
```

Telegram: `/trade` `/stop` `/status` `/signals` (trends, no orders)
`/rebalance` (now) `/trades` `/strategy` `/account`.

# No-Wick Candle strategy (`MIDAS_STRATEGY=nowick`)

## Strategy

**No-wick candles**: a bullish candle that closed with no bottom wick, or a
bearish one with no top wick. Price only moved one way after the open, leaving
an imbalance it tends to come back to.

1. Every 15 minutes, for each pair, check the candle that just closed on
   **1H → 30m → 15m** (higher timeframe wins).
2. **Trend filter** (bodies only, every small pivot): internal trend = the most
   recent break of structure on that timeframe; external trend = the 4H.
   Aligned → 1 BOS is enough. Against the 4H → needs 2 BOS in a row.
3. **Entry**: limit order on the flat side of the candle. If it sits in the
   lower half of the current leg (Gann box on closes), enter one Gann level
   earlier (pre-entry). Must be tapped within **9 candles** or OANDA expires it.
4. **SL** beyond the last swing (structure) + 1 pip. **TP 1:1**, pulled in to
   unbroken opposing structure if 1:1 would have to break through it.
5. **Management** (`NOWICK_MANAGE`): opposite no-wick closes while in profit →
   SL to breakeven; while in drawdown → TP to breakeven (`both`, default, as
   taught). `sl_only` / `none` also available.
6. **Skips**: conflicting no-wicks, late trends (>4 BOS), SL under 9 or over
   30 pips, NY open (08:00-10:00 ET), late NY and first 3h of Asia (15:00-22:00
   ET), red-folder news ±1h (ForexFactory feed, fails open), Friday after 16:00
   ET (open trades are closed before the weekend).
7. **Risk**: 1% per trade, max 3 open, one per pair. Done for the day after 3
   losses or 6 wins (single-account version of the 3-account rotation rule).

Signal logic lives in `signals/nowick.py` and is shared by the live trader and
the backtester, so both make identical decisions on the same candles.

## Pairs

EUR/USD, GBP/USD, USD/JPY, AUD/USD, GBP/JPY, AUD/JPY (override with
`NOWICK_SYMBOLS`). No gold, per the strategy.

## Backtest

```bash
python backtest_nowick.py --days 365                        # pulls OANDA history
python backtest_nowick.py --cache-only --start 2024-03-01   # cached parquet only
python backtest_nowick.py --sweep                           # parameter sweep
```

Fills/exits are replayed on 5m bars, conservatively (SL wins a bar that touches
both, no TP on the fill bar) with typical OANDA spread charged per trade.

**Results so far (Nov 2026, EUR/USD + GBP/USD only, the pairs with cached data):**

| Window | Trades | TP / SL / BE | Net | PF |
|---|---|---|---|---|
| Mar 2024 – Jun 2025 | 468 | 168 / 107 / 186 | -2.7R | 0.98 |
| Jul 2025 – May 2026 | 365 | 137 / 121 / 97 | -32.9R | 0.78 |

None of the 72 parameter combinations tested was profitable on the
Jul 2025 – May 2026 window. Re-run on all six pairs with fresh OANDA data
before trusting it with real money.

## Telegram Commands

| Command | Description |
|---------|-------------|
| `/trade` | Start the no-wick auto-trader |
| `/stop` | Stop (pending orders cancelled, open trades keep SL/TP) |
| `/status` | Pending setups, open trades, today's W/L, session |
| `/news` | Red-folder news blocking trades in the next 48h |
| `/trades` | Last 10 trades with R |
| `/stats` | Win rate, P&L and total R |
| `/account` | OANDA balance |
| `/strategy` | The rules, with live settings |
| `/connect` / `/disconnect` | Link / unlink OANDA |

## Setup

```env
TELEGRAM_BOT_TOKEN=...
OANDA_API_KEY=...
OANDA_ACCOUNT_ID=...
OANDA_PRACTICE=true

# Optional
NOWICK_SYMBOLS=EUR/USD,GBP/USD,USD/JPY,AUD/USD,GBP/JPY,AUD/JPY
NOWICK_RISK_PCT=0.01
NOWICK_MAX_OPEN=3
NOWICK_DAILY_MAX_LOSSES=3
NOWICK_DAILY_MAX_WINS=6
NOWICK_NEWS_FILTER=true
NOWICK_MANAGE=both          # both | sl_only | none
```

```bash
python main.py
python -m pytest tests/test_nowick_signal.py
```

## Risk Warning

Trading involves significant risk. Past backtest results do not guarantee future performance.

## Claude analyst (trade ideas on Telegram)

Claude reads the OANDA charts every hour and sends trade ideas to Telegram with
**✅ Approve / ❌ Skip** buttons. Nothing is placed unless you tap Approve.

It uses the method from the [day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill)
pack (MIT), vendored in `.claude/skills/trader-*`. The pack is built for US stocks
on Yahoo/Alpaca, so the bot feeds Claude the method from the SKILL.md files and does
the OANDA side itself:

| skill | in Midas |
| --- | --- |
| trader-scanner / entry / exit | Claude reads 4H/1H/15m bars + ATR/EMA/RSI and proposes entry, stop, target (`claude_ai/analyst.py`) |
| trader-risk | `engine.check_idea`: stop on the right side, ≥ CLAUDE_MIN_RR, survives the spread, not a trend-portfolio market; max open, max per day, daily loss limit |
| trader-budget | `engine.size_units`: units that lose CLAUDE_RISK_PCT of NAV at the stop |
| trader-timemachine | `claude_ai/sim.py`: 5,000 replays from the instrument's own 5-minute bars + every past start in the sample; ideas that lose on both are dropped |
| trader-broker | Approve button → market order with SL/TP attached; practice-only unless CLAUDE_ALLOW_LIVE=true |

Commands: `/claude` (scan now), `/ask …`, `/ideas`, `/claudeauto on|off`.
When a Claude trade closes, the bot reports the P&L.

Setup on Railway: add `ANTHROPIC_API_KEY` under Variables. Optional: `CLAUDE_MODEL`,
`CLAUDE_INSTRUMENTS`, `CLAUDE_SCAN_MINUTES`, `CLAUDE_RISK_PCT` (see `.env.example`).
Default markets avoid the trend portfolio's instruments because OANDA nets positions.

Opening the repo in Claude Code also gives you the 11 skills as `/trader-scanner`, etc.
