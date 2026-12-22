# X Trade Bot: setup

Every few minutes this bot checks a short list of X accounts for new posts and sends you two kinds of pings:

- **TRADE**: they took, added to, or exited a position, or called a specific setup ("short BTC (long puts)", "long POPCAT", "exit WIF").
- **VIEW**: they stated a new or changed opinion on the market or a sector ("bearish on alts", "bullish on crypto market"), with no position attached. A view they've already stated doesn't ping again; only a new one or a flip does.

Claude reads each post the way a long-time follower would. It handles sarcasm, posts with no ticker, chart images, quoted posts, and their first reply to their own post. When it's unsure, it takes a second look with more of their recent posts and replies before deciding. It runs on GitHub Actions, so nothing runs on your own computer.

Pings arrive on your phone through **ntfy**, a free notification app. Discord and Telegram also work if you ever want them.

**In short:** you install ntfy, make two keys (X developer and Anthropic), put them in a GitHub repo as secrets, and GitHub runs the bot on a timer.

## What's in the folder

| File | What it does |
|---|---|
| `bot.py` | The whole bot: reads X, looks up live prices, asks Claude, sends pings |
| `prompt.md` | The instructions Claude follows to read a post. This is the file you tune |
| `notes/` | One file per account (`notes/based16z.md`) with what you know about how they post. Sent with every post from that account; editable from the dashboard |
| `accounts.txt` | The handles to watch, one per line (based16z and lbattlerhino) |
| `tests/cases.json` | Example posts with the answer you expect, for tuning `prompt.md` |
| `tests/test_offline.py` | Checks the plumbing without calling any paid API |
| `.github/workflows/poll.yml` | The GitHub timer that runs the bot every 5 minutes |
| `feedback.jsonl` | Corrections you send with the dashboard's **Teach the bot** button |
| `lessons/` | Short lessons the bot writes from your corrections (`_all.md` for every account, `<handle>.md` for one). Read before every post |
| `docs/index.html` | The dashboard: who's bullish or bearish, who's in a trade, recent calls, add or remove accounts |
| `.github/workflows/pages.yml` | Publishes the dashboard to GitHub Pages when it changes |
| `state.json` | Created by the bot: last post seen, recent posts for context, each account's current views and open trades |
| `alerts.jsonl` | Created by the bot: every alert it has sent, one per line (the dashboard's feed) |

## How a post gets read

1. Each run pulls everything new from each account: posts and replies, but not reposts.
2. **Main posts** are read by Claude. If their **first reply to their own post** is already there, both are read together as one, so a post like "this one's going to be fun" with "aped [CA]" in the reply becomes one TRADE ping.
3. If that self-reply shows up on a later run, it's read on its own with the original post as context. It only pings if it adds something the first alert didn't already say.
4. **Replies to other people** are not read for alerts, but they're kept as context for step 6.
5. Claude sees the post, any images (charts), any quoted post, live prices for any coin or contract address mentioned, the account's last 5 posts, and the views it has recorded for them.
6. **If it's unsure** (confidence a bit under the cutoff, or it says it needs more context, as with "adding here"), it takes a second look with their last 15 posts plus their last 10 replies to other people, then decides.

## Step 1: Set up ntfy on your phone (5 minutes)

ntfy is a free app that shows a notification whenever something sends a message to a "topic" you subscribe to. There's no account and no sign-up. The topic name works like a password: anyone who knows it can read your pings, so make it long and random.

1. Install **ntfy** from the App Store (iPhone) or Google Play (Android). Allow notifications when it asks.
2. Tap **+** to subscribe to a topic. Leave the server as `ntfy.sh` and type your **trades** topic name, for example `xbot-trades-` followed by 12 random letters and numbers.
3. Tap **+** again and subscribe to your **views** topic, for example `xbot-views-` followed by 12 different random characters.
4. To check it works right now: on a computer, open `https://ntfy.sh/<your trades topic>` in a browser, type anything in the message box at the bottom, and send it. It should pop up on your phone within a second or two.

Each topic shows up as its own feed in the app, so trades and views stay separate. You can set them up differently in the app (for example, a loud sound for trades and silent for views) under each topic's notification settings.

What a ping looks like:
- **Title:** `TRADE · @based16z: SHORT BTC (long puts)` or `VIEW · @lbattlerhino: BEARISH on alts`
- **Body:** Claude's one-line reason, then confidence, entry, horizon and contract address if there is one (or what their view was before, for views), then the post itself.
- **Buttons:** tapping the ping opens the dashboard on that account's profile (once the dashboard is set up; before that it opens the post). **Open post** opens it on X. Trade pings with a contract address also get a **Chart** button that opens DexScreener; other trades get a **TradingView** button.
- Chart images in the post are attached, so you can see them in the notification.

**Other options (optional, can run alongside ntfy):**
- **Discord:** in a channel go to **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook** → **Copy Webhook URL**. Make one for trades and one for views if you want them separate.
- **Telegram:** message **@BotFather**, send `/newbot`, and copy the token. Send your new bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number after `"chat":{"id":`.

## Step 2: X developer account and bearer token

1. Go to [console.x.com](https://console.x.com) and sign in with any X account.
2. Accept the developer agreement. For the use case, say something like: "Personal tool that reads public posts from a few accounts and sends me a private notification. No posting, no redistribution."
3. Create an app. Copy the **Bearer Token** when it's shown, because it's only displayed once.
4. Under billing, add a card and buy a small credit balance ($5 to $10 is plenty to start). X currently gives new payers $20 in credits after you save your first card, plus a match of your first auto-recharge up to $50.

What it costs (X's [published rates](https://docs.x.com/x-api/getting-started/pricing)): **$0.005 per post or reply read** and **$0.01 per account lookup** (done once per account). The bot only reads things newer than the last one it saw, and a check that finds nothing new costs nothing. Replies count too, because the bot has to see their replies to find their self-replies. If each account makes about 20 posts and 30 replies a day, two accounts come to about 100 reads a day: **about $0.50/day, or $15/month**. X doesn't charge twice for the same post in one UTC day.

## Step 3: Anthropic API key

Go to [platform.claude.com](https://platform.claude.com), create an account, add billing, and create an API key.

Claude reads only main posts and first self-replies, not replies to other people. Per read:
- **Claude Opus 5.5** (default, best at sarcasm and implied trades): about $0.01 to $0.02, plus about half a cent per chart image. The second "unsure" look doubles that for the few posts that need it. 40 reads a day comes to roughly **$0.50 to $1/day**.
- **Claude Haiku 5.5**: about 10x cheaper, but noticeably weaker on the indirect posts. Switch with the `MODEL` variable once your test cases pass on it.

## Step 4: Make the GitHub repo

1. Create a new repo on GitHub and upload everything in this folder. Keep the `.github/workflows/poll.yml` path exactly as it is.
2. `accounts.txt` already lists based16z and lbattlerhino. Edit it anytime.

**Public or private?** This decides how often it can run for free:
- **Public repo:** GitHub Actions has no minute limit, so every 5 minutes is free. Anyone could see your code, your handle list, `state.json` and `alerts.jsonl`. Your keys stay hidden in secrets either way.
- **Private repo:** GitHub Free includes 2,000 Actions minutes a month, and each run counts as at least a minute. Every 5 minutes is about 8,600 runs, so change the cron line in `poll.yml` to `"7,37 * * * *"` (every 30 minutes, about 1,440 runs). Past the free minutes, Linux runners cost $0.006/minute, so every 5 minutes would be roughly $40/month.

## Step 5: Add the secrets

In the repo, go to **Settings → Secrets and variables → Actions**.

Under **Secrets**, add:
- `X_BEARER_TOKEN`: from step 2
- `ANTHROPIC_API_KEY`: from step 3
- `NTFY_TOPIC`: your trades topic name from step 1
- `NTFY_VIEWS_TOPIC`: your views topic name from step 1 (if you skip this, views also go to the trades topic)

Only if you use them:
- `DISCORD_WEBHOOK_URL` and `DISCORD_BIAS_WEBHOOK_URL`: trades and views webhooks
- `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`
- `NTFY_TOKEN`: only if you later make an ntfy account (see Things to know)

Under **Variables** (all optional):
- `MODEL`: `claude-opus-5-5` (the default) or `claude-haiku-5-5`
- `MIN_CONFIDENCE`: `0.7` by default. Raise it to `0.8` if you get too many pings, or lower it to `0.6` if it misses things
- `SELF_REPLIES_PER_POST`: `1` by default (only their first reply to their own post). Set it to `3` if they tend to put the trade further down a thread

## Step 6: Test ping, then first run

1. Go to the **Actions** tab, enable workflows if asked, and open **poll**.
2. Click **Run workflow**, tick **"Only send a test TRADE and VIEW ping to your phone"**, and run it. You should get one sample ping in each ntfy topic, marked TEST PING. This checks your secrets and topics without touching X or Claude.
3. Click **Run workflow** again with the box unticked. That's the real first run.
4. The first run for each account saves its recent posts and replies as context, and reads its last 10 posts once to fill in the dashboard's open trades, views and feed. It sends **no pings** for those, so old posts won't spam you.
5. From then on it runs on the timer. Open any run to see one line per post: which alerts it sent (or `no alert`), plus Claude's full reading, so you can see why.

If a handle is misspelled, the run log shows `@handle: fetch failed` for that account and keeps going with the others.

## Step 7: Tune it (this is where the quality comes from)

**Without a computer:** in **Actions → poll → Run workflow**, tick **"Only run tests/cases.json through Claude"**. When it finishes, open the run and the **Poll accounts and send alerts** step to see PASS or MISS for each case with Claude's reasoning. It costs about $0.30 a run and sends no pings. You can edit `tests/cases.json` and `prompt.md` right on github.com (pencil icon) and run it again.

**On a computer:** you can also run the classifier locally to test the prompt. You need Python 3.10+ and only the Anthropic key:

```
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...        # Windows PowerShell: $env:ANTHROPIC_API_KEY="sk-ant-..."

python bot.py --test "this one is going to be fun" --reply "aped <CA>, small size" --handle lbattlerhino
python bot.py --test "👀" --image "https://pbs.twimg.com/media/....jpg"
python bot.py --test-cases
```

`--test-cases` runs every post in `tests/cases.json` and prints PASS or MISS with Claude's reasoning. Each case has a `text`, an optional `reply` (their first self-reply), and optional `history` (earlier posts) or `biases` (views already recorded). It also says what should ping:
- `"expect_trade": {"direction": "short", "asset": "BTC"}` means a TRADE ping should go out, matching those fields
- `"expect_bias": {"stance": "bearish"}` means a VIEW ping should go out
- Leave both out when it should send nothing (jokes, unrelated posts)

The loop:
1. Paste 20 or so real posts from both accounts into `cases.json`, including jokes, shitposts and sarcasm.
2. Run `--test-cases`. For each MISS, read the reason and add a line to `prompt.md`. How each account talks (slang, how they tag positions, which jokes they repeat) goes in that account's notes, from the dashboard's Accounts tab or in `notes/<handle>.md`.
3. Repeat until it passes, then upload `prompt.md` to the repo.

The long-puts case is paraphrased from Grok's summary, so replace it with the real text. Cases can pin prices with a `prices` list so results don't drift as the market moves.

To check the plumbing without spending anything, run `python -m unittest discover -s tests`.

## Step 8: The dashboard (optional)

A simple page you can open on your phone: who's bullish or bearish on what, who's in a trade right now, the recent calls, and a list to add or remove accounts and write notes for each one.

1. In the repo, go to **Settings → Pages**, and under **Build and deployment → Source** pick **GitHub Actions**.
2. Go to **Actions → dashboard → Run workflow** once. After that it republishes by itself whenever `docs/index.html` changes.
3. Open `https://<your-username>.github.io/x-trade-bot/`. On iPhone, tap Share → **Add to Home Screen** so it opens like an app.

It reads the bot's files straight from the repo and refreshes every minute, so it's never more than a few minutes behind the bot.

**Adding and removing accounts from the page** needs a GitHub token, made once per phone or browser and stored only on that device. The **Accounts** tab walks you through it: a fine-grained token limited to this one repo. Under Permissions, click **+ Add permissions**, pick **Contents** and **Actions**, and set both to **Read and write** (they start as Read-only). Contents is for editing accounts and notes, Actions is for **Check now**. Without a token the page is view-only, and you can still edit `accounts.txt` on github.com.

**Check now** (the ⚡ button at the top) runs the bot right away instead of waiting for its timer, then reloads the page when it's done, usually within a minute or two.

**Teach the bot** (the sparkle button at the top, or "Wrong? Teach the bot" under any call or post): say what it missed or got wrong, and optionally paste the post's link. On its next check the bot turns that into a one or two sentence lesson it reads before every post, and if you linked a post it reads that post again and fixes the board (adds the missed trade or view, or removes a wrong one). Lessons are listed in the Accounts tab, where you can forget one.

**Notifications from the dashboard app:** instead of (or as well as) ntfy, the dashboard can send pings itself, and tapping one opens the app on that account with the call's chart showing.
1. Add one secret, `VAPID_PRIVATE_KEY` (Settings → Secrets and variables → Actions). It's the private half of the key in `VAPID_PUBLIC` in `docs/index.html`; the bot signs every ping with it. To make a new pair, generate a P-256 key and put the private number (base64url) in the secret and the public point in the page.
2. iPhone (iOS 16.4 or newer): open the dashboard in Safari, tap Share → **Add to Home Screen**, then open **Trade Bot** from the home screen. Android: open it in Chrome (installing it is optional).
3. In the app, paste your token in the Accounts tab (the home-screen app on iPhone keeps its own copy), then tap **Turn on** under Notifications and allow them. **Send a test** sends a sample trade and view ping.
4. Optional: untick **View changes too** to get trades only on that phone, or **Also send pings to ntfy** to stop ntfy once you're happy with the app.

Phones that turn on notifications are saved in `push.json`. The addresses there only work with the bot's private key, which lives in the secret. If a phone stops (reinstalled the app, turned notifications off), the dashboard shows it and one tap turns it back on.

**Charts:** trade calls in the dashboard have **Show chart** (a live chart right in the card) and **Open in TradingView** or **Open in DexScreener**. Coins with a contract address use DexScreener; stocks, macro tickers and coins without one use TradingView (coins as the USDT pair). ntfy trade pings get the same button.

**Profiles:** tap any name or avatar on the dashboard to open that account's page: what they think, the trades they're in and have closed, their calls, and their recent posts (trading-only by default, with All and replies a tap away). Profiles have their own link (the page address ending in `#@handle`), so you can bookmark one.

**Crypto, stocks and macro:** every trade and view is tagged with its market. The **All / Crypto / Stocks / Macro** switch at the top of the Board and Calls filters both, and the mood and each account's lean are worked out per market, so someone bearish on stocks and bullish on coins isn't shown as "mixed". Pings for stocks and macro calls end with "· stocks" or "· macro"; crypto pings are unchanged.

**Posts tab:** the latest posts the bot has already read for each account, with what it made of each one. It only shows what the bot saved while reading, so it costs nothing extra. **Trading** (the default) hides posts that aren't about trading or markets; the bot sorts each saved post with one short Claude call per account per run, only when there are new posts. **All** shows everything.

How it tracks things:
- **In a trade** comes from TRADE pings. A long or short opens or replaces the position for that asset, and an exit ping closes it. If they close a trade without posting about it, it stays listed until they post an exit or flip.
- **Closing a trade** gets its own ping: **CLOSED** when they're fully out, **TRIMMED** when they took some off and still hold the rest. Claude is shown their open trades, so "closed it" or "out here" is matched to the right one. The ping says when they got in, how long they held, and, for coins, the price when the bot saw the entry and the exit and how far it moved their way (stocks get no price, rather than a wrong one). Full exits and flips go to **Recently closed** on the board for two weeks.
- **Views** come from what Claude reads in their posts, one per topic (BTC, alts, majors, and so on), with the date the view started. A restated view keeps its original date.
- A newly added account starts with a one-time read of its last 10 posts (with the same deeper look when a post is unclear), so the board isn't empty. Those finds show in the feed marked HISTORY and don't ping you; only new posts do.

**Morning summary:** at the first run after 8am New York time, one ping lists every call from 8pm to 8am (trades, exits, view changes). Nothing is sent after a quiet night, or if the bot doesn't run until after noon. To change the time, add repo variables under **Settings → Secrets and variables → Actions → Variables**: `SUMMARY_TZ` (your time zone, like `Europe/London` or `America/Los_Angeles`) and `SUMMARY_HOUR` (0 to 23).

## Hyperliquid wallets

The bot also follows Hyperliquid wallets listed in `wallets.txt` (one per line: address, then a name). Add and
remove them in the dashboard's **Wallets** tab. Each run reads the wallet's fills from Hyperliquid's public API
(no key needed) and pings when it opens, closes or flips a position or gets liquidated, on main perps,
builder-dex perps (like `xyz:TSLA`) and spot. Adds and trims of 50% or more ping too. The first check of a new
wallet only notes what's open. Tapping a ping opens the wallet's page in the dashboard: PnL over time
(24H, 7D, 30D, YTD, All), open positions, open orders and recent trades, read live from Hyperliquid.

Optional settings (Settings → Secrets and variables → Actions):
- Variable `HL_MIN_USD`: skip positions smaller than this many dollars (default 0, everything).
- Variable `HL_SIZE_CHANGE`: how big an add or trim must be to ping (default 0.5 = 50%, 0 turns them off).
- Secret `NTFY_WALLETS_TOPIC`: send wallet pings to their own ntfy topic instead of the trades one.

The wallet list is public like the rest of this repo.

## Things to know

- **If something breaks:** a run that hits any error (a bad key, an empty credit balance, X being down) shows a red X in the Actions tab and GitHub emails you. Posts it couldn't read are retried on the next run, so nothing is skipped.
- **If GitHub's timer doesn't fire (or runs late):** GitHub's built-in timer is best effort. Runs can start 5 to 30 minutes late, some get skipped when GitHub is busy, and a new repo can wait hours for its first one. A free outside timer fixes it: make a fine-grained token for this repo with only **Actions: Read and write**, then at [cron-job.org](https://cron-job.org) create a job that runs every 5 minutes with method **POST**, URL `https://api.github.com/repos/<you>/x-trade-bot/actions/workflows/poll.yml/dispatches`, headers `Authorization: Bearer <token>`, `Accept: application/vnd.github+json` and `Content-Type: application/json`, and body `{"ref":"main"}`. A test run should return 204. Runs never overlap, so keeping GitHub's timer on as a backup is fine.
- **Delay:** GitHub's timer can run a few minutes late when it's busy, so pings arrive roughly 5 to 10 minutes after the post. For near-instant pings, the same `bot.py` can run in a loop on a $5/month always-on host (Railway, Fly.io) instead.
- **GitHub pauses timers on repos with no activity for 60 days.** The bot commits `state.json` whenever there's a new post, which counts as activity, so this only matters if both accounts go silent for two months.
- **Views are remembered per topic** (crypto market, btc, alts, memecoins, a ticker...) in `state.json`. To make it ping on a view again, delete that entry under `biases`.
- **Prices:** BTC, ETH, SOL, BNB, XRP, DOGE and HYPE come from Coinbase. Any `$CASHTAG` or contract address in a post is looked up on DexScreener. That's how "79k" gets compared to the live price.
- **ntfy limits:** the free ntfy.sh server limits how many messages one internet address can send. GitHub's machines share addresses with other users, so if pings ever stop arriving while the run log says `sent to ntfy`, or it shows `ntfy send failed: 429`, make a free account at [ntfy.sh](https://ntfy.sh), create an access token under **Account**, and add it as the `NTFY_TOKEN` secret. Messages then count against your account instead of the shared address. Paid plans start at $5/month if you ever need more.
- **Field names:** X's docs currently describe new `post.fields` names, while the API has long used `tweet.fields`. The bot tries the old names first and switches automatically if X rejects them. You'll see a line in the run log if that happens.
