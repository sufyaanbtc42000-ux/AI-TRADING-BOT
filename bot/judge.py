"""Two sides argue about every trade before it is taken. The bull lists what speaks for it,
the bear what speaks against it, and the points decide: take it, ask the owner, or leave it.

They argue from evidence only: how this style did in the backtest on the broker's own
candles, how it did when it traded against the longer trend, and how its real trades have
gone. Nothing here can make a trade that the style's rules did not call for."""

from dataclasses import dataclass, field

MIN_TRADES = 30  # fewer in the backtest say too little to judge by
MIN_LIVE = 10  # real trades before they count
CLEAR = 0.05  # an average result per trade, in R, that is not just luck around zero
TOO_MUCH = 10.0  # R lost in all: enough to hold a style back, however few or many trades it took
NEVER = -9  # points that nothing the bull can say makes up for


@dataclass(frozen=True)
class Record:
    trades: int = 0
    wins: int = 0
    total: float = 0.0  # in R
    late: float = 0.0  # of which in the later half of the time tested
    worst: float = 0.0  # the deepest fall from a high, in R

    @property
    def verdict(self) -> str:
        if self.total <= -TOO_MUCH:
            return "loses"
        if self.trades < MIN_TRADES:
            return "unknown"
        average = self.total / self.trades
        return "works" if average >= CLEAR else "loses" if average <= -CLEAR else "unclear"

    def text(self) -> str:
        return f"{self.trades} trades, {self.wins} won, {self.total:+.1f}R, worst run {self.worst:.1f}R"


@dataclass(frozen=True)
class Lesson:
    """What the backtest showed for one style in one place: a symbol, or the biggest movers."""

    all: Record
    against: Record  # only its trades against the longer trend
    trail: Record  # the same style with a trailing stop

    @property
    def trail_helps(self) -> bool:
        a, b = self.all, self.trail
        return (min(a.trades, b.trades) >= MIN_TRADES and b.total > max(a.total, 0) and b.late > a.late
                and b.worst >= a.worst)

    @property
    def grade(self) -> str:
        found = self.all.verdict
        if found == "unclear" and self.all.total <= 0:
            return "weak"
        return "unclear" if found == "works" and self.all.late <= 0 else found  # it has stopped working


@dataclass
class Debate:
    bull: list[str] = field(default_factory=list)
    bear: list[str] = field(default_factory=list)
    points: int = 0

    def say(self, points: int, text: str) -> None:
        (self.bull if points > 0 else self.bear).append(text)
        self.points += points

    @property
    def ruling(self) -> str:
        return "take" if self.points >= 0 else "ask" if self.points == -1 else "leave"

    def text(self) -> str:
        sides = [("Bull", self.bull), ("Bear", self.bear)]
        return "\n".join(f"{who}: {'; '.join(says)}" for who, says in sides if says)


def debate(lesson: Lesson | None, place: str, side: int, trend: int,
           live: tuple[int, int, float] | None) -> Debate:
    """`trend` is the longer trend (+1, -1, 0 unknown). `live` is the style's own record on
    this account: trades, wins, profit. What is not known never speaks for a trade."""
    d = Debate()
    if lesson is None:
        d.say(-1, f"not tested on {place} at your broker's prices yet")
    else:
        a = lesson.all
        if lesson.grade == "works":
            d.say(2, f"made money in the backtest on {place} ({a.text()})")
        elif lesson.grade == "loses":
            d.say(NEVER, f"lost money in the backtest on {place} ({a.text()})")
        elif lesson.grade == "weak":
            d.say(-2, f"lost a little in the backtest on {place} ({a.text()})")
        elif lesson.grade == "unclear":
            d.say(0, f"showed no clear profit in the backtest on {place} ({a.text()})")
        else:
            d.say(0, f"only {a.trades} backtest trades on {place}, too few to judge by")
        if trend == side:
            d.say(1, "goes with the longer trend")
        elif trend == -side:
            b = lesson.against
            if b.verdict == "works":
                d.say(1, f"goes against the longer trend, which has paid there ({b.total:+.1f}R)")
            elif b.verdict == "loses":
                d.say(NEVER, f"goes against the longer trend, which has lost money there ({b.total:+.1f}R)")
            else:
                d.say(-1, "goes against the longer trend")
        else:
            d.say(-1, "the longer trend is not known")
    if live and live[0] >= MIN_LIVE:
        trades, wins, profit = live
        text = f"this style's own trades: {trades}, {wins} won, {profit:+,.2f}"
        if profit <= 0:
            d.say(-1, text)
        elif lesson and lesson.grade not in ("weak", "loses"):
            d.say(1, text)
        else:  # a few good trades do not stand in for a good backtest
            d.bull.append(text)
    return d
