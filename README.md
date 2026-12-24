# AI-TRADING-BOT

A rule-based crypto trading bot that runs around the clock in a Command Prompt
window on your own Windows PC and sends every trade to Telegram.

**It starts in paper mode: real prices, simulated money.** Trading can lose
money, and nothing here guarantees a profit. Backtest first, paper trade for
several weeks, and only ever fund it with money you can afford to lose.

## Set up (Windows)

1. Install [Python 3.11 or newer](https://www.python.org/downloads/) and
   [Git](https://git-scm.com/download/win).
2. In Command Prompt:

   ```bat
   git clone https://github.com/sufyaanbtc42000-ux/AI-TRADING-BOT.git
   cd AI-TRADING-BOT
   setup.bat
   ```

3. Create the Telegram bot: message **@BotFather**, send `/newbot`, and copy the
   token into `.env` as `TELEGRAM_BOT_TOKEN`. Send your new bot any message, then
   run the command below and copy the line it prints into `.env`.

   ```bat
   .venv\Scripts\python -m bot telegram-id
   ```

4. Test everything, then start:

   ```bat
   .venv\Scripts\python -m bot check
   start.bat
   ```

`start.bat` restarts the bot if it crashes. Press Ctrl+C to stop it.

### Running 24/7

- Run `autostart.bat` once to start the bot whenever you sign in to Windows.
  After a reboot (such as a Windows update) it waits until you sign in.
- The bot stops Windows from sleeping when idle. A laptop lid, a power cut or
  choosing Sleep yourself still stops it.
- Positions and history are kept in `data/`, so a restart carries on where it
  left off.

## Commands

Run these in the project folder, each after `.venv\Scripts\python -m bot`:

| Command | What it does |
| --- | --- |
| `status` | Equity, open positions and results |
| `pause` / `resume` | Turn new buys off or on. Open positions stay managed |
| `backtest --exchange bitstamp` | Test the strategy on the last two years |
| `check` | Test the exchange, API key and Telegram |
| `resolve BTC/USD` | Unfreeze a pair after an unclear order (see below) |

## Strategy and risk

Settings are in `config.toml`. Restart the bot after changing them.

- **Buy** when an uptrend begins: 20 EMA above 50 EMA with price above the 200
  EMA, on 4-hour candles, unless RSI is over 75.
- **Sell** when the 20 EMA falls below the 50 EMA, or at the stop-loss 2.5 ATR
  below entry.
- Each trade risks about 1% of equity and uses at most 25% of it. Spot only: no
  leverage and no shorting.
- No new buys for the rest of the UTC day after a 3% loss.
- No new buys after a 15% fall from the peak, until you run `resume`.

A stop-loss is a market order. In a fast fall it can fill below its price.

## Going live

1. Create an API key on Kraken or Binance that can **trade but not withdraw**,
   and limit it to your home IP address if you can. Put it in `.env`.
2. Set `capital` in `config.toml` to the most the bot may use, `fee` to your real
   fee, and `mode = "live"`.
3. Set `I_ACCEPT_LIVE_TRADING_RISK=yes` in `.env`.
4. Run `check`, then start with a small amount and compare the first trades with
   your exchange account.

Live stop-losses rest on the exchange, so they still work if your PC or internet
goes down. Avoid trading the same coins by hand in the same account.

If the connection drops while an order is being sent, the bot cannot know whether
it went through. It freezes that pair and tells you on Telegram instead of risking
a double order. Check your exchange, then run `resolve` and follow its
instructions.

## Development

`.env`, `data/` and `logs/` are ignored by git, so keys and trade history are not
pushed. Run `update.bat` to get the latest code from GitHub, and
`.venv\Scripts\python -m pytest` to run the tests.
