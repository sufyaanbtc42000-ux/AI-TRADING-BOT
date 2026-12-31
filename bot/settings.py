"""What the owner can change from Telegram while the bot runs. Each value starts as
config.toml has it. A change is kept in the bot's own records and counts until it is taken
back, or until MetaTrader is signed in to another account: what was chosen for one account
is not carried over to the next."""

from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class Setting:
    name: str
    title: str
    about: str
    kind: str  # "lots", "share", "times" or "switch"
    low: float
    high: float
    choices: tuple[float, ...]
    riskier: bool = True  # a higher value can lose more money
    zero: str = ""  # what 0 means, for lots


SETTINGS = {s.name: s for s in (
    Setting("gold_lots", "Gold lots",
            "Gold is then traded with this size instead of a share of the account. 0.10 lots are 10 ounces: "
            "every dollar the price moves is 10 dollars. The size is cut whenever it would lose more than one "
            "trade may. It counts in full for a style where the backtest on your broker's prices shows that the "
            "style made money on gold. The others trade what their share of the account gives, or the broker's "
            "smallest size, and never more than this. With /off judge it counts for every style.",
            "lots", 0.0, 10.0, (0.0, 0.01, 0.05, 0.10, 0.15),
            zero="sized by risk"),
    Setting("gold_lots_strong", "Gold lots for a strong case",
            "The size for gold when the case is strong: the style made money in the backtest and trades with "
            "the longer trend. It only counts while a size for gold is set.", "lots", 0.0, 10.0,
            (0.0, 0.10, 0.15, 0.20), zero="the same"),
    Setting("size", "Size of every trade",
            "Each style risks a share of the account on a trade, as config.toml says. This multiplies that "
            "share: with x3 every trade is three times as big, and wins and loses three times as fast. A "
            "trade is still cut to what one trade may lose, and the limit for all open trades still counts. "
            "A size chosen for gold stays the most a gold trade can be: this only changes a gold trade of a "
            "style that trades less than that size, by its share.", "times", 0.1, 10.0, (1.0, 2.0, 3.0, 5.0)),
    Setting("max_trade_risk", "Most one trade may lose",
            "No single trade may lose more than this share of the account at its stop-loss. A bigger size is "
            "cut to fit.", "share", 0.005, 0.20, (0.02, 0.05, 0.10)),
    Setting("max_open_risk", "Most all open trades may lose",
            "No new trade is opened while the open ones could together lose more than this share of the account.",
            "share", 0.01, 0.50, (0.06, 0.10, 0.15, 0.25)),
    Setting("daily_loss_limit", "Stop for the day after losing",
            "Once the account is down by this share since the day began (00:00 UTC), no new trade is opened "
            "that day.", "share", 0.01, 0.50, (0.03, 0.06, 0.10)),
    Setting("max_drawdown", "Stop altogether after falling",
            "Once the account is this far below its highest value, no new trade is opened until you send /resume.",
            "share", 0.05, 0.90, (0.15, 0.25, 0.40)),
    Setting("trail_always", "Trailing stop on every trade",
            "The stop-loss of every open trade then moves by itself, each time the bot looks at the price: once "
            "a trade is ahead by three quarters of its first stop distance, the stop goes to the entry price, and "
            "once it is ahead by the whole distance, the stop keeps a quarter of the best profit so far. Off: only "
            "where the backtest on your broker's prices says that this pays, and then only when a candle "
            "finishes. For a trade that is open already, it counts what the price does from then on. Not for "
            "swing, which is meant to hold a trade through pullbacks.",
            "switch", 0.0, 1.0, (0.0, 1.0), riskier=False),
    Setting("trail_tight", "Tighter trailing stop",
            "A stop-loss that follows the price then starts sooner: once a trade is ahead by four tenths of its "
            "first stop distance, the stop keeps a quarter of the best profit so far. On past prices that ended "
            "many trades early that went on to win, and cost the slower styles most of what they made. The "
            "backtest on your broker's prices does not try it.",
            "switch", 0.0, 1.0, (0.0, 1.0), riskier=False),
)}

# What "aggressive" means here: gold in the sizes asked for, every other trade three times its
# share, and limits that leave room for them.
AGGRESSIVE = {"gold_lots": 0.10, "gold_lots_strong": 0.15, "size": 3.0, "max_trade_risk": 0.05,
              "max_open_risk": 0.15, "daily_loss_limit": 0.10, "max_drawdown": 0.30, "trail_always": 1.0}


class Settings:
    def __init__(self, store, sections):
        """`sections` gives the parts of config.toml to look a setting up in, when asked."""
        self.store, self.sections = store, sections
        self.supposed: dict[str, float] = {}

    @contextmanager
    def suppose(self, values: dict[str, float]):
        """Read the settings as if these values were set, to see what they would come to.
        Nothing is kept."""
        before, self.supposed = self.supposed, {**self.supposed, **values}
        try:
            yield
        finally:
            self.supposed = before

    def default(self, name: str) -> float:
        """What config.toml says."""
        return float(next(getattr(part, name) for part in self.sections() if hasattr(part, name)))

    def get(self, name: str) -> float:
        if name in self.supposed:
            return self.supposed[name]
        kept = self.store.get(f"set:{name}")
        try:
            value = float(kept) if kept else None
        except ValueError:
            value = None
        s = SETTINGS[name]
        if value is None or not s.low <= value <= s.high:  # also what is not a number at all
            return self.default(name)
        return value

    def on(self, name: str) -> bool:
        return self.get(name) >= 0.5

    def set(self, name: str, value: float) -> None:
        """Keep a value. One equal to config.toml's is not kept at all."""
        self.store.set(**{f"set:{name}": "" if value == self.default(name) else repr(float(value))})

    def changed(self) -> dict[str, float]:
        """What differs from config.toml."""
        return {name: self.get(name) for name in SETTINGS if self.get(name) != self.default(name)}

    def reset(self) -> dict[str, float]:
        """Back to config.toml. Returns what was changed."""
        before = self.changed()
        self.store.clear("set:")
        return before

    def read(self, name: str, text: str) -> float:
        """A value as the owner typed it: 0.1, 10%, x3, on, off. ValueError says what is wrong."""
        s, word = SETTINGS[name], text.strip().lower().replace(",", ".")
        if s.kind == "switch":
            if word in ("on", "yes", "1", "true"):
                return 1.0
            if word in ("off", "no", "0", "false"):
                return 0.0
            raise ValueError("send on or off")
        if "%" in word and s.kind != "share":
            unit = "a number of times, such as x3" if s.kind == "times" else "a number of lots, such as 0.10"
            raise ValueError(f"it is {unit}, and no share of the account")
        if s.kind == "times":
            word = word.strip("x\u00d7 ")
        try:
            number = float("" if "_" in word else word.rstrip("%"))
        except ValueError:
            raise ValueError(f'"{text}" is not a number') from None
        # A share may be typed as 5%, as 5 or as 0.05.
        value = number / 100 if s.kind == "share" and (word.endswith("%") or number >= 1) else number
        least = 0.01 if s.kind == "lots" else s.low
        if s.kind == "lots" and value == 0:
            return 0.0
        if not least <= value <= s.high:
            raise ValueError(f"it must be between {self.show(name, least)} and {self.show(name, s.high)}")
        return value

    def show(self, name: str, value: float | None = None) -> str:
        s = SETTINGS[name]
        value = self.get(name) if value is None else value
        if s.kind == "switch":
            return "on" if value >= 0.5 else "off"
        if s.kind == "lots":
            return f"{value:.2f}" if value else s.zero
        if s.kind == "times":
            return f"x{value:g}"
        return f"{value * 100:g}%"
