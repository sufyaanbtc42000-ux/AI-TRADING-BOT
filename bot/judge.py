"""Two sides argue about every trade before it is taken. The bull lists what speaks for it,
the bear what speaks against it, and the points decide: take it, ask the owner, or leave it.

They argue from evidence only: how this style did on this symbol in the backtest on the
broker's own candles, how it did when it traded against the longer trend, and how its real
trades have gone. Nothing here can make a trade that the style's rules did not call for."""

from dataclasses import dataclass, field

from .mt5test import Record

MIN_LIVE = 10  # real trades before they count
GOOD = 0.05  # an average result per trade, in R, that is more than luck around zero


@dataclass(frozen=True)
class Lesson:
    """What the backtest showed for one style on one symbol."""

    all: Record
    against: Record  # only its trades against the longer trend
    trail: Record  # the same style with a trailing stop

    @property
    def trail_helps(self) -> bool:
        a, b = self.all, self.trail
        return a.enough and b.enough and b.total > max(a.total, 0) and b.late > a.late and b.worst >= a.worst

    @property
    def grade(self) -> str:
        a = self.all
        if not a.enough:
            return "unknown"
        if a.total <= 0:
            return "loses"
        return "works" if a.total >= GOOD * a.trades and a.late > 0 else "unproven"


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


def debate(lesson: Lesson | None, side: int, trend: int, live: tuple[int, int, float] | None) -> Debate:
    """`trend` is the longer trend (+1, -1, 0 unknown). `live` is the style's own record on
    this account: trades, wins, profit."""
    d = Debate()
    if lesson:
        a = lesson.all
        if lesson.grade == "works":
            d.say(2, f"made money in the backtest here ({a.text()})")
        elif lesson.grade == "loses":
            d.say(-3, f"lost money in the backtest here ({a.text()})")
        elif lesson.grade == "unproven":
            d.say(0, f"about break-even in the backtest here ({a.text()})")
        else:
            d.say(0, f"only {a.trades} backtest trades here, too few to judge by")
        if trend == side:
            d.say(1, "goes with the longer trend")
        elif trend == -side:
            b = lesson.against
            if not b.enough:
                d.say(-1, "goes against the longer trend")
            elif b.total > 0:
                d.say(1, f"goes against the longer trend, which has paid here ({b.total:+.1f}R)")
            else:
                d.say(-3, f"goes against the longer trend, which has lost money here ({b.total:+.1f}R)")
    if live and live[0] >= MIN_LIVE:
        trades, wins, profit = live
        d.say(1 if profit > 0 else -1, f"this style's own trades: {trades}, {wins} won, {profit:+,.2f}")
    return d
