import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ── Paths ──────────────────────────────────────────────────────────────────────
DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).parent / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

# ── Telegram ───────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID")

# ── TwelveData (fallback data source) ─────────────────────────────────────────
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "")

# ── OANDA ─────────────────────────────────────────────────────────────────────
OANDA_API_KEY    = os.getenv("OANDA_API_KEY", "")
OANDA_ACCOUNT_ID = os.getenv("OANDA_ACCOUNT_ID", "")
OANDA_PRACTICE   = os.getenv("OANDA_PRACTICE", "true").lower() == "true"

# ── Risk management ───────────────────────────────────────────────────────────
# Small accounts never grow into the _LOT_CAPS ceilings that throttle larger
# accounts back down, so they stay at the full risk% the whole time — see
# mt4/scalp_trader.py::_lot_size. That's the mechanism behind the $102k
# account's much lower drawdown at the same risk% (it self-throttles once
# balance grows; £500 never does within a 16-week window).
# 16-week backtest with the current confirmation-gated entries (956 trades,
# 68.9% WR) at flat 5% risk: £500 -> 58.8% max DD / +824.5% return,
# $102,783 -> 34.3% max DD / +565.0% return.
# Lowered 5% -> 3% 2026-07-03: at a growing/large balance, 5% risk turned a
# single stop-out into a multi-thousand-pound loss (e.g. -£2,261 on one XAU
# trade). Same 4-month backtest at 3% risk: 12.7%->18.6% max DD, same 77.9%
# WR/2.51 PF (win rate is risk-independent — only $ drawdown scales).
RISK_PCT             = float(os.getenv("RISK_PCT",             "0.03"))  # 3% per trade
DAILY_LOSS_LIMIT_PCT = float(os.getenv("DAILY_LOSS_LIMIT_PCT", "0.10"))  # stop at 10% daily drawdown

# Per-symbol risk % override — NAS100 stop-outs cost far more in £ than gold's
# for the same R multiple (tighter stop relative to price swings faster), so
# it runs at a smaller risk% than the RISK_PCT default. Falls back to
# RISK_PCT for any symbol not listed here.
RISK_PCT_BY_SYMBOL = {
    "XAU/USD": float(os.getenv("RISK_PCT_XAU",    "0.02")),  # 2% per trade
    "NAS100":  float(os.getenv("RISK_PCT_NAS100", "0.01")),  # 1% per trade
}

# ── Which strategy Midas runs: "claude" (default, Claude ideas only), "trend" or "nowick" ──
MIDAS_STRATEGY = os.getenv("MIDAS_STRATEGY", "claude").lower()

# ── Trend-following portfolio (mt4/trend_trader.py, backtest_longhistory.py) ─────
# instrument:mode — "long" = long or flat, "both" = long or short
TREND_INSTRUMENTS = [
    (x.split(":")[0].strip(), (x.split(":")[1] if ":" in x else "long").strip())
    for x in os.getenv(
        "TREND_INSTRUMENTS",
        "SPX500_USD:long,NAS100_USD:long,XAU_USD:long,USB10Y_USD:long,USD_JPY:both",
    ).split(",") if x.strip()
]
TREND_TARGET_VOL    = float(os.getenv("TREND_TARGET_VOL", "0.10"))   # per market, before /N
TREND_LOOKBACK_DAYS = int(os.getenv("TREND_LOOKBACK_DAYS", "252"))   # 12-month momentum
TREND_VOL_DAYS      = int(os.getenv("TREND_VOL_DAYS", "60"))
TREND_REBALANCE     = os.getenv("TREND_REBALANCE", "monthly")        # monthly | weekly
TREND_MAX_LEVERAGE  = float(os.getenv("TREND_MAX_LEVERAGE", "3.0"))   # total exposure cap × NAV
TREND_MIN_CHANGE    = float(os.getenv("TREND_MIN_CHANGE", "0.20"))    # don't trade <20% position changes
TREND_ALLOW_LIVE    = os.getenv("TREND_ALLOW_LIVE", "false").lower() == "true"

# ── No-Wick Candle strategy (MIDAS_STRATEGY=nowick; backtested negative, see README) ───────────────────
# See signals/nowick.py for the rules and backtest_nowick.py to re-test them.
NOWICK_SYMBOLS = [s.strip() for s in os.getenv(
    "NOWICK_SYMBOLS", "EUR/USD,GBP/USD,USD/JPY,AUD/USD,GBP/JPY,AUD/JPY").split(",") if s.strip()]
NOWICK_RISK_PCT          = float(os.getenv("NOWICK_RISK_PCT", "0.01"))   # 1% of balance per trade
NOWICK_MAX_OPEN          = int(os.getenv("NOWICK_MAX_OPEN", "3"))        # max simultaneous trades
NOWICK_DAILY_MAX_LOSSES  = int(os.getenv("NOWICK_DAILY_MAX_LOSSES", "3"))  # rotation rule: worst day = 3 losses
NOWICK_DAILY_MAX_WINS    = int(os.getenv("NOWICK_DAILY_MAX_WINS", "6"))    # rotation rule: best day = 6 wins
NOWICK_NEWS_FILTER       = os.getenv("NOWICK_NEWS_FILTER", "true").lower() == "true"
NOWICK_MANAGE            = os.getenv("NOWICK_MANAGE", "both")   # none | sl_only | both (see signals/nowick.py)

# ── Opening Range Breakout (ORB) — RETIRED 2026-11, kept for reference only ───────────────────────────────────────────────
# Replaces the old all-day continuous scalper (2026-07-07): trades only once a
# day, right at the NYSE cash open (9:30 AM ET / auto-adjusts for DST), on
# XAU/USD + NAS100 + US30. Buy-stop above / sell-stop below the opening 1-min
# candle's wick; whichever side triggers first cancels the other. No TP —
# same checkpoint-trail exit as before. Flat risk% across all 3 symbols here
# (unlike RISK_PCT_BY_SYMBOL above) since this strategy sizes off the opening
# range itself, not a fixed per-symbol tuning.
# ORB_BUFFER_POINTS back to 3.0 (2026-07-15): the 2026-07-07 sweep that
# justified 1.0 (1.0pt=+793R vs 3.0pt=+632R) ran on mid-price bar fills with
# no spread — but live stops trigger on bid/ask, and the open blows the
# spread out to several points, so a 1pt buffer can fire on spread noise
# with no real breakout behind it. 3.0 keeps the stops outside typical
# open-spread territory. Validate with `backtest_orb.py --s5` (5-second
# fills, models the ~30s-early resting brackets).
# NOTE: the backtest assumes fills at the exact stop price — live orders
# cross the spread on fill, so live results will trail the backtest slightly
# (the spread charge in backtest_orb.py's SPREAD_COST approximates this).
ORB_RISK_PCT        = float(os.getenv("ORB_RISK_PCT",        "0.03"))  # 3% per trade, all symbols
ORB_BUFFER_POINTS   = float(os.getenv("ORB_BUFFER_POINTS",   "3.0"))   # fallback stop offset for symbols not in the map below
# Flat points meant wildly different things per market: 3.0pts on US30
# (~44,000) is a rounding error, on XAU (~2,400, 2-3pt opening candles) it's
# most of the range. Per-symbol offsets, each sized to sit outside that
# symbol's typical open spread (validated 2026-07-15 on the S5 backtest with
# per-trade spread cost charged — see backtest_orb.py SPREAD_COST).
# Widened sharply 2026-08-01: the 2026-07-29 halving above was tuned against
# a backtest that couldn't see real pre-open price action at all (the S5
# fetch window started exactly at the open, so pre-open fills were silently
# absent from every past sweep — see backtest_orb.py history). Once fixed to
# actually fetch the pre-open window, live-matching data showed the opposite
# of what that sweep found: at the old tight buffers, 60-90%+ of fills were
# happening in the last 20-90s *before* 9:30:00 on ordinary pre-open drift,
# not the real breakout — and those pre-open fills won far less often
# (35-50% WR) than fills that happened after the actual open (50-80% WR).
# A buffer sweep against the corrected backtest (85 trading days,
# 2026-04-02 to 2026-07-31, real spread charged) confirms: widening the
# buffer until pre-open drift can no longer reach it before the bell pushes
# WR/PF up across all 3 symbols. Combined 3-symbol result at these values:
# 42.0%->60.5% WR, PF 1.09->1.73, +15.98R->+64.52R, max DD 66.3%->22.1%
# (XAU/USD alone was a net LOSER at the old buffer: -17.04R -> +9.16R here).
# Tradeoff: XAU/USD's fill rate drops to ~93% (buffer is wide enough that the
# range sometimes isn't covered within ORB_WINDOW_MINUTES) — an honest cost
# of the wider stop, already reflected in the numbers above.
# Re-swept 2026-08-03 after a rough XAU/NAS live session (NAS100 whipsawed:
# filled and stopped out within the same minute, £-543, "faked out"). First
# pass re-swept against backtest_orb.py's existing 1-min-only exit sim and
# looked clean for a small XAU widen — but that sim only walks 1-min bars
# STARTING AFTER the fill's own candle (`df_1m[df_1m.index > fill_ts]`), so
# it is structurally blind to exactly this failure mode (a same-minute
# stop-out never gets scored). Rebuilt the exit walk to run on S5 bars
# (same data already fetched for fill detection) for as long as S5 coverage
# exists post-fill, falling back to 1-min bars only once it runs out — see
# scratchpad buffer_sweep_s5exit.py. Under the corrected sim the picture
# changed substantially:
#   - NAS100: current 12.0 sits in a flat/~breakeven dead zone (NetR ~0-8
#     across 10-20 in the 120-day sweep); 6.0 backtests clearly better
#     (NetR +21.58, WR 66.3%, PF 2.00). But inspecting the actual 2026-08-03
#     minute candles showed the live loss wasn't gradual pre-open drift —
#     the entire open (13:30 UTC) printed ONE 1-min candle spanning high
#     28,322.70 / low 28,244.00, so both the buy (28,320.4) and sell
#     (28,274.6) triggers sat inside a single 60s bar. The buy side only
#     cleared its trigger by 2.3 points before the 78-point crash — i.e. a
#     buffer of ~15-16 (not much wider than 12) would have kept that whipsaw
#     entry from firing at all today, leaving only the correct sell. Went
#     with 16.0: backtest-neutral in the 120-day sweep (that whole 10-20
#     range is a wash either way) but specifically closes the failure mode
#     that actually happened, per direct inspection rather than the sweep's
#     aggregate. 6.0 remains the backtest-optimal value if this doesn't
#     hold up over more live sessions.
#   - XAU/USD: corrected numbers were erratic at 1pt resolution (6.0->+7.98,
#     7.0->-4.46, 8.0->+18.88 — a single point flipping sign is a small-
#     sample artifact on ~55-69 trades, not a real signal). Reverted the
#     8-01 same-day 6.0->7.0 change; left at the pre-existing 6.0. (Today's
#     candles showed a tighter buffer would've caught more of a clean trend
#     day here too, but the 120-day sweep says tight buffers are net losers
#     overall — not chasing one good trend day into that.)
#   - US30: corrected sweep hinted 35.0 > current 25.0 (+7.14 vs +5.01) but
#     the signal is weaker and US30 had no live issue, so left unchanged.
# Re-run a sweep with the S5-resolution exit sim (not the plain 1-min one)
# before changing these again off a single day's result.
# Re-tuned 2026-08-10: the "S5-resolution exit sim" note above was aspirational
# — backtest_orb.py's exit walk was still 1-min-only (`_simulate_exit` only
# ever received `df_1m[df_1m.index > fill_ts]`), so it was structurally blind
# to any reversal inside the fill's own 1-min candle, exactly what happened
# live on 2026-08-03 and again 2026-08-10 (NAS100 both times: filled, then
# stopped out within the same minute). Fixed the exit walk to actually walk
# S5 bars through the rest of the entry window before falling back to 1-min
# (verified against the live log: backtest now reproduces the 08-10 NAS100
# stoploss instead of scoring it a checkpoint win). Every buffer/trail number
# tuned before this date was fit against the blind sim and is unreliable.
# Re-swept on the corrected engine, full year (2025-08-10 to 2026-08-09,
# 720 trades): current buffers -> NetR +38.96R, MaxDD 44.6%, XAU/USD a net
# LOSER (-3.51R). Per-symbol sweep + joint coordinate-descent refinement
# (buffers re-checked together with the new PULLBACK_FRAC, see
# mt4/scalp_trader.py) converged on XAU 10.0 / NAS100 7.0 / US30 35.0 ->
# NetR +151.69R, MaxDD 21.5%, NetR/DD 0.87->7.04, every symbol individually
# improved (XAU -3.51R->+25.80R, NAS100 +13.88R->+58.98R, US30
# +28.59R->+66.92R). WR drops 69%->60% (more small losses, materially bigger
# wins) — expect it to feel choppier day-to-day despite the better
# risk-adjusted return. Re-verify against live results before tuning further.
# XAU 10.0->4.0 / NAS100 7.0->9.0 2026-08-12, US30 35.0->40.0->37.0 2026-08-13
# (user calls, not backtested per user request).
# 2026-08-13: these values stopped being what actually trades — they're now
# only the seed defaults mt4/tuned_params.py falls back to the first time a
# symbol has no saved state (data/tuned_params.json). The live trader and
# mt4/auto_tuner.py's daily walk-forward search both read/write that file,
# not this dict — changing a number here has no effect on a symbol that's
# already been seeded. See mt4/auto_tuner.py.
ORB_BUFFER_BY_SYMBOL = {
    "XAU/USD": float(os.getenv("ORB_BUFFER_XAU",  "4.0")),
    "NAS100":  float(os.getenv("ORB_BUFFER_NAS",  "9.0")),
    "US30":    float(os.getenv("ORB_BUFFER_US30", "37.0")),
}
ORB_WINDOW_MINUTES  = int(os.getenv("ORB_WINDOW_MINUTES",    "15"))   # cancel unfilled stop orders after this long
ORB_MAX_SPREAD_FRAC = float(os.getenv("ORB_MAX_SPREAD_FRAC", "0.25"))  # skip symbol if spread > this fraction of bracket width at the open
ORB_DAILY_MAX_LOSS_R = float(os.getenv("ORB_DAILY_MAX_LOSS_R", "2.0")) # cancel unfilled brackets once today's realised loss hits this many R
# Measured 2026-07-15 (S5 fills, spread charged): NFP-day opens were net
# POSITIVE (+13.4R over 20 trades, 65% WR, PF 2.67) — the 8:30 gap resolves
# into a cleaner directional drive by 9:30. Filter therefore defaults OFF;
# flip it on (or add ORB_SKIP_DATES) around specific events if wanted.
ORB_SKIP_NFP        = os.getenv("ORB_SKIP_NFP", "false").lower() == "true"
# Extra no-trade dates (comma-separated YYYY-MM-DD), e.g. CPI mornings:
ORB_SKIP_DATES      = {d.strip() for d in os.getenv("ORB_SKIP_DATES", "").split(",") if d.strip()}

# ── Claude analyst (claude_ai/) ────────────────────────────────────────────────
# Claude reads OANDA charts with the day-trader-skill method (.claude/skills/trader-*)
# and sends trade ideas to Telegram with Approve / Skip buttons. Nothing is placed
# without your tap. Practice accounts only unless CLAUDE_ALLOW_LIVE=true.
ANTHROPIC_API_KEY    = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL         = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
# Kept clear of TREND_INSTRUMENTS on purpose: OANDA nets positions per
# instrument, so a Claude trade on a trend market would distort the rebalance.
CLAUDE_INSTRUMENTS   = [s.strip() for s in os.getenv(
    "CLAUDE_INSTRUMENTS",
    "EUR_USD,GBP_USD,AUD_USD,USD_JPY,EUR_JPY,GBP_JPY,XAU_USD,XAG_USD,US30_USD,NAS100_USD"
    if MIDAS_STRATEGY == "claude" else
    "EUR_USD,GBP_USD,AUD_USD,EUR_JPY,GBP_JPY,XAG_USD,US30_USD").split(",") if s.strip()]
CLAUDE_AUTO          = os.getenv("CLAUDE_AUTO", "true").lower() == "true"   # scheduled scans on by default
CLAUDE_SCAN_MINUTES  = int(os.getenv("CLAUDE_SCAN_MINUTES", "60"))
CLAUDE_RISK_PCT      = float(os.getenv("CLAUDE_RISK_PCT", "0.005"))   # 0.5% of NAV lost if the stop hits
CLAUDE_MIN_RR        = float(os.getenv("CLAUDE_MIN_RR", "1.5"))       # reward:risk floor
CLAUDE_MAX_OPEN      = int(os.getenv("CLAUDE_MAX_OPEN", "3"))         # open Claude trades at once
CLAUDE_MAX_PER_DAY   = int(os.getenv("CLAUDE_MAX_PER_DAY", "4"))      # approved trades per UTC day
CLAUDE_DAILY_LOSS_PCT = float(os.getenv("CLAUDE_DAILY_LOSS_PCT", "0.02"))  # stop proposing after -2% realised today
CLAUDE_IDEA_TTL_MIN  = int(os.getenv("CLAUDE_IDEA_TTL_MIN", "30"))    # Approve button expires after this
CLAUDE_SIM_HOURS     = int(os.getenv("CLAUDE_SIM_HOURS", "24"))       # Time Machine horizon
# Drop ideas whose Time Machine replays AND history both show negative expectancy
CLAUDE_BLOCK_NEGATIVE = os.getenv("CLAUDE_BLOCK_NEGATIVE", "true").lower() == "true"
# Cost control: Claude is only called when Python spots something worth a look
# (breakout / near the 20-bar range edge / stretched RSI), and only in these UTC hours.
CLAUDE_SESSION_UTC   = os.getenv("CLAUDE_SESSION_UTC", "7-20")       # London open → NY afternoon
CLAUDE_PRICE_IN      = float(os.getenv("CLAUDE_PRICE_IN", "2"))       # $ per million input tokens
CLAUDE_PRICE_OUT     = float(os.getenv("CLAUDE_PRICE_OUT", "10"))     # $ per million output tokens
# Auto-trade default for chats that never touched the switch (the button still overrides)
CLAUDE_AUTO_APPROVE  = os.getenv("CLAUDE_AUTO_APPROVE", "true").lower() == "true"
CLAUDE_ALLOW_LIVE    = os.getenv("CLAUDE_ALLOW_LIVE", "false").lower() == "true"
