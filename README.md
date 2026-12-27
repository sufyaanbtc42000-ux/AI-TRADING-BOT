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

   This creates two files that stay on your PC and are never pushed to GitHub:
   `.env` for your keys and `config.toml` for your settings.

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

`start.bat` restarts the bot if it crashes. Press Ctrl+C to stop it. An order
that is being placed at that moment is finished first. If Windows then asks
"Terminate batch job (Y/N)?", either answer is fine.

### Running 24/7

- Run `autostart.bat` once to start the bot whenever you sign in to Windows
  (`autostart.bat off` undoes it). After a reboot, such as a Windows update, it
  waits until you sign in.
- The bot stops Windows from sleeping when idle. A laptop lid, a power cut or
  choosing Sleep yourself still stops it.
- Leave "Set time automatically" on in Windows. If the PC clock is wrong, the
  bot goes by the exchange's clock and tells you on Telegram. Kraken and Binance
  tell their time. Some other exchanges do not, and `check` says so.
- Trade records are kept in `data/`, so a restart carries on where it left off.
  Back that folder up if the records matter to you.

## Commands

Run these in the project folder, each after `.venv\Scripts\python -m bot`. Use a
second Command Prompt window, so that the bot keeps running in its own:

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
   and put it in `.env`. It needs these permissions and no others:
   - Kraken: Query funds, Query open orders & trades, Query closed orders &
     trades, Create & modify orders, Cancel & close orders.
   - Binance: Enable Reading, Enable Spot & Margin Trading.
2. In `config.toml`, set `capital` to the most the bot may use, `fee` to your
   real fee, and `mode = "live"`. Keep at least that much of the quote currency
   (such as USD) free in the account.
3. Set `I_ACCEPT_LIVE_TRADING_RISK=yes` in `.env`.
4. Run `check`. It tests each permission without placing an order. Then start
   with a small amount and compare the first trades with your exchange account.

If you limit the key to your home IP address, the bot stops working when your
internet provider changes that address. It tells you on Telegram when that happens.

Live stop-losses rest on the exchange, so they still work if your PC or internet
goes down. The bot only sells coins that it bought itself. Do not cancel its
stop orders or sell its coins by hand: its records would no longer match your
account. If you did sell a coin yourself, cancel its stop order on the exchange
and run `resolve BTC/USD --sold-at PRICE`.

If the connection drops while an order is being sent, the bot cannot know whether
it went through. It freezes that pair and tells you on Telegram instead of risking
a double order. A frozen pair may have no stop-loss, so check your exchange soon,
then run `resolve` and follow its instructions. Leave the bot running meanwhile:
if you still hold the coins, it places a new stop-loss within a minute of your
answer.

## MetaTrader 5 mode

A second bot, separate from the one above. It trades the account that your
MetaTrader 5 program is signed in to, for example at PU Prime or VT Markets:
gold (XAUUSD) and the three crypto pairs that moved most in the last 24 hours.
These are leveraged contracts, not coins, and the bot also sells short. You can
lose money faster than with the spot bot. **Use a demo account first.**

1. Run `setup.bat` if you have not yet, then `setup-mt5.bat`.
2. Start MetaTrader 5, sign in, and turn on the **Algo Trading** button.
3. Run `.venv\Scripts\python -m bot mt5-check`. It shows the account, the symbols
   your broker offers and the current movers, and sends a Telegram test message.
4. Run `start-mt5.bat`. MetaTrader 5 must stay open.

On a demo account it trades at once. On a real account it refuses to start until
`.env` contains `I_ACCEPT_LIVE_TRADING_RISK=yes`.
If you sign MetaTrader 5 in to another account while the bot runs, it tells you,
counts its limits afresh, and opens nothing on a real account without that line.

### Four styles on one account

| Style | Candles | Idea | Risk per trade |
| --- | --- | --- | --- |
| `nitro` | 15 min | Breakouts beyond the last 20 candles. Many trades, closed after 8 hours at most | 2% |
| `moderate` | 1 hour | 20/50 EMA cross in the direction of the 200 EMA, held until the cross turns | 1% |
| `sniper` | 4 hours | A pullback that ends inside a strong trend. Few trades, target three times the stop | 0.5% |
| `ema` | 1 hour | BTC and gold only. Trades when five EMAs come into line: the 55 turns (changes colour, measured over three candles), the 20 is beyond the 200, and the price is beyond the 233 and the 987. Leaves when the 55 turns back or the 20 crosses the 200 | 1% |

Every trade is sent with its stop-loss, which rests with the broker and works
while this PC is off. The risk shares and the list of coins are in the `[mt5]`
part of `config.toml`. All styles together stop opening trades when the open
ones could lose 6% of the account, after a 3% loss in one day, and after a 15%
fall from the peak (until you send `/resume`). These limits count the whole
account, including trades you place by hand, but the bot only ever closes its own.

Results on Bitstamp's past prices, in R (1R is what one trade risks). The first three
styles traded the three biggest movers out of ten coins, as the bot does:

| Style | Traded on | Period | Trades | Total | Worst losing run |
| --- | --- | --- | --- | --- | --- |
| `nitro` | biggest movers | 200 days | 973 | −149 | −182 |
| `moderate` | biggest movers | 680 days | 457 | −95 | −120 |
| `sniper` | biggest movers | 710 days | 199 | +11 | −25 |
| `ema` | BTC | 580 days | 247 | +41 | −15 |

Each trade paid one and a half spreads (a spread is taken as 0.05% for BTC, 0.1% for ETH
and 0.15% for other coins), but no overnight financing. `nitro` and `moderate` lose clearly.
`sniper` is too close to zero to tell. `ema` did best, but its settings were chosen on part
of the same prices. Gold is not in this table: the bot tests it on your broker's own prices.
None of this is evidence that a style will make money.

### Switches on Telegram

Send these to your Telegram bot. Only the chat in `.env` is obeyed.

| Message | What it does |
| --- | --- |
| `/status` | Account, open trades and all switches |
| `/off nitro` , `/on nitro` | A style: `nitro`, `moderate`, `sniper` or `ema` |
| `/off gold` , `/off crypto` | A group of assets |
| `/off BTCUSD` | One symbol |
| `/on all` | Everything back on |
| `/pause` , `/resume` | Stop or allow all new trades |
| `/yes 3` , `/no 3` | Answer question 3 (see below) |
| `/off ask` , `/on ask` | Stop or allow those questions |

Every trade message names the style that took it, and `/status` shows for each
style what it holds and where it is looking for a trade.

**Setups that nearly fit.** When a setup breaks exactly the kind of rule that is a
judgement call, the bot asks you instead of skipping it: a breakout or a cross
just on the wrong side of the longer average (by less than half an ATR), a shallow pullback, a spread or a price move up to one
and a half times the limit, or a smallest trade that risks up to one and a half
times the style's share. It sends the trade with its stop-loss and risk; `/yes`
takes it, `/no` or ten minutes of silence leaves it. A yes never overrides the
account limits, a pause or a switch, and it lapses when the next candle finishes.
If the price or the spread has got worse since the question, the yes is not carried out.
These trades break the rules they were tested with, so expect them to do worse.

Switching something off stops new trades only. Open trades keep their stop-loss
and are still closed by their own rules. A switch takes effect within 15 seconds.

### The backtest and the argument about each trade

The bot tests every style on your own broker's past prices, in the background: the first
time it runs, and then once a week. MetaTrader has to load those prices first, so a test can
take half an hour. **Until the first one is done, the bot asks you before each trade.**
`/backtest` starts a test now, `/lessons` shows the result. In a Command Prompt:
`.venv\Scripts\python -m bot mt5-backtest`.

The test follows the bot's own rules. The coins count together, and only while they were
among the three biggest movers. Each trade pays one and a half spreads, measured over your
broker's last 24 trading hours, and the financing of every night. Commission is not counted:
if your account pays any, results are worse than shown. A style that could not be tested
keeps its earlier result and is tried again the next day. If that is because MetaTrader hands
out too few candles, raise "Max. bars in chart" there, under Tools, Options, Charts, and
restart it.

Before a trade, a **bull** and a **bear** argue from that evidence and a **judge** rules:

- A style that clearly lost money in a place (10R in all, or 0.05R per trade in 30 trades or
  more) is left alone there. If it lost less than that in 30 trades or more, the bot asks you
  at best. Fewer than 30 trades say too little, and then count neither for nor against it.
- A style whose trades against the longer trend clearly lost money does not trade against it.
- After ten real trades, the style's own results on your account count as well. Bad ones speak
  against it anywhere, good ones only where the backtest is not against it.
- When it is close, the bot asks you, with buttons.

They are fixed rules that weigh numbers, not an AI model: they give the same answer every
time, cost nothing and send nothing anywhere. They can only turn a trade down. `/why` shows
the last arguments, `/off judge` switches them off.

In a check on ten coins, where the judge knew only what came before each week, it kept
`nitro` and `moderate` out while they lost 79R and 56R. `sniper` came out about the same as
without it. So did `ema` if every question was answered with yes, but without answers `ema`
made less. So the judge filters out what clearly fails. It does not make a style profitable.

**Trailing stop.** Once a trade is one stop distance ahead, its stop-loss can follow the
price. In tests that helped some styles and hurt others, so the bot only does it where your
broker's history favours it. This is settled when a trade opens. `/off trail` stops it
altogether.

**Rest after losses.** After three losses in a row on one symbol a style leaves that symbol
alone for 24 hours (`cooldown_losses` and `cooldown_hours` in `config.toml`). `/on nitro`
ends nitro's rest.

### Reports on Telegram

`/menu` shows buttons for everything. `/profit` gives results per style, `/daily` per day and
`/trades` the last ten. `/close` lists the open trades to close, and `/close gold`,
`/close nitro` or `/close all` closes them at once. A daily report comes after 00:00 UTC: if
it does not, the bot or the PC is not running.

### Keeping the MetaTrader 5 bot running

- Run `autostart-mt5.bat` once. From then on the bot starts whenever you sign in to
  Windows, and it opens MetaTrader 5 itself (`autostart-mt5.bat off` undoes it).
- After a restart, such as a Windows update, nothing runs until someone signs in. To
  have the PC sign in by itself, press Win+R, run `netplwiz`, and untick "Users must
  enter a user name and password". If that box is missing, first turn off "only allow
  Windows Hello sign-in for Microsoft accounts" under Settings, Accounts, Sign-in
  options. Anyone who can switch the PC on is then signed in.
- Run `always-on.bat` once: the PC no longer sleeps while it is plugged in, and a laptop
  goes on with its lid closed (`always-on.bat off` undoes it).
- To start again after a power cut, turn on "Restore on AC power loss" (or a similar
  name) in the PC's BIOS setup.
- In MetaTrader 5, tick "Save password" when signing in, and leave Algo Trading on.

## Updating

Stop the bot with Ctrl+C, run `update.bat`, then run `start.bat` again, or `start-mt5.bat`
for the MetaTrader 5 bot. It gets the latest code from the `main` branch on GitHub. Your
`.env`, `config.toml`, `data/` and `logs/` are not touched. New settings appear in
`config.default.toml`: copy any you want to change into your `config.toml`.

To check the code yourself, run `.venv\Scripts\python -m pytest`. The tests use
a simulated exchange and never touch your keys or the internet.
