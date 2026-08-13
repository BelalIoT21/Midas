"""
mt4/tuned_params.py — live, per-symbol ORB parameters (entry buffer + exit
trail), mutable at runtime and persisted to disk.

Both the live trader (mt4/scalp_trader.py) and the backtest engine
(backtest_orb.py) read a symbol's buffer/checkpoint_pct/breakeven_pct/
pullback_frac from here instead of a flat constant shared across all 3
symbols. mt4/auto_tuner.py is the only writer — it runs daily, walk-forward
validates candidate values against real OANDA history, and calls update()
only when a candidate beats the current live values on data it wasn't
fitted on. See mt4/auto_tuner.py for the search + validation.

config.py's ORB_BUFFER_BY_SYMBOL and scalp_trader.py's CHECKPOINT_PCT /
BREAKEVEN_PCT / PULLBACK_FRAC are the ORIGINAL defaults — used only to seed
this store the first time a symbol is looked up with no saved state yet.
After that, data/tuned_params.json is the source of truth for what's
actually trading.
"""
import json
import logging
import threading

logger = logging.getLogger(__name__)

_PATH = None   # resolved lazily — config.DATA_DIR isn't needed until first use
_lock = threading.RLock()
_state: dict | None = None

# Preserves the original checkpoint-2/3 giveback ratios (1.60/0.80=2.0,
# 2.66/0.80=3.325) so a tuned pullback_frac scales the same way the manual
# 2026-08-10 PULLBACK_FRAC change did — see scalp_trader.py's PULLBACK_FRAC
# comment for why the ratio (not the absolute step values) is what matters.
PULLBACK_STEP_RATIOS = {2: 2.0, 3: 3.325}


def _path():
    global _PATH
    if _PATH is None:
        from config import DATA_DIR
        _PATH = DATA_DIR / "tuned_params.json"
    return _PATH


def _defaults_for(symbol: str) -> dict:
    from config import ORB_BUFFER_BY_SYMBOL, ORB_BUFFER_POINTS
    from mt4.scalp_trader import CHECKPOINT_PCT, BREAKEVEN_PCT, PULLBACK_FRAC
    return {
        "buffer":         ORB_BUFFER_BY_SYMBOL.get(symbol, ORB_BUFFER_POINTS),
        "checkpoint_pct": CHECKPOINT_PCT,
        "breakeven_pct":  BREAKEVEN_PCT,
        "pullback_frac":  PULLBACK_FRAC,
    }


def _load() -> dict:
    global _state
    if _state is not None:
        return _state
    path = _path()
    on_disk = {}
    if path.exists():
        try:
            with open(path) as f:
                on_disk = json.load(f)
        except Exception as e:
            logger.warning(f"[tuned_params] failed to read {path}: {e!r}, falling back to defaults")
    _state = on_disk
    return _state


def _save() -> None:
    with open(_path(), "w") as f:
        json.dump(_state, f, indent=2)


def get(symbol: str) -> dict:
    """Current live params for a symbol. Seeds + persists the built-in
    defaults on first lookup for a symbol with no saved state."""
    with _lock:
        state = _load()
        if symbol not in state:
            state[symbol] = _defaults_for(symbol)
            _save()
        return dict(state[symbol])


def update(symbol: str, **changes) -> dict:
    """Apply changes to a symbol's live params and persist. Only call after
    walk-forward validation (mt4/auto_tuner.py) — this takes effect on the
    NEXT trade for that symbol, no restart needed."""
    with _lock:
        cur = get(symbol)
        cur.update(changes)
        _state[symbol] = cur
        _save()
        logger.info(f"[tuned_params] {symbol} updated: {changes}")
        return dict(cur)


def all_params() -> dict:
    with _lock:
        state = _load()
        return {sym: get(sym) for sym in set(state) | {"XAU/USD", "NAS100", "US30"}}
