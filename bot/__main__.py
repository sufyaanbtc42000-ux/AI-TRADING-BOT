import argparse
import dataclasses
import errno
import faulthandler
import logging
import logging.handlers
import os
import signal
import socket
import sys
import time
from pathlib import Path

import ccxt
import requests

from . import backtest, config
from .engine import CLI, DAILY_LOSS, DRAWDOWN, SPARE_CANDLES, Engine
from .exchange import CLOCK_TOLERANCE_MS, LiveBroker, Market, PaperBroker, connect, free_balance
from .exchange import remember_nonces
from .store import Fill, Store
from .telegram import Telegram
from .windows import autostart, keep_running

log = logging.getLogger("bot")
LOCK_PORT = 47653
EXIT_CONFIG = 2  # start.bat does not restart after this
EXIT_RUNNING = 3  # for update.bat


def setup_logging() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        folder = config.ROOT / "logs"
        folder.mkdir(exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                folder / "bot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
            )
        )
    except OSError as e:  # a full disk, for example, must not keep the bot from starting
        print(f"Cannot write logs/bot.log ({e}). Messages only appear in this window.")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers
    )


def open_store(cfg: config.Config) -> Store:
    name = f"{cfg.mode}.db"
    store = Store(config.ROOT / "data" / name, cfg.capital)
    account = f"{cfg.exchange} in {cfg.quote}"
    saved = store.get("account")
    if saved and saved != account:
        raise config.ConfigError(
            f"data/{name} holds the records of {saved}, but config.toml now says {account}. "
            f"Change config.toml back, or rename data/{name} to start new records."
        )
    store.set(account=account)
    before = store.number("initial")
    if before != cfg.capital:
        store.reset_capital(cfg.capital)
        note = (
            f"Capital changed from {before:,.2f} to {cfg.capital:,.2f} {cfg.quote}. "
            "Results are counted from the new amount."
        )
        print(note)
        log.info(note)
    return store


class AlreadyRunning(config.ConfigError):
    pass


def single_instance(port: int | None = None) -> socket.socket:
    """Hold a local port so that a second copy cannot trade at the same time."""
    lock = socket.socket()
    port = port or LOCK_PORT
    try:
        lock.bind(("127.0.0.1", port))
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            raise AlreadyRunning("The bot is already running in another window.") from None
        raise config.ConfigError(f"Cannot use local port {port}: {e}") from None
    return lock


def running() -> bool:
    """Whether the bot is running right now, in any window."""
    try:
        single_instance().close()
    except AlreadyRunning:
        return True
    return False


def build(cfg: config.Config, telegram: Telegram | None = None) -> Engine:
    client = connect(cfg)
    store = open_store(cfg)
    broker = LiveBroker(client, cfg, store) if cfg.live else PaperBroker(cfg)
    return Engine(cfg, store, Market(client, cfg), broker, telegram or Telegram())


def start(cfg: config.Config, telegram: Telegram) -> Engine:
    """Keep trying until the bot can start: after a reboot the internet may be slow."""
    began = time.monotonic()
    while True:
        try:
            engine = build(cfg, telegram)
            engine.market.check_symbols()
            return engine
        except config.ConfigError:
            raise
        except Exception as e:
            log.warning("Cannot start yet, trying again in 30s: %s: %s", type(e).__name__, e)
            if not isinstance(e, ccxt.OperationFailed) or time.monotonic() - began > 300:
                telegram.send_once(
                    "start", f"Bot cannot start, still trying: {type(e).__name__}: {str(e)[:300]}"
                )
        telegram.flush()
        time.sleep(30)


def cmd_run(cfg: config.Config, _args) -> None:
    setup_logging()
    lock = single_instance()
    keep_running()
    telegram = Telegram.from_env(f"[{cfg.mode.upper()}] ")
    if not telegram.configured:
        log.warning("Telegram is not set up in .env: alerts only go to this window and the log")
    crashes = 0
    engine = None
    leaving = False

    def on_ctrl_c(*_signal) -> None:
        # In the middle of a round, an order in progress is finished first. And once the
        # goodbye is on its way, pressing again must not cut it short.
        if leaving or (engine and engine.ctrl_c()):
            return
        raise KeyboardInterrupt

    def close_ledger() -> None:
        try:
            if engine:
                engine.store.close()
        except Exception as e:  # must not end the bot: start.bat would loop
            log.warning("Could not close the ledger: %s", e)

    try:
        usual = signal.signal(signal.SIGINT, on_ctrl_c)
    except ValueError:  # only possible outside the main thread: Ctrl+C then stops at once
        usual = None
    try:
        while True:
            engine, began = None, time.monotonic()
            try:
                engine = start(cfg, telegram)
                engine.run()
            except config.ConfigError:
                raise
            except Exception as e:  # start again here, and say so, rather than die quietly
                log.exception("Unexpected error, starting again in 60 seconds")
                crashes = crashes + 1 if time.monotonic() - began < 3600 else 1
                detail = f"{type(e).__name__}: {str(e)[:300]}"
                if crashes == 1:
                    telegram.send_once(
                        "crash", f"Bot hit an unexpected error and is starting again: {detail}"
                    )
                else:
                    telegram.send_once(
                        "crashing",
                        f"Bot keeps stopping on an unexpected error ({crashes} times in a row) "
                        f"and may not be trading: {detail}",
                    )
                telegram.flush()
                time.sleep(60)
            close_ledger()
    except KeyboardInterrupt:
        leaving = True
        goodbye = "Bot stopped by you"
        try:
            # Also if it was still trying to start: the ledger knows what is held.
            engine = engine or build(cfg, telegram)
            loose = engine.unprotected()
        except Exception:
            loose = []
        if loose:
            goodbye += (
                f"\nACTION NEEDED: {', '.join(loose)} may have no stop-loss on the "
                "exchange right now. Start the bot again soon, or check your orders there."
            )
        telegram.send(goodbye)
        telegram.flush()
    finally:
        close_ledger()
        if usual:
            signal.signal(signal.SIGINT, usual)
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
    trial: dict[str, tuple[float, float]] = {}  # a typical order size and today's price

    def symbol_check(symbol: str) -> str:
        market.check_symbols()
        price = market.price(symbol)
        count = len(market.candles(symbol, cfg.strategy.warmup + SPARE_CANDLES))
        if count < cfg.strategy.warmup:
            raise ValueError(f"only {count} of {cfg.strategy.warmup} candles available")
        # A typical trade, valued at a stop-loss 10% below the price.
        qty = market.round_qty(symbol, cfg.capital * cfg.risk.max_position / price, price * 0.9)
        if not qty:
            raise ValueError("capital is too small for this exchange's minimum order")
        trial[symbol] = (qty, price)
        return f"price {price:,.6g}, {count} candles"

    def clock_check() -> str:
        error = market.clock_error()
        if error is None:
            return (
                f"not compared, because {client.id} does not tell its time. "
                "Keep automatic time on in the Windows settings."
            )
        if abs(error) > CLOCK_TOLERANCE_MS:
            raise ValueError(
                f"it is {abs(error) / 1000:.0f} seconds {'slow' if error > 0 else 'fast'}. "
                "Turn on automatic time in the Windows settings."
            )
        return "matches the exchange's clock"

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
        # Once the bot has traded, part of its money is in coins: compare with its cash.
        started = (config.ROOT / "data" / "live.db").exists()
        needed = cfg.capital
        if started:
            store = open_store(cfg)
            needed = store.number("cash")
            remember_nonces(client, store)  # as the bot does, which may be running
        free = free_balance(client, cfg.quote)
        if free < needed * 0.999:  # a few cents of rounding are no reason to fail
            raise ValueError(
                f"{free:.2f} {cfg.quote} free in the account, but the bot counts on {needed:.2f}"
            )
        return f"{free:.2f} {cfg.quote} free"

    def allowed(action) -> str:
        """Try something the key must be able to do, without changing anything."""
        try:
            action()
        except ccxt.AuthenticationError as e:  # includes "permission denied"
            raise ValueError(f"the API key may not do this: {str(e)[:200]}") from e
        except (ccxt.BadRequest, ccxt.InsufficientFunds, ccxt.InvalidOrder):
            pass  # refused for another reason, so the permission is there
        return "allowed"

    def kraken_trial_order() -> None:
        # "validate" makes Kraken check the order without placing it. As a second
        # safeguard it is priced far below the market, where it could not fill.
        symbol = next(iter(trial))
        qty, price = trial[symbol]
        low = float(client.price_to_precision(symbol, price / 2))
        order = client.create_order(symbol, "limit", "buy", qty, low, {"validate": "true"})
        if order.get("id"):  # should be impossible
            try:
                client.cancel_order(order["id"], symbol)
            except ccxt.BaseError:
                pass
            raise ValueError(
                f"Kraken placed test order {order['id']} and the bot tried to cancel it. "
                "Check your open orders on Kraken."
            )

    def binance_permissions() -> str:
        key = client.sapiGetAccountApiRestrictions()
        if not key.get("enableSpotAndMarginTrading"):
            raise ValueError('the API key may not trade. Turn on "Enable Spot & Margin Trading".')
        if key.get("enableWithdrawals"):
            raise ValueError("the API key can withdraw money. Turn that off on Binance.")
        return "can trade, cannot withdraw"

    print(f"Mode: {cfg.mode}, exchange: {cfg.exchange}")
    for symbol in cfg.symbols:
        step(symbol, lambda: symbol_check(symbol))
    step("PC clock", clock_check)
    step("Telegram", telegram_check)
    if cfg.live:
        step("API key", balance_check)
    if cfg.live and cfg.exchange == "binance":
        step("Key permissions", binance_permissions)
    elif cfg.live:
        first = cfg.symbols[0]
        step("Reading open orders", lambda: allowed(lambda: client.fetch_open_orders(first)))
        step(
            "Reading closed orders",
            lambda: allowed(lambda: client.fetch_closed_orders(first, limit=1)),
        )
        if trial:
            step("Placing orders", lambda: allowed(kraken_trial_order))
        # No order has this number. Kraken says so if the key may cancel orders at all.
        step(
            "Cancelling orders",
            lambda: allowed(lambda: client.cancel_order("OAAAAA-AAAAA-AAAAAA", first)),
        )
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
    store = open_store(cfg)
    if store.get("halted"):
        print(f"New buys are already off in {cfg.mode} mode: {store.get('halted')}")
    else:
        store.set(halted="paused by you")
        print(f"New buys are off in {cfg.mode} mode. Open positions are still managed.")


def cmd_resume(cfg: config.Config, _args) -> None:
    store = open_store(cfg)
    if store.get("halted") == DRAWDOWN:
        # The peak restarts at the next equity reading, or the halt would return at once.
        store.set(halted="", peak="0.0")
    else:
        store.set(halted="")
    if store.get("loss_day") == Engine.today():
        print(f"Resumed in {cfg.mode} mode, but new buys stay off for today: {DAILY_LOSS}.")
    else:
        print(f"New buys are on again in {cfg.mode} mode.")


def cmd_resolve(cfg: config.Config, args) -> None:
    store = open_store(cfg)
    known = [*store.pending(), *store.positions()]
    # The alert may have been read on a phone and typed by hand: "btc/usd" is fine.
    symbol = next((s for s in known if s.upper() == args.symbol.upper()), args.symbol)
    note = store.pending().get(symbol)
    pos = store.positions().get(symbol)
    if note:
        print(f"Frozen because: {note}")
    elif not (pos and args.sold_at):
        print(f"{symbol} is not frozen.")
        return
    if args.sold_at or (args.not_held and not pos):
        # The frozen order may have acted on the current signal: do not act on it twice.
        store.set(**{f"candle:{symbol}": "skip"})
    if pos and args.sold_at:
        gross = pos.qty * args.sold_at
        pnl = store.close_position(
            pos, Fill(pos.qty, gross, gross * cfg.costs.fee), "resolved by hand"
        )
        print(f"Recorded as sold: {pnl:+.2f} {cfg.quote}")
        if not note:
            print(f"If a {symbol} stop order is still open on the exchange, cancel it there.")
    elif pos and args.still_held:
        bot_runs = running()  # asked first: if that fails, nothing has been changed
        store.set_stop(symbol, None)
        if bot_runs:
            print("Kept. The bot will place a new stop-loss within a minute.")
        else:
            print(
                "Kept. The bot is not running, so these coins have NO stop-loss on the\n"
                "exchange until you start it: it places a new one in its first minute."
            )
    elif pos:
        print(
            f"The ledger holds {pos.qty:.8g} {symbol}. Cancel any open {symbol} sell or\n"
            "stop order on the exchange, then run this again with one of:\n"
            "  --sold-at PRICE   the coins were sold\n"
            "  --still-held      all of the coins are still in your account\n"
            "If only part of them was sold, sell the rest first, then use --sold-at with\n"
            "the average price."
        )
    elif args.not_held:
        store.clear_pending(symbol)
        print("Unfrozen.")
    else:
        print(
            f"The ledger holds none. Cancel the {symbol} buy order on the exchange if it is\n"
            "still open. If it did go through, sell those coins there yourself. Then run\n"
            "this again with --not-held"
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
            why = "It has no more for this pair, so the test covers the shorter period below."
            if client.id == "kraken":
                why = "Kraken only serves the latest 720; try --exchange bitstamp."
            print(f"Note: {client.id} returned {len(candles)} of {count} candles. {why}")
        print(backtest.report(symbol, candles, cfg) + "\n")
    print("Past results do not predict future results.")


def mt5_study():
    from .mt5test import Study

    return Study(config.ROOT / "data" / "lessons.json", [sys.executable, "-m", "bot", "mt5-backtest"])


def mt5_bot(cfg: config.Config, telegram: Telegram):
    from .mt5 import Mt5Bot
    from .terminal import Terminal

    from .news import News

    folder = config.ROOT / "data"
    folder.mkdir(exist_ok=True)
    return Mt5Bot(cfg, Store(folder / "mt5.db", 0.0), Terminal(), telegram, mt5_study(), News(folder / "calendar.json"))


def mt5_account(bot) -> str:
    """Sign-in details, after the checks that must pass before any trade."""
    account = bot.terminal.account()
    kind = "REAL" if account.real else "demo"
    accepted = os.getenv("I_ACCEPT_LIVE_TRADING_RISK", "").strip().lower() == "yes"
    if account.real and not accepted:
        raise config.ConfigError(
            "MetaTrader 5 is signed in to a REAL account. Try a demo account first. To trade "
            "real money, put I_ACCEPT_LIVE_TRADING_RISK=yes in .env."
        )
    credit = f", of which {account.credit:,.2f} is the broker's credit" if account.credit > 0 else ""
    return f"{kind} account {account.login} on {account.server}, equity {account.equity:,.2f} {account.currency}{credit}"


def cmd_mt5(cfg: config.Config, _args) -> None:
    from .mt5 import STUCK_SECONDS, watch_over
    from .terminal import Mt5Error

    setup_logging()
    lock = single_instance(LOCK_PORT + 1)
    keep_running()
    telegram = Telegram.from_env("[MT5] ")
    if not telegram.configured:
        log.warning("Telegram is not set up in .env: no alerts and no switches from your phone")
    try:
        bot = mt5_bot(cfg, telegram)
        while True:
            watch_over(STUCK_SECONDS)
            try:
                signed_in = mt5_account(bot)
                break
            except Mt5Error as e:
                log.warning("Cannot start yet, trying again in 30s: %s", e)
                telegram.send_once("start", f"Bot cannot start, still trying: {str(e)[:300]}")
                telegram.flush()
                time.sleep(30)
        telegram.send(f"Bot started on your {signed_in}\nSend /menu for buttons, or /help for every command.")
        bot.run()
    except Mt5Error as e:
        raise config.ConfigError(str(e)) from e
    except KeyboardInterrupt:
        telegram.send("Bot stopped by you. Open trades keep their stop-loss with the broker.")
        telegram.flush()
    finally:
        lock.close()


def algo_button(account) -> str:
    """Whether MetaTrader lets the bot trade, and if not, what to look at."""
    if account.trade_allowed:
        return "on"
    if account.locked:
        return "on, but no program may trade on this account (a read-only password, or the broker does not allow it)"
    return "OFF - turn it on in MetaTrader 5"


def cmd_mt5_check(cfg: config.Config, _args) -> None:
    from .terminal import Mt5Error

    try:
        bot = mt5_bot(cfg, Telegram.from_env("[MT5] "))
        print("Account:", mt5_account(bot))
        account = bot.terminal.account()
        print("Algo Trading button:", algo_button(account))
        kind = "several positions per symbol" if account.hedging else "one position per symbol"
        print(f"Account type: {kind}" + ("" if account.hedging else " (the styles cannot overlap on a symbol)"))
        bot._find_symbols()
        bot._pick_movers()
        gold = bot.names.get(cfg.mt5.gold)
        print("Gold:", gold.name if gold else f"{cfg.mt5.gold} is NOT offered by this broker")
        offered = ", ".join(s.name for want, s in bot.names.items() if want != cfg.mt5.gold)
        print("Crypto offered:", offered or "none")
        print("Biggest movers now:", ", ".join(bot.movers) or "none")
        if bot.telegram.configured:
            bot.telegram.send("Test message from the check. Send /help once the bot runs.")
            bot.telegram.flush()
            print("Telegram:", "test message sent" if not bot.telegram.outbox else "NOT sent, see above")
        else:
            print("Telegram: NOT set up in .env")
    except Mt5Error as e:
        raise config.ConfigError(str(e)) from e


def cmd_mt5_backtest(cfg: config.Config, _args) -> None:
    """Test the styles on the broker's own past prices. The running bot also starts this by
    itself once a week. It only reads: no order is ever sent from here."""
    from .mt5 import Mt5Bot, watch_over
    from .mt5test import study
    from .terminal import Mt5Error, Terminal

    print("Testing the styles on your broker's past prices. MetaTrader has to load them first, so this can "
          "take half an hour.\n", flush=True)
    watch_over(2 * 3600)
    try:
        bot = Mt5Bot(cfg, Store(":memory:", 0.0), Terminal(), Telegram())
        result = study(bot, lambda line: print(line, flush=True))
    except Mt5Error as e:
        raise config.ConfigError(str(e)) from e
    finally:
        faulthandler.cancel_dump_traceback_later()
    for what, why in result["missing"].items():
        print(f"{what.replace(':', ' on ', 1)}: not tested, {why}")
    if not result["lessons"]:
        raise config.ConfigError("Nothing could be tested. The old lessons are kept.")
    mt5_study().save(result)
    print("\nSaved. The bot uses it from its next round. Past prices are no promise.")


def mt5_running() -> bool:
    try:
        single_instance(LOCK_PORT + 1).close()
    except AlreadyRunning:
        return True
    return False


def cmd_stopped(_cfg, _args) -> None:
    """For update.bat: files must not change underneath a running bot."""
    if running() or mt5_running():
        print("The bot is running. Stop it first: press Ctrl+C in its window, then try again.")
        sys.exit(EXIT_RUNNING)


def cmd_autostart(_cfg, args) -> None:
    """For autostart.bat, which runs this from the bot's folder."""
    # That folder's path is taken as the user sees it: a network drive keeps its
    # letter, which Command Prompt needs.
    here = Path.cwd()
    script = "start-mt5.bat" if getattr(args, "which", "") == "mt5" else "start.bat"
    print(autostart(here if (here / script).exists() else config.ROOT, script))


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
    parser = argparse.ArgumentParser(prog=CLI)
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
    add("mt5", cmd_mt5, "trade your MetaTrader 5 account")
    add("mt5-backtest", cmd_mt5_backtest, "test the MetaTrader 5 styles on your broker's past prices")
    add("mt5-check", cmd_mt5_check, "test MetaTrader 5, your broker's symbols and Telegram")
    add("stopped", cmd_stopped, "check that the bot is not running")
    sub = add("autostart", cmd_autostart, "start the bot when you sign in to Windows")
    sub.add_argument("which", nargs="?", choices=["spot", "mt5"], default="spot")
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
        needs_settings = args.func not in (cmd_stopped, cmd_autostart)
        args.func(config.load() if needs_settings else None, args)
    except config.ConfigError as e:
        print(f"Error: {e}")
        if args.func in (cmd_run, cmd_mt5) and not isinstance(e, AlreadyRunning):  # nobody may be watching
            telegram = Telegram.from_env()
            telegram.send(f"Bot stopped and will not restart by itself: {e}")
            try:
                for attempt in range(10):  # right after sign-in the internet may not be up yet
                    telegram.flush()
                    if not telegram.outbox or telegram.refusals:  # sent, or Telegram said no
                        break
                    if not attempt:
                        print("Telegram cannot be reached yet. Trying for a few minutes...")
                    time.sleep(30)
            except KeyboardInterrupt:
                pass
        sys.exit(EXIT_CONFIG)
    except KeyboardInterrupt:
        pass  # an ordinary way to stop: start.bat starts the bot again after any other ending
    except requests.RequestException as e:
        print(f"Error: Telegram is unreachable ({type(e).__name__})")
        sys.exit(1)
    except (ccxt.BaseError, ValueError) as e:
        kind = "" if type(e) is ValueError else f"{type(e).__name__}: "
        print(f"Error: {kind}{e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
