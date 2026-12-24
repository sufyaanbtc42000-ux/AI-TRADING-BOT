"""Replay the strategy over past candles, with fees and slippage."""

from dataclasses import dataclass

from .config import Config
from .strategy import position_size, signals


@dataclass
class Result:
    final: float
    max_drawdown: float
    trades: list[float]  # profit of each trade, in quote currency
    buy_hold: float  # return over the same period


def run(candles: list[list[float]], cfg: Config) -> Result:
    sigs = signals(candles, cfg.strategy)
    start = cfg.strategy.warmup
    fee, slip = cfg.costs.fee, cfg.costs.slippage
    cash = peak = cfg.capital
    qty = cost = stop = 0.0
    drawdown = 0.0
    trades: list[float] = []

    def sell(price: float) -> None:
        nonlocal cash, qty
        proceeds = qty * price * (1 - slip) * (1 - fee)
        cash += proceeds
        trades.append(proceeds - cost)
        qty = 0.0

    for i in range(start, len(candles)):
        _, open_, _, low, close, _ = candles[i][:6]
        # Act at the open on the signal from the candle that just closed.
        signal = sigs[i - 1]
        if qty and signal.exit:
            sell(open_)
        elif not qty and signal.enter:
            stop = open_ - cfg.strategy.atr_stop * signal.atr
            qty = position_size(cash, cash, open_, stop, fee, cfg.risk)
            cost = qty * open_ * (1 + slip) * (1 + fee)
            cash -= cost
        if qty and low <= stop:
            sell(min(open_, stop))  # a gap below the stop fills at the open
        equity = cash + qty * close
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)

    if qty:
        sell(candles[-1][4])
    return Result(cash, drawdown, trades, candles[-1][4] / candles[start][1] - 1)


def report(symbol: str, candles: list[list[float]], cfg: Config) -> str:
    r = run(candles, cfg)
    wins = [t for t in r.trades if t > 0]
    losses = -sum(t for t in r.trades if t <= 0)
    days = (candles[-1][0] - candles[cfg.strategy.warmup][0]) / 86_400_000
    rows = [
        ("Period", f"{days:.0f} days"),
        ("Strategy return", f"{(r.final / cfg.capital - 1) * 100:+.2f}%"),
        ("Buy and hold (100% invested)", f"{r.buy_hold * 100:+.2f}%"),
        ("Max drawdown", f"{r.max_drawdown * 100:.2f}%"),
        ("Trades", f"{len(r.trades)}"),
        ("Win rate", f"{len(wins) / len(r.trades) * 100:.0f}%" if r.trades else "-"),
        ("Profit factor", f"{sum(wins) / losses:.2f}" if losses else "-"),
    ]
    return "\n".join([symbol, *(f"  {name:<30}{value:>12}" for name, value in rows)])
