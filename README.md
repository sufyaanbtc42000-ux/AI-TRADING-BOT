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

In **PowerShell**, a file in the current folder only runs with a dot and a backslash
in front of its name: `.\setup.bat`, `.\start.bat`, `.\update.bat`. Command Prompt
does not need them.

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

### Five styles on one account

| Style | Candles | Idea | Risk per trade |
| --- | --- | --- | --- |
| `nitro` | 15 min | Breakouts beyond the last 20 candles. Many trades, closed after 8 hours at most | 1% |
| `moderate` | 1 hour | 20/50 EMA cross in the direction of the 200 EMA, held until the cross turns | 1% |
| `sniper` | 4 hours | A pullback that ends inside a strong trend. Few trades, target three times the stop | 0.5% |
| `ema` | 1 hour | BTC and gold only. Trades when five EMAs come into line: the 55 turns (changes colour, measured over three candles), the 20 is beyond the 200, and the price is beyond the 233 and the 987. Leaves when the 55 turns back or the 20 crosses the 200 | 1% |
| `swing` | 1 day | BTC and gold only. The long view: moderate's rule on daily candles. A few trades a year, each held for weeks or months, until the averages cross back | 1% |

Every trade is sent with its stop-loss, which rests with the broker and works
while this PC is off. The risk shares and the list of coins are in the `[mt5]`
part of `config.toml`. No single trade may lose more than 5% of the account. All
styles together stop opening trades when the open ones could lose 6% of it, after
a 3% loss in one day, and after a 15% fall from the peak (until you send `/resume`).
These limits count the whole account, including trades you place by hand, but the
bot only ever closes its own. `/settings` changes them from Telegram (see below).

Results on Bitstamp's past prices, in R (1R is what one trade risks). The first three
styles traded the three biggest movers out of ten coins, as the bot does:

| Style | Traded on | Period | Trades | Total | Worst losing run | Total with a trailing stop | With the tighter one |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `nitro` | biggest movers | 200 days | 976 | −150 | −183 | −182 | −212 |
| `moderate` | biggest movers | 680 days | 458 | −96 | −122 | −21 | −33 |
| `sniper` | biggest movers | 710 days | 199 | +11 | −25 | +25 | +18 |
| `ema` | BTC | 580 days | 248 | +35 | −18 | +28 | +1 |

Each trade paid one and a half spreads (a spread is taken as 0.05% for BTC, 0.1% for ETH
and 0.15% for other coins), but no overnight financing. `nitro` and `moderate` lose clearly,
with any stop. `sniper` is too close to zero to tell. `ema` did best, but its settings were
chosen on part of the same prices.

The same styles on gold, on two years of COMEX gold futures prices (ten for `swing`), with a
spread of 0.008% and the financing of every night:

| Style | Period | Trades | Total | Worst losing run | Total with a trailing stop | With the tighter one |
| --- | --- | --- | --- | --- | --- | --- |
| `nitro` | 62 days | 123 | −13 | −16 | −9 | −8 |
| `moderate` | 833 days | 116 | +39 | −12 | +13 | −18 |
| `sniper` | 721 days | 31 | +20 | −5 | +9 | +11 |
| `ema` | 684 days | 183 | +34 | −9 | +40 | +36 |
| `swing` | 7 years | 16 | +20 | −5 | +16 | −2 |

Gold rose through most of those years and most of the gain came from bought trades, so this
says more about gold than about the styles. Futures are not your broker's contract either:
what counts is the bot's own test on your broker's prices. Three things do stand out. The
fast style lost money everywhere, with every stop and every stop distance that was tried. A
stop that follows the price cost `moderate` two thirds and `sniper` half of what they made
on gold, while `ema` did a little better with it. And the tighter one came out worse than
the usual one in seven of the nine rows: it ends many trades early that went on to win.
None of this is evidence that a style will make money.

### Switches on Telegram

Send these to your Telegram bot. Only the chat in `.env` is obeyed.

| Message | What it does |
| --- | --- |
| `/status` | Account, open trades and all switches |
| `/off nitro` , `/on nitro` | A style: `nitro`, `moderate`, `sniper`, `ema` or `swing` |
| `/off gold` , `/off crypto` | A group of assets |
| `/off BTCUSD` | One symbol |
| `/on all` | Everything back on |
| `/pause` , `/resume` | Stop or allow all new trades |
| `/yes 3` , `/no 3` | Answer question 3 (see below) |
| `/off ask` , `/on ask` | Stop or allow those questions |
| `/off news` , `/on news` | Trade through big news, or stop for it (see below) |

Every trade message names the style that took it, and `/status` shows for each
style what it holds and where it is looking for a trade. The stroke may be left
out: `status`, `pause` and `off news` work as well. Only the exact words of a command count
that way. A sentence that merely begins with one, such as "resume tomorrow", does nothing,
and no trade is closed for words that do not name it.

**Setups that nearly fit.** When a setup breaks exactly the kind of rule that is a
judgement call, the bot asks you instead of skipping it: a breakout or a cross
just on the wrong side of the longer average (by less than half an ATR), a shallow pullback, a spread or a price move up to one
and a half times the limit, or a smallest trade that risks more than the style's
share but no more than one trade may lose. It sends the trade with its stop-loss
and risk; `/yes` takes it, `/no` or silence leaves it: ten minutes for `nitro`,
fifteen for `moderate` and `ema`, an hour for `sniper`, six hours for `swing`. A yes never overrides the
account limits, a pause, a switch or the stop for news, and it lapses when the next candle finishes.
If the price or the spread has got worse since the question, the yes is not carried out.
These trades break the rules they were tested with, so expect them to do worse.

Switching something off stops new trades only. Open trades keep their stop-loss
and are still closed by their own rules. A switch takes effect within 15 seconds.

### Sizes, risk limits and the trailing stop

`/settings` shows these as buttons and changes them while the bot runs. A change made there
counts over `config.toml` until you take it back ("As in config.toml"), and is dropped when
MetaTrader is signed in to another account. Raising anything that can lose more money asks
for a yes first, also when it is "As in config.toml" that raises it. Press the button under
that question, or send `yes` as your next message within ten minutes. A plain `yes` or `no`
is never taken for a trade while such a question is less than ten minutes old and has no
answer, whatever else you send in between, nor as the first thing you send after it, however
late: a trade is answered with its own buttons, or with its number, as in `yes 3`. The same
goes for a plain `yes` or `no` that is the first thing you send after a change to a setting
that asked nothing. The button under such a question counts for ten minutes as well, and for
the account it was asked about: it changes nothing once MetaTrader is signed in to another.
A yes, pressed or typed, also counts only for the question as it was asked: once a setting,
a switch (`/on`, `/off`) or `config.toml` is no longer as it was then, or going back to
`config.toml` would by now raise something that the question did not list, the yes no longer
counts, and the bot asks again with the numbers as they stand, where the change still needs
a yes. A typed `yes` counts only when it was sent after the question: one that reaches the
bot together with the message that made it ask is no answer, and the question waits for
another. Going back to gold sized by risk asks too, when that would be a bigger trade than
the size you chose, for a usual case or for a strong one.

| Setting | Meaning | Default |
| --- | --- | --- |
| Gold lots | Gold with a size you choose instead of a share of the account. 0.10 lots are 10 ounces: each dollar the price moves is 10 dollars. It counts in full for the styles that made money on gold in the backtest | sized by risk |
| Gold lots for a strong case | The size when the style made money in the backtest and trades with the longer trend. Where the open trades leave no room for half of it, the trade is taken as a usual one | the same |
| Size of every trade | Each style's share of the account, times this: with `x3` every trade is three times as big. A size chosen for gold stays the most a gold trade can be | x1 |
| Most one trade may lose | A size that would lose more at its stop-loss is cut to fit | 5% |
| Most all open trades may lose | No new trade beyond this. A trade is cut to the room that is left, and not opened when less than half of it fits | 6% |
| Stop for the day after losing | Until 00:00 UTC | 3% |
| Stop altogether after falling | From the account's highest value, until `/resume` | 15% |
| Trailing stop on every trade | Instead of only where the backtest favours it, and at every look at the price instead of when a candle finishes. Not for `swing` | off |
| Tighter trailing stop | Where a stop follows, it starts sooner. By itself it makes no stop follow | off |

**Aggressive gold** sets them together: gold in 0.10 lots, 0.15 for a strong case, every
other trade three times its share of the account, each trade cut to 5% of the account, open
trades up to 15%, a stop for the day at 10%, a halt at 30% below the highest value, and a
trailing stop on every trade. `/sizes` shows what each style would trade on gold right now
and what that loses at its stop-loss.

**The size follows the evidence.** A size you choose for gold counts in full for a style only
where the backtest on your broker's prices shows that this style made money on gold
(`/lessons`). Every other style trades less: what its share of the account gives, times the
size of every trade, or the broker's smallest size where that is too small, and never more
than the size you chose. Its trade message says so. A style gets the full size as soon as a
later backtest finds that it made money, and loses it when one no longer does. With
`/off judge` nothing is weighed, and the size counts for every style.

**A demo account starts with Aggressive gold by itself**, because no real money is at risk
there, and says so on Telegram. It does that once, when it first meets an account. A demo
account that still runs with these settings as an earlier version of the bot gave them gets
the bigger size of every trade added, once as well, and is told. "As in config.toml" under
`/settings` takes it back, and `demo_preset = ""` in `config.toml` keeps the bot from doing
it on an account that it has not met yet. On a real account, and on one in a competition,
the bot never raises anything without your yes.

**What a fixed size means.** A stop-loss sits about 0.4% of the price away for `nitro`, 1%
for `moderate` and `ema`, and 2% or more for `sniper` and `swing`. As an example: with gold
at 3,000 dollars, moderate's stop is about 30 dollars away, and 0.10 lots lose about 300
dollars there. On an account of 3,000 that is 10% in one trade, so the size is cut to what
one trade may lose: at 5% it becomes 0.05 lots. In the tests above, each style that made
money has at some time lost 5 to 25 times the risk of one trade before it recovered. With
trades of 3% that is a fall of 15% to 75% of the account, and the bot halts at the fall
that is set. A bigger size does not change whether a style makes money. It makes the gains
and the losses bigger by the same factor.

**A broker's credit** (a bonus) is part of the account's equity, so sizes and limits count
on it, but it is not your money: where half of the account is credit, a loss of 5% of the
account is 10% of what you paid in. The bot tells you how much of the account is credit.
Ask your broker what happens to it when you lose or withdraw.

**Trailing stop.** A stop-loss that follows the price. Once a trade is ahead by three
quarters of its first stop distance, its stop-loss moves to the entry price. Once it is ahead
by the whole distance, the stop keeps a quarter of the best profit so far: a trade that has
been two distances ahead can no longer end with less than half a distance. In tests that
helped some styles and hurt others, so the bot only does it where your broker's history
favours it, each time a candle finishes. This is settled when a trade opens, and `/lessons`
shows both results.

"Trailing stop on every trade" under `/settings` does it for every open trade, except
swing's, and at every look at the price (every 15 seconds) instead of when a candle finishes.
From the entry price on, the stop moves in steps of a tenth of the first stop distance, and
each move is reported with the profit that it keeps. The message about a new trade names the
prices at which the stop moves, as near as that can be said before the broker has filled the
order, and says so where the backtest on your broker's prices did better with a stop that
stays. "Tighter trailing stop" starts sooner: from four tenths of the distance on, the stop
keeps a quarter of the best profit. That is what moving a stop into profit by hand as soon
as a trade is ahead comes to, and in the tests above it cost most. It changes how a stop
follows, not which trades are followed: a trade whose stop does not follow stays as it is.

No trade is closed because you changed one of these two settings, sent `/on trail` after
`/off trail`, or updated the bot: a trade that is open at that moment is followed by what
the price does from then on, and where it had been before does not count.

The rule was chosen on past prices, from some sixty that were tried: a fixed distance behind
the price, sooner, later, and pulling the stop up behind a strong candle. It gave back
least, and with so many tried on the same prices, part of that is luck. Pulling the stop up
behind a strong candle lost money against it in every form, so the bot does not do that.
Checked on one-minute and five-minute candles, following at every look came out close to
following candle by candle, which is what the bot's own backtest does.

Under each trade message there is also a button "Stop to entry price" (`/be`): once the
price is beyond the entry price, it moves that trade's stop-loss there, and the trade can
lose no more than its costs. `/off trail` stops all following.

### Why it did or did not trade

`/why` (the button "Why no trade?") counts for each style the candles that finished, the
setups it saw in them and what became of each: taken, put to you as a question, left by the
judge, too big for the limits, or stopped by a switch, a pause, the news or the broker. Below
that it says what can be done about each reason, where every style is looking right now, and
it shows the last arguments about a trade. The usual reasons for a quiet bot:

- No candle has finished since the start, or the market is closed. Gold rests at weekends.
- No setup. The slower styles see a few a month, `swing` a few a year.
- MetaTrader has no connection to the broker. After five minutes the bot says so, and what
  to look at: the internet, a broker that is closed for the weekend, or an account that the
  broker no longer accepts, such as a demo account that has run out.
- The "Algo Trading" button in MetaTrader is off, or it is on and still no program may trade
  on the account: signed in with the read-only (investor) password, or not allowed by the
  broker. `/status` says which.
- The judge holds back a style that lost money in the backtest (`/lessons`).
- A question was not answered in time.
- MetaTrader has too few candles of a symbol: `ema` needs 2,500 of an hour, `swing` 600 of a
  day. The bot says so where the style would otherwise trade, and `/status` shows it until
  more have loaded.
- On a small account, the broker's smallest gold trade (0.01 lots) risks more than the
  style's share. The bot then asks you, and beyond what one trade may lose it leaves the
  setup. `/sizes` shows this for each style. Once you have chosen a size for gold that the
  broker allows, the smallest trade is taken without asking.

### The big picture and the news

`/outlook` reads the daily candles of gold and the coins as `swing` does: UP while the 20-day
average is above the 50-day and the price above the 200-day, DOWN for the reverse, and since
when. That is where the price has been heading, not a forecast. For each symbol it also says
how often such a call was right on your broker's own candles: on how many of the days that
said UP, or DOWN, the price was further that way 21 daily candles later. A market that mostly
rose, or mostly fell, makes one of the two look right whatever the averages said. On ten years
of gold and four years of six coins, such a call was right about half the time over the next 5
to 20 days. What paid there was to hold on to the few trends that ran for months, and that is
what `swing` does.

The bot fetches the week's economic calendar, the one ForexFactory publishes
(nfs.faireconomy.media), every six hours. From 30 minutes before to 30 minutes after a
release marked as high impact for the US dollar, such as a rate decision or inflation and
jobs figures, it opens no trade (`news_minutes` in `config.toml`; `/off news` trades
through). Open trades keep their stop-loss. If this week's calendar cannot be fetched, the bot
says so and trades without it. `/news` lists what is due in the next three days, or until the
calendar ends with the week, and adds a few headlines about gold and bitcoin from Google News.
The headlines are for you to read. The bot does not trade on them, and fetching them sends
nothing about you or your account.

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

**Rest after losses.** After three losses in a row on one symbol a style leaves that symbol
alone for 24 hours (`cooldown_losses` and `cooldown_hours` in `config.toml`). `/on nitro`
ends nitro's rest. A trade that ended at about nothing, within a tenth of what it risked, as
most do behind a stop at the entry price, counts as neither a loss nor a win here.

### Reports on Telegram

`/menu` shows buttons for everything, and a press changes that message instead of adding a
new one. `/profit` gives results per style, `/daily` per day and `/trades` the last ten.
`/close` lists the open trades to close, and `/close gold`, `/close nitro` or `/close all`
closes them at once ("all gold" is every trade on gold, and no other). Under each trade
message are the buttons "Close it" and "Stop to entry price". A daily report comes after
00:00 UTC: if it does not, the bot or the PC is not running. It also says what became of
that day's setups, such as "taken (1), left by the judge (2)", or that no style saw one.
Each setup counts once, on the day it came up: one that was put to you counts under your
answer, when you gave it that day.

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
for the MetaTrader 5 bot (in PowerShell: `.\update.bat` and `.\start-mt5.bat`). It gets the
latest code from the `main` branch on GitHub. Your
`.env`, `config.toml`, `data/` and `logs/` are not touched. New settings appear in
`config.default.toml`: copy any you want to change into your `config.toml`.

A line that your `config.toml` already has keeps its value, also where an update changes
that setting in `config.default.toml`. One such change so far: the fast style's share of the
account, `risk_nitro` under `[mt5]`, went from 0.02 to 0.01, because that style lost money in
every test. A `config.toml` made before that still says 0.02 until you change the line.

The `swing` style came with an update. On a demo account that the bot already traded on it
is on like the others, and the bot says so when it first starts after that update. On such a
real account it starts switched off: `/on swing` switches it on.

To check the code yourself, run `.venv\Scripts\python -m pytest`. The tests use
a simulated exchange and never touch your keys or the internet.
