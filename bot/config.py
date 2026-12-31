import dataclasses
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
class Mt5Config:
    """The MetaTrader 5 mode: "python -m bot mt5"."""

    gold: str
    crypto: list[str]
    movers: int
    poll_seconds: int
    risk_nitro: float
    risk_moderate: float
    risk_sniper: float
    risk_ema: float
    risk_swing: float
    size: float
    max_open_risk: float
    max_trade_risk: float
    gold_lots: float
    gold_lots_strong: float
    trail_always: bool
    trail_tight: bool
    demo_preset: str
    news_minutes: int
    max_spread: float
    cooldown_losses: int
    cooldown_hours: int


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
    mt5: Mt5Config

    @property
    def quote(self) -> str:
        return self.symbols[0].split("/")[1]

    @property
    def live(self) -> bool:
        return self.mode == "live"

    @property
    def timeframe_ms(self) -> int:
        return TIMEFRAMES[self.timeframe] * 1000


def _read(path: Path) -> dict:
    # Some versions of Notepad put an invisible mark at the start: utf-8-sig skips it.
    return tomllib.loads(path.read_text(encoding="utf-8-sig"))


def load(path: Path | None = None) -> Config:
    """Settings from config.toml. Anything it leaves out comes from config.default.toml."""
    path = path or ROOT / "config.toml"
    try:
        load_dotenv(ROOT / ".env", encoding="utf-8-sig")
    except (OSError, ValueError) as e:
        raise ConfigError(
            "Could not read .env. In Notepad, save it again with the encoding UTF-8."
        ) from e
    try:
        raw = _read(ROOT / "config.default.toml")
        if path.exists():
            for key, value in _read(path).items():
                if isinstance(value, dict) and isinstance(raw.get(key), dict):
                    raw[key] = {**raw[key], **value}
                else:
                    raw[key] = value
        cfg = Config(
            **{
                **raw,
                "strategy": StrategyConfig(**raw["strategy"]),
                "risk": RiskConfig(**raw["risk"]),
                "costs": Costs(**raw["costs"]),
                "mt5": Mt5Config(**raw["mt5"]),
            }
        )
        validate(cfg)
    except (OSError, ValueError, TypeError) as e:
        raise ConfigError(f"Could not read {path.name}: {e}") from e
    return cfg


def _check_types(section) -> None:
    for field in dataclasses.fields(section):
        value = getattr(section, field.name)
        if dataclasses.is_dataclass(value):
            _check_types(value)
        elif field.type == list[str]:
            ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif field.type is float:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif field.type is bool:
            ok = isinstance(value, bool)
        else:
            ok = isinstance(value, field.type) and not isinstance(value, bool)
        if not dataclasses.is_dataclass(value) and not ok:
            kind = {int: "a whole number", float: "a number", str: "text in quotes", bool: "true or false"}
            wanted = kind.get(field.type, "a list of pairs in quotes")
            raise ConfigError(f"{field.name} must be {wanted}, not {value!r}")


def validate(cfg: Config) -> None:
    def need(ok: bool, message: str) -> None:
        if not ok:
            raise ConfigError(message)

    _check_types(cfg)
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
    need(0 < s.rsi_max <= 100, "rsi_max must be between 0 and 100")
    need(s.atr_stop > 0, "atr_stop must be above 0")

    r = cfg.risk
    need(0 < r.risk_per_trade <= 0.05, "risk_per_trade must be between 0 and 0.05")
    need(0 < r.max_position <= 1, "max_position must be between 0 and 1")
    need(0 < r.daily_loss_limit < 1, "daily_loss_limit must be between 0 and 1")
    need(0 < r.max_drawdown < 1, "max_drawdown must be between 0 and 1")
    need(0 <= cfg.costs.fee < 0.1, "fee must be a fraction, e.g. 0.004 for 0.4%")
    need(0 <= cfg.costs.slippage < 0.1, "slippage must be a fraction")

    m = cfg.mt5
    need(bool(m.gold) and len(set(m.crypto)) == len(m.crypto), "mt5: gold is empty or crypto has duplicates")
    need(0 <= m.movers <= 10, "mt5: movers must be between 0 and 10")
    need(m.poll_seconds >= 5, "mt5: poll_seconds must be at least 5")
    for risk in (m.risk_nitro, m.risk_moderate, m.risk_sniper, m.risk_ema, m.risk_swing):
        need(0 < risk <= 0.05, "mt5: each risk must be between 0 and 0.05")
    need(0.1 <= m.size <= 10, "mt5: size must be between 0.1 and 10")
    need(0 < m.max_open_risk <= 0.5, "mt5: max_open_risk must be between 0 and 0.5")
    need(0 < m.max_trade_risk <= 0.2, "mt5: max_trade_risk must be between 0 and 0.2")
    need(0 <= m.gold_lots <= 10 and 0 <= m.gold_lots_strong <= 10, "mt5: gold_lots must be between 0 (off) and 10")
    need(m.demo_preset in ("", "aggressive"), 'mt5: demo_preset must be "aggressive" or ""')
    need(0 <= m.news_minutes <= 240, "mt5: news_minutes must be between 0 (off) and 240")
    need(0 < m.max_spread < 1, "mt5: max_spread must be between 0 and 1")
    need(0 <= m.cooldown_losses <= 100, "mt5: cooldown_losses must be between 0 (off) and 100")
    need(1 <= m.cooldown_hours <= 720, "mt5: cooldown_hours must be between 1 and 720")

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
