import argparse
import dataclasses
import logging
import logging.handlers
import socket
import sys
import time

import ccxt
import requests

from . import backtest, config
from .engine import Engine
from .exchange import LiveBroker, Market, PaperBroker, connect
from .store import Fill, Store
from .telegram import Telegram
from .windows import keep_running

log = logging.getLogger("bot")
LOCK_PORT = 47653
EXIT_CONFIG = 2  # start.bat does not restart after this


def setup_logging() -> None:
    folder = config.ROOT / "logs"
    folder.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.handlers.RotatingFileHandler(
                folder / "bot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
            ),
        ],
    )


def open_store(cfg: config.Config) -> Store:
    return Store(config.ROOT / "data" / f"{cfg.mode}.db", cfg.capital)


def single_instance() -> socket.socket:
    """Hold a local port so that a second copy cannot trade at the same time."""
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        raise config.ConfigError("The bot is already running in another window.") from None
    return lock


def build(cfg: config.Config) -> Engine:
    client = connect(cfg)
    store = open_store(cfg)
    broker = LiveBroker(client, cfg, store) if cfg.live else PaperBroker(cfg)
    return Engine(
        cfg, store, Market(client, cfg), broker, Telegram.from_env(f"[{cfg.mode.upper()}] ")
    )


def cmd_run(cfg: config.Config, _args) -> None:
    setup_logging()
    lock = single_instance()
    keep_running()
    engine = build(cfg)
    if not engine.telegram.configured:
        log.warning("Telegram is not set up in .env: alerts only go to this window and the log")
    try:
        # After a reboot the internet may take a while to come up.
        while True:
            try:
                engine.market.check_symbols()
                break
            except ccxt.OperationFailed as e:
                log.warning("Exchange not reachable yet, retrying in 30s: %s", e)
                time.sleep(30)
        engine.run()
    except KeyboardInterrupt:
        engine.telegram.send("Bot stopped by you")
    except ValueError as e:
        raise config.ConfigError(str(e)) from e
    except Exception as e:
        log.exception("Bot crashed")
        engine.telegram.send(f"Bot crashed: {type(e).__name__}: {str(e)[:300]}")
        raise
    finally:
        lock.close()


def cmd_check(cfg: config.Config, _args) -> None:
    ok = True

    def step(name: str, action) -> None:
        nonlocal ok
        try:
            print(f"  OK    {name}: {action()}")
        except Exception as e:
            ok = False
            detail = type(e).__name__ if isinstance(e, requests.RequestException) else e
            print(f"  FAIL  {name}: {detail}")

    client = connect(cfg)
    market = Market(client, cfg)

    def symbol_check(symbol: str) -> str:
        market.check_symbols()
        price = market.price(symbol)
        count = len(market.candles(symbol, cfg.strategy.warmup))
        if count < cfg.strategy.warmup:
            raise ValueError(f"only {count} of {cfg.strategy.warmup} candles available")
        if not market.round_qty(symbol, cfg.capital * cfg.risk.max_position / price, price):
            raise ValueError("capital is too small for this exchange's minimum order")
        return f"price {price:,.6g}, {count} candles"

    def telegram_check() -> str:
        telegram = Telegram.from_env()
        if not telegram.configured:
            raise ValueError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing in .env")
        reply = telegram.call(
            "sendMessage", chat_id=telegram.chat_id, text="Test message from your trading bot"
        )
        if not reply.get("ok"):
            raise ValueError(reply.get("description"))
        return "test message sent"

    def balance_check() -> str:
        free = float(client.fetch_balance().get(cfg.quote, {}).get("free") or 0)
        if free < cfg.capital:
            raise ValueError(f"{free:.2f} {cfg.quote} free, but capital is {cfg.capital:.2f}")
        return f"{free:.2f} {cfg.quote} free"

    print(f"Mode: {cfg.mode}, exchange: {cfg.exchange}")
    for symbol in cfg.symbols:
        step(symbol, lambda: symbol_check(symbol))
    step("Telegram", telegram_check)
    if cfg.live:
        step("API key", balance_check)
    sys.exit(0 if ok else 1)


def cmd_status(cfg: config.Config, _args) -> None:
    engine = build(cfg)
    for symbol in engine.store.positions():
        try:
            engine.prices[symbol] = engine.market.price(symbol)
        except ccxt.BaseError:
            print(f"(no current price for {symbol}, using its entry price)")
    print(f"Mode: {cfg.mode}\n{engine.summary()}")


def cmd_pause(cfg: config.Config, _args) -> None:
    open_store(cfg).set(halted="paused by you")
    print("New buys are off. Open positions are still managed.")


def cmd_resume(cfg: config.Config, _args) -> None:
    # Peak restarts at the next equity reading, or the drawdown halt would return.
    open_store(cfg).set(halted="", peak="0.0")
    print("New buys are on again.")


def cmd_resolve(cfg: config.Config, args) -> None:
    store = open_store(cfg)
    note = store.pending().get(args.symbol)
    if not note:
        print(f"{args.symbol} is not frozen.")
        return
    print(f"Frozen because: {note}")
    pos = store.positions().get(args.symbol)
    if pos and args.sold_at:
        gross = pos.qty * args.sold_at
        pnl = store.close_position(
            pos, Fill(pos.qty, gross, gross * cfg.costs.fee), "resolved by hand"
        )
        print(f"Recorded as sold: {pnl:+.2f} {cfg.quote}")
    elif pos and args.still_held:
        store.set_stop(args.symbol, None)
        print("Kept. The bot will place a new stop-loss within a minute.")
    elif pos:
        print(
            f"The ledger holds {pos.qty:.8g} {args.symbol}. Cancel any open {args.symbol} sell or\n"
            "stop order on the exchange, then run this again with one of:\n"
            "  --sold-at PRICE   the coins were sold\n"
            "  --still-held      the coins are still in your account"
        )
    elif args.not_held:
        store.clear_pending(args.symbol)
        print("Unfrozen.")
    else:
        print(
            "The ledger holds none. If the buy did go through, sell those coins on the exchange\n"
            "yourself. Then run this again with --not-held"
        )


def cmd_backtest(cfg: config.Config, args) -> None:
    client = connect(dataclasses.replace(cfg, mode="paper"), args.exchange)
    market = Market(client, cfg)
    count = args.days * 86_400_000 // cfg.timeframe_ms + cfg.strategy.warmup
    print(f"{client.id}, {cfg.timeframe}, each pair tested on its own with {cfg.capital:.0f}\n")
    for symbol in args.symbols or cfg.symbols:
        candles = market.candles(symbol, count)
        if len(candles) <= cfg.strategy.warmup + 1:
            print(f"{symbol}: not enough history ({len(candles)} candles)")
            continue
        if len(candles) < count * 0.95:
            print(
                f"Note: {client.id} returned {len(candles)} of {count} candles. "
                "Kraken only serves the latest 720; try --exchange bitstamp."
            )
        print(backtest.report(symbol, candles, cfg) + "\n")
    print("Past results do not predict future results.")


def cmd_telegram_id(_cfg: config.Config, _args) -> None:
    telegram = Telegram.from_env()
    if not telegram.token:
        raise config.ConfigError("Put TELEGRAM_BOT_TOKEN in .env first.")
    chats = telegram.chats()
    for chat_id, name in chats:
        print(f"TELEGRAM_CHAT_ID={chat_id}   ({name})")
    if not chats:
        print("No messages yet. Send your bot any message in Telegram, then run this again.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bot")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, text: str):
        sub = commands.add_parser(name, help=text)
        sub.set_defaults(func=func)
        return sub

    add("run", cmd_run, "start trading")
    add("check", cmd_check, "test the exchange, API key and Telegram")
    add("status", cmd_status, "show equity and open positions")
    add("pause", cmd_pause, "stop opening new trades")
    add("resume", cmd_resume, "allow new trades again")
    add("telegram-id", cmd_telegram_id, "find your Telegram chat id")
    sub = add("resolve", cmd_resolve, "unfreeze a symbol after checking the exchange")
    sub.add_argument("symbol")
    choice = sub.add_mutually_exclusive_group()
    choice.add_argument("--sold-at", type=float, metavar="PRICE")
    choice.add_argument("--still-held", action="store_true")
    choice.add_argument("--not-held", action="store_true")
    sub = add("backtest", cmd_backtest, "test the strategy on past prices")
    sub.add_argument("--days", type=int, default=730)
    sub.add_argument("--exchange", help="where to get history, e.g. bitstamp")
    sub.add_argument("--symbols", nargs="+", metavar="PAIR", help="e.g. BTC/USD ETH/USD")

    args = parser.parse_args()
    try:
        args.func(config.load(), args)
    except config.ConfigError as e:
        print(f"Error: {e}")
        sys.exit(EXIT_CONFIG)
    except requests.RequestException as e:
        print(f"Error: Telegram is unreachable ({type(e).__name__})")
        sys.exit(1)
    except (ccxt.BaseError, ValueError) as e:
        print(f"Error: {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
