"""Trading rules. Pure functions shared by the live bot and the backtester."""

from dataclasses import dataclass

from .config import RiskConfig, StrategyConfig

# A candle is [timestamp_ms, open, high, low, close, volume], as ccxt returns it.


@dataclass(frozen=True)
class Signal:
    enter: bool
    exit: bool
    atr: float


def ema(values: list[float], period: int) -> list[float]:
    k = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def _wilder(values: list[float], period: int) -> list[float]:
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + (v - out[-1]) / period)
    return out


def rsi(closes: list[float], period: int) -> list[float]:
    moves = [0.0] + [b - a for a, b in zip(closes, closes[1:])]
    gains = _wilder([max(m, 0.0) for m in moves], period)
    losses = _wilder([max(-m, 0.0) for m in moves], period)
    return [100 * g / (g + l) if g + l else 50.0 for g, l in zip(gains, losses)]


def atr(candles: list[list[float]], period: int) -> list[float]:
    ranges = [candles[0][2] - candles[0][3]]
    for prev, c in zip(candles, candles[1:]):
        ranges.append(max(c[2], prev[4]) - min(c[3], prev[4]))
    return _wilder(ranges, period)


def signals(candles: list[list[float]], cfg: StrategyConfig) -> list[Signal]:
    """One signal per closed candle, using only that candle and earlier ones."""
    if not candles:
        return []
    closes = [c[4] for c in candles]
    fast, slow = ema(closes, cfg.fast_ema), ema(closes, cfg.slow_ema)
    trend = ema(closes, cfg.trend_ema)
    strength = rsi(closes, cfg.rsi_period)
    ranges = atr(candles, cfg.atr_period)

    out = []
    was_up = True  # no entry on the first candle: we cannot see a change yet
    for i, close in enumerate(closes):
        up = fast[i] > slow[i] and close > trend[i]
        out.append(
            Signal(
                enter=up and not was_up and strength[i] < cfg.rsi_max and i >= cfg.warmup - 1,
                exit=fast[i] < slow[i],
                atr=ranges[i],
            )
        )
        was_up = up
    return out


def position_size(
    equity: float, cash: float, entry: float, stop: float, fee: float, cfg: RiskConfig
) -> float:
    """Coins to buy so a stop-out costs about risk_per_trade of equity."""
    if not 0 < stop < entry or equity <= 0 or cash <= 0:
        return 0.0
    by_risk = equity * cfg.risk_per_trade / (entry - stop)
    by_cap = equity * cfg.max_position / entry
    # The 1% margin leaves room for the price moving before the order fills.
    by_cash = cash * 0.99 / (entry * (1 + fee))
    return min(by_risk, by_cap, by_cash)
