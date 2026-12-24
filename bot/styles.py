"""The three trading styles of the MetaTrader 5 mode. Each one looks at finished candles
only and says whether the newest of them is a reason to buy or to sell short."""

from dataclasses import dataclass

from .strategy import atr, ema, rsi

BARS = 650  # enough for the 200-candle average to settle


@dataclass(frozen=True)
class Style:
    name: str
    timeframe: str  # the candles it reads
    stop_atr: float  # stop-loss distance in ATRs
    target: float  # take-profit as a multiple of the stop distance, 0 for none
    max_bars: int  # close after this many candles, 0 for no limit
    about: str


@dataclass(frozen=True)
class Setup:
    side: int  # +1 buy, -1 sell short
    stop: float  # distance from the entry price to the stop-loss
    target: float  # distance to the take-profit, 0 for none


NITRO = Style("nitro", "15m", 1.5, 2.0, 32, "fast breakouts on 15-minute candles, many trades")
MODERATE = Style("moderate", "1h", 2.5, 0.0, 0, "trend following on 1-hour candles")
SNIPER = Style("sniper", "4h", 2.0, 3.0, 0, "few trades: a pullback that ends inside a 4-hour trend")
STYLES = {s.name: s for s in (NITRO, MODERATE, SNIPER)}
WARMUP = 600
BREAKOUT = 20  # Nitro: a close beyond the highest or lowest of this many candles


def _lines(candles):
    closes = [c[4] for c in candles]
    return closes, ema(closes, 20), ema(closes, 50), ema(closes, 200)


def setup(style: Style, candles: list[list[float]]) -> Setup | None:
    """What the newest finished candle calls for, if anything."""
    if len(candles) < WARMUP:
        return None
    closes, fast, slow, trend = _lines(candles)
    size = atr(candles, 14)[-1] * style.stop_atr
    if not size > 0:
        return None
    side = 0
    if style is NITRO:
        before = candles[-1 - BREAKOUT:-1]
        if closes[-1] > max(c[2] for c in before) and closes[-1] > slow[-1]:
            side = 1
        elif closes[-1] < min(c[3] for c in before) and closes[-1] < slow[-1]:
            side = -1
    elif style is MODERATE:
        if fast[-2] <= slow[-2] and fast[-1] > slow[-1] and closes[-1] > trend[-1]:
            side = 1
        elif fast[-2] >= slow[-2] and fast[-1] < slow[-1] and closes[-1] < trend[-1]:
            side = -1
    else:
        strength = rsi(closes, 14)
        if slow[-1] > trend[-1] and closes[-1] > trend[-1] and strength[-2] < 40 <= strength[-1]:
            side = 1
        elif slow[-1] < trend[-1] and closes[-1] < trend[-1] and strength[-2] > 60 >= strength[-1]:
            side = -1
    return Setup(side, size, size * style.target) if side else None


def leave(style: Style, candles: list[list[float]], side: int, bars_held: int) -> str:
    """Why an open trade should be closed now, or an empty string. The stop-loss and the
    take-profit rest with the broker and need no help from here."""
    if style.max_bars and bars_held >= style.max_bars:
        return "time is up"
    if style is MODERATE and len(candles) >= WARMUP:
        _closes, fast, slow, _trend = _lines(candles)
        if (fast[-1] - slow[-1]) * side < 0:
            return "trend ended"
    return ""
