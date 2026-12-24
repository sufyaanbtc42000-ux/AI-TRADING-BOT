import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
LIVE_EXCHANGES = ("kraken", "binance")
TIMEFRAMES = {"15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class StrategyConfig:
    fast_ema: int
    slow_ema: int
    trend_ema: int
    rsi_period: int
    rsi_max: float
    atr_period: int
    atr_stop: float

    @property
    def warmup(self) -> int:
        """Candles needed before the slowest average has settled."""
        return self.trend_ema * 3


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade: float
    max_position: float
    daily_loss_limit: float
    max_drawdown: float


@dataclass(frozen=True)
class Costs:
    fee: float
    slippage: float


@dataclass(frozen=True)
class Config:
    mode: str
    exchange: str
    symbols: list[str]
    timeframe: str
    poll_seconds: int
    capital: float
    strategy: StrategyConfig
    risk: RiskConfig
    costs: Costs

    @property
    def quote(self) -> str:
        return self.symbols[0].split("/")[1]

    @property
    def live(self) -> bool:
        return self.mode == "live"

    @property
    def timeframe_ms(self) -> int:
        return TIMEFRAMES[self.timeframe] * 1000


def load(path: Path = ROOT / "config.toml") -> Config:
    load_dotenv(ROOT / ".env")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        cfg = Config(
            **{
                **raw,
                "strategy": StrategyConfig(**raw["strategy"]),
                "risk": RiskConfig(**raw["risk"]),
                "costs": Costs(**raw["costs"]),
            }
        )
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError) as e:
        raise ConfigError(f"Could not read {path.name}: {e}") from e
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    def need(ok: bool, message: str) -> None:
        if not ok:
            raise ConfigError(message)

    need(cfg.mode in ("paper", "live"), 'mode must be "paper" or "live"')
    need(cfg.timeframe in TIMEFRAMES, f"timeframe must be one of {', '.join(TIMEFRAMES)}")
    need(bool(cfg.symbols), "symbols is empty")
    need(
        all(s.count("/") == 1 and ":" not in s for s in cfg.symbols),
        'symbols must be spot pairs such as "BTC/USD"',
    )
    need(len(set(cfg.symbols)) == len(cfg.symbols), "symbols has duplicates")
    need(
        len({s.split("/")[1] for s in cfg.symbols}) == 1,
        "all symbols must share one quote currency",
    )
    need(cfg.capital > 0, "capital must be above 0")
    need(cfg.poll_seconds >= 10, "poll_seconds must be at least 10")

    s = cfg.strategy
    need(0 < s.fast_ema < s.slow_ema < s.trend_ema, "need fast_ema < slow_ema < trend_ema")
    need(s.rsi_period > 1 and s.atr_period > 1, "rsi_period and atr_period must be above 1")
    need(s.atr_stop > 0, "atr_stop must be above 0")

    r = cfg.risk
    need(0 < r.risk_per_trade <= 0.05, "risk_per_trade must be between 0 and 0.05")
    need(0 < r.max_position <= 1, "max_position must be between 0 and 1")
    need(0 < r.daily_loss_limit < 1, "daily_loss_limit must be between 0 and 1")
    need(0 < r.max_drawdown < 1, "max_drawdown must be between 0 and 1")
    need(0 <= cfg.costs.fee < 0.1, "fee must be a fraction, e.g. 0.004 for 0.4%")
    need(0 <= cfg.costs.slippage < 0.1, "slippage must be a fraction")

    if cfg.live:
        need(
            cfg.exchange in LIVE_EXCHANGES,
            f"live mode supports only: {', '.join(LIVE_EXCHANGES)}",
        )
        need(
            os.getenv("I_ACCEPT_LIVE_TRADING_RISK", "").strip().lower() == "yes",
            "live mode also needs I_ACCEPT_LIVE_TRADING_RISK=yes in .env",
        )
        need(
            bool(os.getenv("EXCHANGE_API_KEY") and os.getenv("EXCHANGE_API_SECRET")),
            "live mode needs EXCHANGE_API_KEY and EXCHANGE_API_SECRET in .env",
        )
