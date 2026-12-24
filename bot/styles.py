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
    doubt: str = ""  # the one rule this setup breaks, if it is only nearly right


NITRO = Style("nitro", "15m", 1.5, 2.0, 32, "fast breakouts on 15-minute candles, many trades")
MODERATE = Style("moderate", "1h", 2.5, 0.0, 0, "trend following on 1-hour candles")
SNIPER = Style("sniper", "4h", 2.0, 3.0, 0, "few trades: a pullback that ends inside a 4-hour trend")
STYLES = {s.name: s for s in (NITRO, MODERATE, SNIPER)}
WARMUP = 600
BREAKOUT = 20  # Nitro: a close beyond the highest or lowest of this many candles


def _lines(candles):
    closes = [c[4] for c in candles]
    return closes, ema(closes, 20), ema(closes, 50), ema(closes, 200)


NEAR = 0.5  # a trend rule missed by less than this many ATRs is "nearly right"
PULLBACK = 6  # candles looked back over to see how deep a pullback went


def setup(style: Style, candles: list[list[float]]) -> Setup | None:
    """What the newest finished candle calls for, if anything."""
    if len(candles) < WARMUP:
        return None
    closes, fast, slow, trend = _lines(candles)
    unit = atr(candles, 14)[-1]
    size = unit * style.stop_atr
    if not size > 0:
        return None
    side, doubt = 0, ""
    if style is NITRO:
        before = candles[-1 - BREAKOUT:-1]
        side = (closes[-1] > max(c[2] for c in before)) - (closes[-1] < min(c[3] for c in before))
        gap = (slow[-1] - closes[-1]) * side / unit
        if side and gap >= NEAR:
            side = 0
        elif side and gap >= 0:
            doubt = "the breakout is just on the wrong side of the 50-candle average"
    elif style is MODERATE:
        side = (fast[-2] <= slow[-2] and fast[-1] > slow[-1]) - (fast[-2] >= slow[-2] and fast[-1] < slow[-1])
        gap = (trend[-1] - closes[-1]) * side / unit
        if side and gap >= NEAR:
            side = 0
        elif side and gap >= 0:
            doubt = "the price is just on the wrong side of the 200-candle average"
    else:
        strength = rsi(closes, 14)
        up = slow[-1] > trend[-1] and closes[-1] > trend[-1]
        down = slow[-1] < trend[-1] and closes[-1] < trend[-1]
        # A pullback that ends is clean from below 40 (above 60 in a downtrend), and
        # only shallow from below 45 (above 55).
        if up and strength[-2] < 40 <= strength[-1]:
            side = 1
        elif down and strength[-2] > 60 >= strength[-1]:
            side = -1
        elif up and 40 <= (low := min(strength[-1 - PULLBACK:-1])) and strength[-2] < 45 <= strength[-1]:
            side, doubt = 1, f"the pullback was shallow (RSI only fell to {low:.0f})"
        elif down and 60 >= (high := max(strength[-1 - PULLBACK:-1])) and strength[-2] > 55 >= strength[-1]:
            side, doubt = -1, f"the pullback was shallow (RSI only rose to {high:.0f})"
    return Setup(side, size, size * style.target, doubt) if side else None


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
