"""SQLite ledger. It survives restarts, crashes and power cuts."""

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY, qty REAL NOT NULL, entry REAL NOT NULL,
    cost REAL NOT NULL, stop REAL NOT NULL, stop_id TEXT, opened INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, qty REAL NOT NULL,
    entry REAL NOT NULL, exit REAL NOT NULL, pnl REAL NOT NULL,
    reason TEXT NOT NULL, opened INTEGER NOT NULL, closed INTEGER NOT NULL
);
-- An order that was sent but whose outcome is not recorded yet. While a row
-- exists the bot leaves that symbol alone, so an order is never sent twice.
CREATE TABLE IF NOT EXISTS pending (
    symbol TEXT PRIMARY KEY, note TEXT NOT NULL, created INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class Fill:
    qty: float
    gross: float  # quote currency traded, before fees
    fee: float  # in quote currency

    @property
    def price(self) -> float:
        return self.gross / self.qty


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: float
    entry: float
    cost: float
    stop: float
    stop_id: str | None
    opened: int


class Store:
    def __init__(self, path: Path | str, capital: float):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.executescript(SCHEMA)
        with self.db:
            for key in ("cash", "initial", "peak"):
                self.db.execute(
                    "INSERT OR IGNORE INTO meta VALUES (?, ?)", (key, repr(float(capital)))
                )

    def close(self) -> None:
        self.db.close()

    # meta
    def get(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def number(self, key: str) -> float:
        return float(self.get(key, "0"))

    def set(self, **values) -> None:
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO meta VALUES (?, ?)",
                [(k, str(v)) for k, v in values.items()],
            )

    def clear(self, *prefixes: str) -> None:
        """Forget every value whose name begins like this."""
        with self.db:
            self.db.executemany(
                "DELETE FROM meta WHERE substr(key, 1, length(?1)) = ?1", [(p,) for p in prefixes]
            )

    def next_nonce(self, at_least: int) -> int:
        """A request number that is higher than the last one given out, also if another
        window asks at the same moment."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            number = max(at_least, int(self.get("nonce", "0")) + 1)
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('nonce', ?)", (str(number),))
        return number

    def raise_peak(self, equity: float) -> None:
        """One statement, so that a "resume" typed at the same moment is not lost."""
        with self.db:
            self.db.execute(
                "UPDATE meta SET value = ? WHERE key = 'peak' AND CAST(value AS REAL) < ?",
                (repr(equity), equity),
            )

    def reset_capital(self, capital: float) -> None:
        """Start counting again from `capital`. Open positions count at what they cost."""
        amount = repr(float(capital))
        with self.db:
            # One step, so that a trade the running bot books at this moment is not lost.
            self.db.execute("BEGIN IMMEDIATE")
            spent = sum(p.cost for p in self.positions().values())
            values = {"initial": amount, "peak": amount, "day_start": amount, "loss_day": "",
                      "cash": repr(float(capital) - spent)}
            self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", values.items())

    # pending orders
    def pending(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT symbol, note FROM pending"))

    def set_pending(self, symbol: str, note: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO pending VALUES (?, ?, ?)", (symbol, note, _now())
            )

    def clear_pending(self, symbol: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM pending WHERE symbol = ?", (symbol,))

    # positions
    def positions(self) -> dict[str, Position]:
        rows = self.db.execute(
            "SELECT symbol, qty, entry, cost, stop, stop_id, opened FROM positions"
        )
        return {r[0]: Position(*r) for r in rows}

    def open_position(self, symbol: str, fill: Fill, stop: float) -> Position:
        cost = fill.gross + fill.fee
        pos = Position(symbol, fill.qty, fill.price, cost, stop, None, _now())
        with self.db:
            self.db.execute(
                "INSERT INTO positions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (symbol, pos.qty, pos.entry, cost, stop, None, pos.opened),
            )
            self._add_cash(-cost)
            self.db.execute("DELETE FROM pending WHERE symbol = ?", (symbol,))
        return pos

    def set_stop(self, symbol: str, stop_id: str | None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE positions SET stop_id = ? WHERE symbol = ?", (stop_id, symbol)
            )
            self.db.execute("DELETE FROM pending WHERE symbol = ?", (symbol,))

    def close_position(self, pos: Position, fill: Fill, reason: str) -> float:
        proceeds = fill.gross - fill.fee
        pnl = proceeds - pos.cost
        with self.db:
            gone = self.db.execute("DELETE FROM positions WHERE symbol = ?", (pos.symbol,))
            if not gone.rowcount:  # closed meanwhile, by "resolve" in another window
                raise LookupError(f"{pos.symbol} is no longer in the ledger")
            self.db.execute(
                "INSERT INTO trades (symbol, qty, entry, exit, pnl, reason, opened, closed)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (pos.symbol, pos.qty, pos.entry, fill.price, pnl, reason, pos.opened, _now()),
            )
            self._add_cash(proceeds)
            self.db.execute("DELETE FROM pending WHERE symbol = ?", (pos.symbol,))
        return pnl

    def _add_cash(self, amount: float) -> None:
        self.db.execute(
            "UPDATE meta SET value = ? WHERE key = 'cash'", (repr(self.number("cash") + amount),)
        )

    def trade_stats(self, since: int = 0) -> tuple[int, int, float]:
        """(trades, winners, profit) closed at or after `since`."""
        return self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(pnl > 0), 0), COALESCE(SUM(pnl), 0)"
            " FROM trades WHERE closed >= ?",
            (since,),
        ).fetchone()


def _now() -> int:
    return int(time.time())
