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

# ── Opening Range Breakout (ORB) ───────────────────────────────────────────────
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
ORB_BUFFER_BY_SYMBOL = {
    "XAU/USD": float(os.getenv("ORB_BUFFER_XAU",  "6.0")),
    "NAS100":  float(os.getenv("ORB_BUFFER_NAS",  "12.0")),
    "US30":    float(os.getenv("ORB_BUFFER_US30", "25.0")),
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
