"""Watch a few X accounts and ping you when one of them posts a trade or a new market view.

Run once per schedule tick (GitHub Actions cron). State lives in state.json, sent alerts in alerts.jsonl.

  python bot.py                      poll every account once and send alerts
  python bot.py --dry-run            poll and classify, print alerts instead of sending
  python bot.py --test "post text"   classify one pasted post (needs only ANTHROPIC_API_KEY)
       [--reply "their own reply"] [--handle based16z] [--image URL]
  python bot.py --test-cases         run tests/cases.json against the model and show misses
  python bot.py --test-notify        send a sample TRADE and VIEW ping to your notifiers

Also follows Hyperliquid wallets listed in wallets.txt and pings when one opens or closes a position.
"""

import argparse
import base64
import html
import json
import os
import re
import sys
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anthropic
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ROOT = Path(__file__).parent
STATE_PATH = ROOT / "state.json"
ALERTS_PATH = ROOT / "alerts.jsonl"
PUSH_PATH = ROOT / "push.json"  # phones that turned on notifications in the dashboard (the page writes it)
ACCOUNTS_PATH = ROOT / "accounts.txt"
PROMPT_PATH = ROOT / "prompt.md"
NOTES_DIR = ROOT / "notes"  # notes/<handle>.md: what the user knows about how each account posts
FEEDBACK_PATH = ROOT / "feedback.jsonl"  # corrections sent from the dashboard's "Teach the bot" button
LESSONS_DIR = ROOT / "lessons"  # lessons/<handle>.md and lessons/_all.md: written by the bot from corrections
CASES_PATH = ROOT / "tests" / "cases.json"

X_API = "https://api.x.com/2"
MODEL = os.environ.get("MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("EFFORT", "low")
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.7"))
# A first read this far under MIN_CONFIDENCE (or one that asks for more context) gets a second, deeper look.
UNSURE_MARGIN = float(os.environ.get("UNSURE_MARGIN", "0.25"))
CONTEXT_POSTS = int(os.environ.get("CONTEXT_POSTS", "5"))  # own posts shown on the first read
DEEP_CONTEXT_POSTS = int(os.environ.get("DEEP_CONTEXT_POSTS", "15"))  # own posts shown on the deeper look
DEEP_CONTEXT_REPLIES = int(os.environ.get("DEEP_CONTEXT_REPLIES", "10"))  # replies to others on the deeper look
SELF_REPLIES_PER_POST = int(os.environ.get("SELF_REPLIES_PER_POST", "1"))
BACKFILL_POSTS = 10  # when an account is added, its last 10 main posts are read once to fill in the dashboard
BACKFILL_FETCH = 50  # posts and replies fetched to find those 10 main posts
KEEP_POSTS, KEEP_REPLIES, KEEP_THREADS, KEEP_CLOSED = 20, 15, 100, 30
# Morning roundup: at the first run after this hour (local time), one ping listing the night's calls, if any.
SUMMARY_HOUR = int(os.environ.get("SUMMARY_HOUR") or 8)
SUMMARY_TZ = os.environ.get("SUMMARY_TZ") or "America/New_York"
MAX_IMAGES = 4
# Models that accept server-side refusal fallbacks. Haiku does not.
FALLBACK_MODELS = ("claude-opus-5-5", "claude-opus-5", "claude-fable-5-1", "claude-sonnet-5-5")

# Coins priced from Coinbase when a post names them without a cashtag.
MAJORS = {
    "BTC": ["btc", "bitcoin"],
    "ETH": ["eth", "ether", "ethereum"],
    "SOL": ["sol", "solana"],
    "BNB": ["bnb"],
    "XRP": ["xrp"],
    "DOGE": ["doge"],
    "HYPE": ["hyperliquid"],
}

# Which market a trade or view is about, so the dashboard can split someone's crypto calls from their stock calls.
MARKETS = ["crypto", "stocks", "macro"]
MARKET_FIELD = {"type": "string", "enum": MARKETS,
                "description": "crypto (coins, tokens, crypto sectors), stocks (shares, ETFs, indices like SPX or "
                               "QQQ, options on them), or macro (rates, the dollar, commodities, forex, or all "
                               "markets at once)"}

TRADE_SCHEMA = {
    "type": "object",
    "properties": {
        "present": {"type": "boolean"},
        "asset": {"type": "string", "description": "Ticker or name, empty if unknown"},
        "chain": {"type": "string", "description": "solana, base, eth, bnb, other, or empty"},
        "contract_address": {"type": "string"},
        "market": MARKET_FIELD,
        "direction": {"type": "string", "enum": ["long", "short", "exit", "trim"]},
        "structure": {"type": "string", "description": "spot, perp, long puts, long calls, short puts, short calls, or unknown"},
        "entry": {"type": "string", "description": "Entry price or level if given, else empty"},
        "horizon": {"type": "string"},
        "source": {"type": "string", "enum": ["disclosed", "stated", "inferred"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["present", "asset", "market", "chain", "contract_address", "direction", "structure", "entry",
                 "horizon", "source", "confidence", "reason"],
    "additionalProperties": False,
}
BIAS_SCHEMA = {
    "type": "object",
    "properties": {
        "present": {"type": "boolean"},
        "scope": {"type": "string", "description": "Short label: crypto market, btc, alts, memecoins, a ticker..."},
        "market": MARKET_FIELD,
        "stance": {"type": "string", "enum": ["bullish", "bearish", "neutral"]},
        "change": {"type": "string", "enum": ["new", "changed", "restated"]},
        "horizon": {"type": "string"},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["present", "scope", "market", "stance", "change", "horizon", "confidence", "reason"],
    "additionalProperties": False,
}
RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "trade": TRADE_SCHEMA,
        "bias": BIAS_SCHEMA,
        "needs_more_context": {"type": "boolean"},
        "more_context_reason": {"type": "string"},
    },
    "required": ["trade", "bias", "needs_more_context", "more_context_reason"],
    "additionalProperties": False,
}
LESSON_SCHEMA = {
    "type": "object",
    "properties": {
        "lesson": {"type": "string"},
        "applies_to": {"type": "string", "enum": ["this account", "all accounts"]},
    },
    "required": ["lesson", "applies_to"],
    "additionalProperties": False,
}
LESSON_PROMPT = """You maintain the reading rules of a bot that reads traders' posts on X and pings its owner when \
one reveals a trade (a position entered, added to or exited) or a market view (bullish, bearish or neutral on \
something). The owner has flagged something the bot missed or got wrong.

Turn the correction into one lesson the bot will read before every future post: one or two plain sentences, a \
general rule about how to read this account (or posts like this), not a retelling of this one post. Good: "When \
@x says 'loading' under a chart, treat it as a long on the charted asset." Bad: "The post on Oct 8 was a HYPE \
long." Use applies_to "this account" when it's about how this person posts, "all accounts" when it's a general \
reading rule. Don't repeat a rule the bot already has. If the correction only fixes a one-off fact with nothing \
general to learn, return an empty lesson; the bot will still re-read the post."""


# ---------- state ----------

def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"accounts": {}}


def save_state(state, heartbeat=timedelta(hours=1)):
    # updated_at shows on the dashboard that the bot is alive. It's refreshed when anything changed, or
    # hourly on quiet runs, so a quiet run doesn't make a commit every 5 minutes.
    now = datetime.now(timezone.utc)
    old = load_state()
    prev = old.pop("updated_at", "")
    state.pop("updated_at", None)
    same = json.dumps(old, sort_keys=True) == json.dumps(state, sort_keys=True)
    if same and prev and now - datetime.fromisoformat(prev) < heartbeat:
        state["updated_at"] = prev
    else:
        state["updated_at"] = now.isoformat(timespec="seconds")
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def load_accounts():
    handles = []
    for line in ACCOUNTS_PATH.read_text().splitlines():
        line = line.split("#", 1)[0].strip().lstrip("@")
        if line:
            handles.append(line)
    return handles


def new_account(handle):
    # posts: their main posts and self-replies. replies: their replies to other people (context only).
    # threads: per main post, how many self-replies were handled and which alerts already went out.
    # biases: their last recorded view per scope, so view pings only fire on a new or changed view.
    # positions: trades they're in, per asset, from TRADE alerts; an exit alert closes one.
    # closed: trades they've exited, newest last, with how price moved while they were in.
    # reads: per stored post, a one-line verdict of what the bot made of it (the dashboard's Posts tab).
    # trading: per stored post or reply, whether it's about trading or markets (the Posts tab's filter).
    return {"handle": handle, "posts": [], "replies": [], "threads": {}, "biases": {}, "positions": {},
            "closed": [], "reads": {}, "trading": {}}


def slim(p):
    """What's kept of a post: context for later reads, and the dashboard's Posts tab."""
    out = {"id": p["id"], "created_at": p.get("created_at", ""), "text": p["text"]}
    for key in ("reply_to_id", "quoted_text"):
        if p.get(key):
            out[key] = p[key][:500]
    if p.get("images"):
        out["images"] = p["images"][:MAX_IMAGES]
    return out


def verdict(res, alerts):
    """One line for the Posts tab: what the bot made of a post."""
    if not res:
        return "Couldn't read"
    if alerts:
        return " · ".join(f"TRADE {p['direction'].upper()} {p['asset']}" if kind == "trade" else f"VIEW {p['stance']} on {p['scope']}"
                          for kind, _key, p, _prev in alerts)
    t, b, bits = res["trade"], res["bias"], []
    if t["present"]:
        bits.append(f"maybe {t['direction']} {t['asset']} ({t['confidence']:.0%}, too unsure)" if t["confidence"] < MIN_CONFIDENCE
                    else f"{t['direction']} {t['asset']} (already called)")
    if b["present"]:
        bits.append(f"{b['stance']} on {b['scope']} ({b['confidence']:.0%}, too unsure)" if b["confidence"] < MIN_CONFIDENCE
                    else f"{b['stance']} on {b['scope']} (same view as before)")
    return "No call" + (": " + "; ".join(bits) if bits else "")


# ---------- X API ----------

class XClient:
    # X's current docs show "post" names (post.fields, note_post) while the API has long used
    # "tweet" names. Try the long-standing names first and switch once if X rejects them.
    TWEET_FIELDS = {
        "tweet.fields": "created_at,note_tweet,referenced_tweets,conversation_id,in_reply_to_user_id,attachments,author_id",
        "expansions": "attachments.media_keys",
        "media.fields": "type,url,preview_image_url",
    }
    POST_FIELDS = {
        "post.fields": "created_at,note_post,referenced_posts,conversation_id,in_reply_to_user_id,attachments,author_id",
        "expansions": "attachments.media_keys",
        "media.fields": "type,url,preview_image_url",
    }

    def __init__(self, bearer):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {bearer}"
        self.naming = "tweet"

    def _get(self, path, params):
        r = self.s.get(f"{X_API}{path}", params=params, timeout=30)
        if r.status_code == 429:
            reset = int(r.headers.get("x-rate-limit-reset", time.time() + 60))
            raise RuntimeError(f"X rate limit hit, resets at {datetime.fromtimestamp(reset, timezone.utc)}")
        return r

    def _get_posts(self, path, params):
        fields = self.TWEET_FIELDS if self.naming == "tweet" else self.POST_FIELDS
        r = self._get(path, {**params, **fields})
        if r.status_code == 400 and self.naming == "tweet":
            print(f"X rejected tweet.* field names ({r.text[:200]}), retrying with post.* names", file=sys.stderr)
            self.naming = "post"
            return self._get_posts(path, params)
        r.raise_for_status()
        return parse_posts(r.json())

    def user_id(self, handle):
        r = self._get(f"/users/by/username/{handle}", {})
        r.raise_for_status()
        return r.json()["data"]["id"]

    def timeline(self, user_id, since_id=None, until_id=None, max_results=BACKFILL_FETCH):
        """Posts and replies (not reposts), oldest first. Replies are needed to spot self-replies.
        since_id: only newer posts. until_id: only older posts (exclusive)."""
        params = {"exclude": "retweets", "max_results": max_results}
        if since_id:
            params.update(since_id=since_id, max_results=100)
        if until_id:
            params["until_id"] = until_id
        return self._get_posts(f"/users/{user_id}/tweets", params)

    def lookup(self, ids):
        """Fetch specific posts (quoted posts, parents of self-replies) by id."""
        if not ids:
            return {}
        posts = self._get_posts("/tweets", {"ids": ",".join(sorted(ids)[:100])})
        return {p["id"]: p for p in posts}


def full_text(post):
    note = post.get("note_tweet") or post.get("note_post") or {}
    return note.get("text") or post.get("text", "")


def parse_posts(body):
    includes = body.get("includes", {})
    media = {m["media_key"]: m for m in includes.get("media", [])}
    out = []
    for p in body.get("data", []):
        refs = {r["type"]: r["id"] for r in (p.get("referenced_tweets") or p.get("referenced_posts") or [])}
        images = []
        for key in (p.get("attachments") or {}).get("media_keys", []):
            m = media.get(key, {})
            url = m.get("url") or m.get("preview_image_url")
            if url:
                images.append(url)
        out.append({
            "id": p["id"],
            "text": full_text(p),
            "created_at": p.get("created_at", ""),
            "conversation_id": p.get("conversation_id", p["id"]),
            "in_reply_to_user_id": p.get("in_reply_to_user_id", ""),
            "author_id": p.get("author_id", ""),
            "reply_to_id": refs.get("replied_to", ""),
            "quoted_id": refs.get("quoted", ""),
            "images": images,
        })
    return sorted(out, key=lambda p: int(p["id"]))


# ---------- prices ----------

CASHTAG_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,14})\b")
EVM_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
SOL_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")


def find_assets(text):
    """Return (majors, cashtags, contract addresses) mentioned in text."""
    lower = text.lower()
    majors = {sym for sym, words in MAJORS.items() if any(re.search(rf"\b{w}\b", lower) for w in words)}
    tags = {t.upper() for t in CASHTAG_RE.findall(text)}
    majors |= tags & MAJORS.keys()
    tags -= MAJORS.keys()
    addrs = set(EVM_RE.findall(text))
    addrs |= {a for a in SOL_RE.findall(text) if any(c.isdigit() for c in a) and any(c.isupper() for c in a)}
    return majors, tags, addrs


def coinbase_price(sym):
    r = requests.get(f"https://api.coinbase.com/v2/prices/{sym}-USD/spot", timeout=10)
    if r.ok:
        return float(r.json()["data"]["amount"])
    return None


def dexscreener_lookup(query):
    """Best-matching pair for a ticker or contract address. Returns a short description or None."""
    r = requests.get("https://api.dexscreener.com/latest/dex/search", params={"q": query}, timeout=10)
    if not r.ok:
        return None
    pairs = r.json().get("pairs") or []
    if query.startswith("0x") or len(query) > 30:
        pairs = [p for p in pairs if p["baseToken"]["address"].lower() == query.lower()]
    else:
        pairs = [p for p in pairs if p["baseToken"]["symbol"].upper() == query.upper()]
    if not pairs:
        return None
    best = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
    base = best["baseToken"]
    mcap = best.get("marketCap") or best.get("fdv")
    change = (best.get("priceChange") or {}).get("h24")
    parts = [f"{base['symbol']} ({base['name']}) on {best['chainId']}", f"price ${best.get('priceUsd')}"]
    if mcap:
        parts.append(f"mcap ${mcap:,.0f}")
    if change is not None:
        parts.append(f"24h {change}%")
    parts.append(f"CA {base['address']}")
    return ", ".join(parts)


def price_context(text):
    majors, tags, addrs = find_assets(text)
    lines = []
    for sym in sorted(majors):
        try:
            p = coinbase_price(sym)
            if p:
                lines.append(f"{sym}: ${p:,.2f}")
        except requests.RequestException:
            pass
    for q in sorted(tags) + sorted(addrs):
        try:
            info = dexscreener_lookup(q)
            if info:
                lines.append(info)
        except requests.RequestException:
            pass
    return lines


# ---------- classifier ----------
# A "unit" is what gets read together: {"main": post, "reply": their first self-reply or None, "late": bool}.
# late=True means the main post was already handled on an earlier run and only the reply is new.

_client = None


def claude():
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


def unit_text(unit):
    parts = []
    for key in ("main", "reply"):
        p = unit.get(key)
        if p:
            parts += [p["text"], p.get("quoted_text", "")]
    return " ".join(parts)


def unit_images(unit):
    imgs = []
    if not unit.get("late") and unit.get("main"):
        imgs += unit["main"].get("images", [])
    if unit.get("reply"):
        imgs += unit["reply"].get("images", [])
    return imgs[:MAX_IMAGES]


def load_notes(handle):
    path = NOTES_DIR / f"{handle.lower()}.md"
    return path.read_text().strip() if path.exists() else ""


def lesson_file(handle):
    return LESSONS_DIR / f"{handle.lower() if handle else '_all'}.md"


def load_lessons(handle):
    """Lessons for every account, then this account's own."""
    out = []
    for path in (lesson_file(""), lesson_file(handle)):
        if path.exists():
            out += [line[2:].strip() for line in path.read_text().splitlines() if line.startswith("- ")]
    return out


def build_prompt_text(handle, unit, ctx, prices, deep, first_read=None):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    main, reply = unit.get("main"), unit.get("reply")
    lines = [f"Author: @{handle}", f"Now: {now}", ""]
    notes = load_notes(handle)
    if notes:
        lines += [f"Notes about @{handle}:", notes, ""]
    lessons = load_lessons(handle)
    if lessons:
        lines += ["Lessons from the reader's past corrections (follow them):"] + [f"- {x}" for x in lessons] + [""]

    def show(label, p):
        lines.append(f"{label} (posted {p.get('created_at') or 'unknown'}):")
        lines.append(p["text"])
        if p.get("quoted_text"):
            lines.append("It quotes this post:")
            lines.append(p["quoted_text"])
        lines.append("")

    if unit.get("late"):
        lines.append(f"This is @{handle}'s first reply to their own earlier post, which was already processed.")
        already = unit.get("already_alerted") or []
        lines.append("Alerts already sent for that post: " + (", ".join(already) if already else "none"))
        lines.append("Report a trade or bias only if the reply adds or changes something.")
        lines.append("")
        if main:
            show("Their earlier post", main)
        show("Their reply to it", reply)
    else:
        show("Post", main)
        if reply:
            show(f"@{handle}'s first reply to this post", reply)
    if unit_images(unit):
        lines += ["The attached images belong to these posts.", ""]

    lines.append("Live prices for assets mentioned:")
    lines += [f"- {line}" for line in prices] or ["- none found"]
    lines.append("")
    lines.append(f"@{handle}'s open trades on record (asset: direction, since):")
    open_trades = (ctx.get("positions") or {}).values()
    lines += [f"- {p.get('asset') or '?'}: {p.get('direction', '?')}"
              f"{'' if p.get('structure') in (None, '', 'spot', 'unknown') else ' (' + p['structure'] + ')'}"
              f" (since {(p.get('since') or '?')[:10]})" for p in open_trades] or ["- none recorded"]
    lines.append("")
    lines.append(f"@{handle}'s recorded views (scope: stance, since):")
    views = ctx.get("biases") or {}
    lines += [f"- {v['scope']}: {v['stance']} (since {v.get('since', '?')})" for v in views.values()] or ["- none recorded yet"]
    lines.append("")
    shown = {p["id"] for p in (main, reply) if p}
    posts = [h for h in ctx.get("posts", []) if h["id"] not in shown]
    posts = posts[-(DEEP_CONTEXT_POSTS if deep else CONTEXT_POSTS):]
    lines.append(f"@{handle}'s recent posts, oldest first:")
    lines += [f"- [{h.get('created_at', '')}] {h['text']}" for h in posts] or ["- none stored yet"]
    if deep:
        lines.append("")
        lines.append(f"@{handle}'s recent replies to other people, oldest first:")
        replies = ctx.get("replies", [])[-DEEP_CONTEXT_REPLIES:]
        lines += [f"- [{h.get('created_at', '')}] {h['text']}" for h in replies] or ["- none stored yet"]
        lines.append("")
        lines.append("This is a second, deeper look. Your first read was unsure:")
        lines.append(json.dumps(first_read))
        lines.append("Decide again using the extra history above.")
    return "\n".join(lines)


def call_model(text, images):
    content = [{"type": "image", "source": {"type": "url", "url": u}} for u in images]
    content.append({"type": "text", "text": text})
    kwargs = dict(
        model=MODEL,
        max_tokens=4000,
        system=PROMPT_PATH.read_text(),
        messages=[{"role": "user", "content": content}],
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": RESULT_SCHEMA}},
    )
    if MODEL in FALLBACK_MODELS:
        kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        resp = claude().beta.messages.create(**kwargs)
    except anthropic.BadRequestError:
        if not images:
            raise
        # Most likely an image URL that couldn't be fetched. Read the text alone rather than miss the post.
        return call_model(text, [])
    if resp.stop_reason == "refusal":
        return None
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def is_unsure(res):
    if res["needs_more_context"]:
        return True
    return any(
        part["present"] and MIN_CONFIDENCE - UNSURE_MARGIN <= part["confidence"] < MIN_CONFIDENCE
        for part in (res["trade"], res["bias"])
    )


def classify(handle, unit, ctx, prices=None):
    """Read a post (plus their first self-reply, if any). Takes a deeper look when unsure."""
    if prices is None:
        prices = price_context(unit_text(unit))
    images = unit_images(unit)
    res = call_model(build_prompt_text(handle, unit, ctx, prices, deep=False), images)
    if res and is_unsure(res):
        print(f"  unsure on first read ({res['more_context_reason'] or 'borderline confidence'}), taking a deeper look")
        deeper = call_model(build_prompt_text(handle, unit, ctx, prices, deep=True, first_read=res), images)
        if deeper:
            deeper["deeper_look"] = True
            res = deeper
    if res:
        res["prices"] = prices
    return res


def trade_key(t):
    return f"trade:{(t['asset'] or '?').upper()}:{t['direction']}"


def bias_key(b):
    return f"bias:{b['scope'].lower()}:{b['stance']}"


def decide(res, biases, already=()):
    """Turn a model result into alerts: [(kind, key, part, previous_view)]."""
    if not res:
        return []
    out = []
    t, b = res["trade"], res["bias"]
    trade_on = t["present"] and t["confidence"] >= MIN_CONFIDENCE
    if trade_on and trade_key(t) not in already:
        out.append(("trade", trade_key(t), t, None))
    if b["present"] and b["confidence"] >= MIN_CONFIDENCE:
        prev = biases.get(b["scope"].lower())
        changed = prev is None or prev["stance"] != b["stance"]
        same_as_trade = trade_on and b["scope"].lower() == (t["asset"] or "").lower()
        if changed and not same_as_trade and bias_key(b) not in already:
            out.append(("bias", bias_key(b), b, prev))
    return out


def record_bias(biases, b, post):
    if not (b["present"] and b["confidence"] >= MIN_CONFIDENCE):
        return
    scope = b["scope"].lower()
    prev = biases.get(scope)
    since = prev["since"] if prev and prev["stance"] == b["stance"] else (post.get("created_at") or "")[:10]
    biases[scope] = {"scope": b["scope"], "stance": b["stance"], "market": b.get("market", ""), "since": since,
                     "post_id": post["id"], "updated_at": post.get("created_at", ""), "reason": b["reason"]}


def split_assets(asset):
    """'NVDA, SOXL, MU' is three positions. 'ETH/BTC' stays one (a pair)."""
    return [a.strip() for a in re.split(r",|&|\band\b", asset or "") if a.strip()]


def asset_price(asset, chain="", ca="", prices=()):
    """Current USD price of a coin, or None. Majors come from Coinbase, other tokens from DexScreener by
    contract address, or by ticker on the trade's chain. Stocks and anything else get None rather than a
    guess, since a ticker alone can match an unrelated token. Uses the post's price lines when they have it."""
    sym = (asset or "").upper().lstrip("$")
    dex_chain = DEXSCREENER_CHAINS.get((chain or "").lower())
    if sym in MAJORS:
        line = next((x for x in prices if x.startswith(f"{sym}: $")), None)
        try:
            return float(line.split("$")[1].replace(",", "")) if line else coinbase_price(sym)
        except (requests.RequestException, KeyError, ValueError):
            return None
    if ca:
        match = lambda x: f"CA {ca}".lower() in x.lower()
        query = ca
    elif sym and dex_chain:
        match = lambda x: x.upper().startswith(f"{sym} (") and f" on {dex_chain}," in x
        query = sym
    else:
        return None
    line = next((x for x in prices if match(x)), None)
    if line is None:
        try:
            line = dexscreener_lookup(query)
        except requests.RequestException:
            return None
    m = re.search(r"price \$([0-9.eE+-]+)", line or "") if line and match(line) else None
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def move_pct(direction, open_price, close_price):
    """How far price moved in the trader's favour while they were in, in percent."""
    if not (open_price and close_price):
        return None
    raw = (close_price / open_price - 1) * 100
    return round(-raw if direction == "short" else raw, 1)


def record_position(positions, t, post, url, prices=None):
    """Keep the account's open trades: long/short opens or flips a position, exit closes it, trim (taking
    some off) leaves it open. Returns what an exit or trim ended, for the alert and the closed list.

    Pass the post's live prices (new posts) to note the price at entry and exit. History reads and re-reads
    leave them out: today's price says nothing about an old post."""
    assets = split_assets(t["asset"])
    live = prices is not None and t.get("market", "crypto") == "crypto"  # stocks aren't priced, see asset_price
    ended = []

    def end(was, asset, how):
        ca = was.get("contract_address") or (t["contract_address"] if len(assets) <= 1 else "")
        price = asset_price(asset, was.get("chain") or t["chain"], ca, prices) if live else None
        ended.append({
            "asset": was.get("asset") or asset, "direction": was.get("direction", ""),
            "market": was.get("market") or t.get("market", ""),
            "structure": was.get("structure", ""), "opened": was.get("since", ""), "open_url": was.get("url", ""),
            "open_price": was.get("open_price"), "closed": post.get("created_at", ""), "close_url": url,
            "close_price": price, "move": move_pct(was.get("direction"), was.get("open_price"), price),
            "partial": how == "trim", "flipped": how == "flip",
        })

    for asset in assets or [t["contract_address"] or "?"]:
        key = asset.upper()
        if t["direction"] == "exit":
            end(positions.pop(key, None) or {}, asset, "exit")
            continue
        if t["direction"] == "trim":
            end(positions.get(key) or {}, asset, "trim")
            continue
        held = positions.get(key)
        if held and held["direction"] != t["direction"]:
            end(held, asset, "flip")
            held = None
        ca = t["contract_address"] if len(assets) <= 1 else ""
        positions[key] = {
            "asset": asset if assets else t["asset"], "direction": t["direction"], "structure": t["structure"],
            "market": t.get("market", ""),
            "entry": t["entry"] if len(assets) <= 1 else "", "horizon": t["horizon"], "chain": t["chain"],
            "contract_address": ca, "confidence": t["confidence"], "reason": t["reason"],
            "since": post.get("created_at", ""), "post_id": post["id"], "url": url,
            "last_seen": post.get("created_at", ""),  # last time they posted about it (the board fades old ones)
            "open_price": asset_price(asset, t["chain"], ca, prices) if live and not held else None,
        }
        if held:  # adding to a trade they're already in: keep when they first got in, and at what price
            positions[key].update(since=held.get("since", ""), open_price=held.get("open_price"))
    return ended


def add_closed(acct, ended):
    """Full exits go on the account's closed list (the dashboard's "Recently closed")."""
    closed = acct.setdefault("closed", []) + [e for e in ended if not e["partial"]]
    acct["closed"] = sorted(closed, key=lambda e: e.get("closed") or "")[-KEEP_CLOSED:]


def fmt_price(p):
    return f"${p:,.2f}" if p >= 1 else f"${p:.4g}"


def held_for(start, end):
    try:
        secs = (datetime.fromisoformat(end.replace("Z", "+00:00")) - datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds()
    except (ValueError, AttributeError):
        return ""
    if secs < 0:
        return ""
    days, hours = int(secs // 86400), int(secs % 86400 // 3600)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    return f"{hours}h" if hours else f"{int(secs // 60)}m"


def ended_lines(ended):
    """One plain line per trade an exit or trim ended: when it was opened, how long, how price moved."""
    out = []
    for e in ended:
        bits = [e["asset"] + (f" {e['direction']}" if e["direction"] else "")]
        if e["opened"]:
            bits.append(f"opened {e['opened'][:10]}")
            held = held_for(e["opened"], e["closed"])
            if held:
                bits.append(f"held {held}")
        else:
            bits.append("entry not seen by the bot")
        if e["open_price"] and e["close_price"]:
            bits.append(f"{fmt_price(e['open_price'])} → {fmt_price(e['close_price'])} ({e['move']:+.1f}% their way)")
        elif e["close_price"]:
            bits.append(f"now {fmt_price(e['close_price'])}")
        if e["partial"]:
            bits.append("still in")
        out.append(("Flipped from " if e.get("flipped") else "") + " · ".join(bits))
    return out


# ---------- notifiers ----------

def alert_title(kind, handle, part, prev=None):
    if kind == "trade" and part["direction"] in ("exit", "trim"):
        # prev: the trades this ended, so the title can say which side they were on.
        sides = {e["direction"] for e in prev or [] if e["direction"]}
        side = f" {sides.pop()}" if len(sides) == 1 else ""
        word = "CLOSED" if part["direction"] == "exit" else "TRIMMED"
        return f"{word} · @{handle}: {part['asset'] or '?'}{side}{market_tag(part)}"
    if kind == "trade":
        struct = f" ({part['structure']})" if part["structure"] not in ("", "spot", "unknown") else ""
        return f"TRADE · @{handle}: {part['direction'].upper()} {part['asset'] or '?'}{struct}{market_tag(part)}"
    return f"VIEW · @{handle}: {part['stance'].upper()} on {part['scope']}{market_tag(part)}"


def market_tag(part):
    """Crypto is the usual case, so only stock and macro calls get a label."""
    return f" · {part['market']}" if part.get("market") in ("stocks", "macro") else ""


def unit_post_text(unit):
    parts = []
    if unit.get("main") and not unit.get("late"):
        parts.append(unit["main"]["text"])
    if unit.get("reply"):
        parts.append(f"↳ their reply: {unit['reply']['text']}")
    return "\n\n".join(parts)


COLORS = {"long": 0x2ECC71, "short": 0xE74C3C, "exit": 0xF1C40F,
          "bullish": 0x27AE60, "bearish": 0xC0392B, "neutral": 0x95A5A6}


def discord_payload(kind, handle, unit, part, prev, prices, url):
    fields = []
    if kind == "trade":
        fields.append({"name": "Confidence", "value": f"{part['confidence']:.2f} ({part['source']})", "inline": True})
        if part["entry"]:
            fields.append({"name": "Entry", "value": part["entry"], "inline": True})
        if part["horizon"]:
            fields.append({"name": "Horizon", "value": part["horizon"], "inline": True})
        if part["contract_address"]:
            fields.append({"name": "CA", "value": f"`{part['contract_address']}` {part['chain']}".strip(), "inline": False})
        if prev:
            fields.append({"name": "Trade", "value": "\n".join(ended_lines(prev))[:1000], "inline": False})
    else:
        was = f"was {prev['stance']} since {prev['since']}" if prev else "first recorded view"
        fields.append({"name": "Change", "value": was, "inline": True})
        fields.append({"name": "Confidence", "value": f"{part['confidence']:.2f}", "inline": True})
        if part["horizon"]:
            fields.append({"name": "Horizon", "value": part["horizon"], "inline": True})
    if prices:
        fields.append({"name": "Prices at alert", "value": "\n".join(prices)[:1000], "inline": False})
    fields.append({"name": "Post", "value": unit_post_text(unit)[:1000] or "(no text)", "inline": False})
    color = COLORS.get(part.get("direction") or part.get("stance"), 0x95A5A6)
    return {
        "username": "X Trade Bot",
        "embeds": [{"title": alert_title(kind, handle, part, prev)[:250], "url": url,
                    "description": part["reason"][:2000], "color": color, "fields": fields}],
    }


def send_discord(hook, payload):
    for _ in range(3):
        r = requests.post(hook, json=payload, timeout=15)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)))
            continue
        r.raise_for_status()
        return


DEXSCREENER_CHAINS = {"solana": "solana", "base": "base", "eth": "ethereum", "ethereum": "ethereum",
                      "bnb": "bsc", "bsc": "bsc"}


def alert_body(kind, part, prev, unit):
    """Plain-text body for phone notifications: the reason, the key facts, then the post."""
    facts = []
    if kind == "trade":
        facts.append(f"Confidence {part['confidence']:.2f} ({part['source']})")
        if part["entry"]:
            facts.append(f"Entry {part['entry']}")
        if part["horizon"]:
            facts.append(f"Horizon {part['horizon']}")
        if part["contract_address"]:
            facts.append(f"CA {part['contract_address']} {part['chain']}".strip())
        if prev:
            return f"{part['reason']}\n" + "\n".join(ended_lines(prev)) + f"\n{' · '.join(facts)}\n\n{unit_post_text(unit)}"
    else:
        facts.append(f"Was {prev['stance']} since {prev['since']}" if prev else "First recorded view on this")
        facts.append(f"Confidence {part['confidence']:.2f}")
        if part["horizon"]:
            facts.append(f"Horizon {part['horizon']}")
    return f"{part['reason']}\n{' · '.join(facts)}\n\n{unit_post_text(unit)}"


def send_ntfy(kind, part, title, body, url, images, app=""):
    """Tapping the ping opens the dashboard on that account (app), with the post a button away."""
    env = os.environ
    topic = (env.get("NTFY_VIEWS_TOPIC") if kind == "bias" else None) or env["NTFY_TOPIC"]
    up = (part.get("direction") or part.get("stance")) in ("long", "bullish")
    actions = [{"action": "view", "label": "Open post", "url": url, "clear": True}]
    chain = DEXSCREENER_CHAINS.get((part.get("chain") or "").lower())
    if kind == "trade" and part.get("contract_address") and chain:
        actions.append({"action": "view", "label": "Chart",
                        "url": f"https://dexscreener.com/{chain}/{part['contract_address']}"})
    elif kind == "trade" and tradingview_url(part):
        actions.append({"action": "view", "label": "TradingView", "url": tradingview_url(part)})
    msg = {
        "topic": topic,
        "title": title,
        "message": body.encode()[:3500].decode(errors="ignore"),  # ntfy caps messages at 4,096 bytes
        "click": app or url,
        "priority": 4 if kind == "trade" else 3,
        "tags": [{"exit": "checkered_flag", "trim": "scissors"}.get(part.get("direction"))
                 or ("chart_with_upwards_trend" if up else "chart_with_downwards_trend")],
        "actions": actions,
    }
    if images:
        msg["attach"] = images[0]  # shows the chart in the notification
    headers = {"Authorization": f"Bearer {env['NTFY_TOKEN']}"} if env.get("NTFY_TOKEN") else {}
    requests.post(env.get("NTFY_SERVER") or "https://ntfy.sh", json=msg, headers=headers, timeout=15).raise_for_status()


# ---------- notifications from the dashboard app (Web Push) ----------
# The dashboard is a home-screen web app. A phone that turns on notifications there is saved in push.json,
# and the bot sends to it directly: payloads are encrypted for that phone (RFC 8291) and signed with the
# VAPID_PRIVATE_KEY secret (RFC 8292), so the saved addresses are useless to anyone without that key.

PUSH_GONE = set()  # addresses the push service says no longer work; kept in state["push_gone"]


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def push_config():
    try:
        return json.loads(PUSH_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def ntfy_on():
    """The dashboard can switch ntfy off once the app's own notifications are on."""
    return push_config().get("ntfy", True) is not False


def push_devices(kind=None):
    devices = (push_config().get("devices") or {}).values()
    return [d for d in devices if isinstance(d, dict) and (d.get("sub") or {}).get("endpoint")
            and d["sub"]["endpoint"] not in PUSH_GONE and (kind != "bias" or d.get("views", True))]


def push_encrypt(payload, p256dh, auth):
    """aes128gcm Web Push encryption for one phone's keys."""
    ua_pub = unb64u(p256dh)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    key = ec.generate_private_key(ec.SECP256R1())
    as_pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    hkdf = lambda salt, ikm, info, n: HKDF(algorithm=hashes.SHA256(), length=n, salt=salt, info=info).derive(ikm)
    ikm = hkdf(unb64u(auth), key.exchange(ec.ECDH(), ua_key), b"WebPush: info\x00" + ua_pub + as_pub, 32)
    salt = os.urandom(16)
    cek = hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    return salt + struct.pack(">I", 4096) + bytes([len(as_pub)]) + as_pub + AESGCM(cek).encrypt(nonce, payload + b"\x02", None)


def vapid_auth(endpoint, private_key):
    """Authorization header proving the ping comes from this bot (the page subscribed with its public key)."""
    key = ec.derive_private_key(int.from_bytes(unb64u(private_key), "big"), ec.SECP256R1())
    pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    u = urlparse(endpoint)
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                              "sub": dashboard_url() or "https://github.com"}).encode())
    r, s = decode_dss_signature(key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    return f"vapid t={head}.{claims}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, k={b64u(pub)}"


def send_push(devices, title, body, url, tag=""):
    """Send one notification to each phone. Raises if none of them took it."""
    payload = json.dumps({"title": title, "body": body.encode()[:900].decode(errors="ignore"), "url": url,
                          "tag": tag, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}).encode()
    sent, errors = 0, []
    for d in devices:
        sub = d["sub"]
        try:
            res = requests.post(sub["endpoint"], data=push_encrypt(payload, sub["keys"]["p256dh"], sub["keys"]["auth"]),
                                headers={"Authorization": vapid_auth(sub["endpoint"], os.environ["VAPID_PRIVATE_KEY"]),
                                         "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                                         "TTL": "86400", "Urgency": "high"}, timeout=15)
        except (requests.RequestException, KeyError, ValueError) as e:
            errors.append(f"{d.get('name') or 'phone'}: {e}")
            continue
        if res.status_code in (404, 410):
            PUSH_GONE.add(sub["endpoint"])  # turned off or reinstalled; the dashboard shows it as stopped
            errors.append(f"{d.get('name') or 'phone'}: no longer subscribed")
        elif res.status_code >= 300:
            errors.append(f"{d.get('name') or 'phone'}: HTTP {res.status_code} {res.text[:200]}")
        else:
            sent += 1
    for e in errors:
        print(f"  app push: {e}", file=sys.stderr)
    if not sent:
        raise requests.RequestException("; ".join(errors) or "no phones")


def remember_push_gone(state):
    live = {d["sub"]["endpoint"] for d in (push_config().get("devices") or {}).values()
            if isinstance(d, dict) and (d.get("sub") or {}).get("endpoint")}
    gone = sorted(PUSH_GONE & live)
    if gone:
        state["push_gone"] = gone
    else:
        state.pop("push_gone", None)


# TradingView chart for a trade, when it's a stock, a macro ticker, or a coin without a contract address
# (those open on DexScreener instead).
TV_MACRO = {"gold": "TVC:GOLD", "xau": "TVC:GOLD", "silver": "TVC:SILVER", "oil": "TVC:USOIL", "wti": "TVC:USOIL",
            "dxy": "TVC:DXY", "dollar": "TVC:DXY", "us10y": "TVC:US10Y", "10y": "TVC:US10Y", "spx": "SP:SPX",
            "s&p": "SP:SPX", "s&p 500": "SP:SPX", "nasdaq": "NASDAQ:NDX", "vix": "TVC:VIX"}


def tradingview_url(part):
    asset = (part.get("asset") or "").strip()
    if not asset or part.get("contract_address"):
        return ""
    market = part.get("market", "crypto")
    if asset.lower() in TV_MACRO:
        symbol = TV_MACRO[asset.lower()]
    else:
        m = re.search(r"\(\$?([A-Za-z0-9]{1,10})\)", asset) or re.match(r"\$?([A-Za-z0-9.]{1,10})\b", asset)
        if not m:
            return ""
        ticker = m.group(1).upper()
        symbol = ticker if market != "crypto" else ticker if ticker.endswith(("USD", "USDT")) else f"{ticker}USDT"
    return f"https://www.tradingview.com/chart/?symbol={requests.utils.quote(symbol, safe=':')}"


def send_telegram(token, chat_id, title, body, url):
    text = f"<b>{html.escape(title)}</b>\n{html.escape(body[:3500])}\n\n{url}"
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
        "chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True,
    }, timeout=15).raise_for_status()


def notify(kind, handle, unit, part, prev, prices, dry_run=False, log=True):
    """Send one alert to every notifier that's configured. A failed send is logged, not fatal."""
    target = unit["reply"] if unit.get("late") else unit["main"]
    url = f"https://x.com/{handle}/status/{target['id']}"
    app = app_link(handle, target["id"])
    title = alert_title(kind, handle, part, prev)
    body = alert_body(kind, part, prev, unit)
    payload = discord_payload(kind, handle, unit, part, prev, prices, url)
    if dry_run:
        print(f"{title}\n{body}\n")
        return
    env = os.environ
    hook = (env.get("DISCORD_BIAS_WEBHOOK_URL") if kind == "bias" else None) or env.get("DISCORD_WEBHOOK_URL")
    senders = []
    if env.get("NTFY_TOPIC") and ntfy_on():
        senders.append(("ntfy", lambda: send_ntfy(kind, part, title, body, url, unit_images(unit), app)))
    devices = push_devices(kind) if env.get("VAPID_PRIVATE_KEY") else []
    if devices:
        senders.append(("app", lambda: send_push(devices, title, body, app or url, target["id"])))
    if hook:
        senders.append(("discord", lambda: send_discord(hook, payload)))
    if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
        senders.append(("telegram", lambda: send_telegram(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], title, body, url)))
    if not senders:
        print("  no notifier configured (turn on notifications in the dashboard, or set NTFY_TOPIC, "
              "DISCORD_WEBHOOK_URL or TELEGRAM_*)", file=sys.stderr)
    sent = 0
    for name, send in senders:
        try:
            send()
            sent += 1
            print(f"  sent to {name}")
        except requests.RequestException as e:
            print(f"  {name} send failed: {e}", file=sys.stderr)
    if not log:
        return sent
    log_alert(kind, handle, unit, part, prices, **({"ended": prev} if kind == "trade" and prev else {}))
    return sent


def log_alert(kind, handle, unit, part, prices, **extra):
    """Append to alerts.jsonl, which the dashboard's feed reads."""
    target = unit["reply"] if unit.get("late") else unit["main"]
    with ALERTS_PATH.open("a") as f:
        f.write(json.dumps({"sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "kind": kind, "handle": handle, "url": f"https://x.com/{handle}/status/{target['id']}",
                            "post": unit_post_text(unit), "prices": prices, **part, **extra}) + "\n")


# ---------- Hyperliquid wallets ----------
# wallets.txt lists Hyperliquid wallets to follow (the dashboard's Wallets tab edits it). Each run reads
# their fills since the last run from Hyperliquid's public info API (no key needed) and pings when one
# opens, closes or flips a position, or gets liquidated. Big adds and trims ping too (HL_SIZE_CHANGE).
# Fills say what the position was before each one (startPosition), so a position opened and closed
# between two runs still pings both ways, and perps on builder dexes (xyz:TSLA) and spot buys are covered.

HL_API = "https://api.hyperliquid.xyz/info"
WALLETS_PATH = ROOT / "wallets.txt"  # the page writes it: "0xaddress  label"
WALLET_EVENTS_PATH = ROOT / "wallets.jsonl"  # the bot writes it: every wallet ping, for the dashboard
HL_MIN_USD = float(os.environ.get("HL_MIN_USD") or 0)  # skip positions smaller than this (USD), 0 = all
HL_SIZE_CHANGE = float(os.environ.get("HL_SIZE_CHANGE") or 0.5)  # adds/trims this big (0.5 = 50%) ping too; 0 = never
HL_DUST_USD = 1.0  # a position worth less than this counts as flat
KEEP_WALLET_CLOSED = 30


def load_wallets():
    """[(address lowercase, label)] from wallets.txt. Lines are "0xaddress label", # starts a comment."""
    out, seen = [], set()
    if not WALLETS_PATH.exists():
        return out
    for line in WALLETS_PATH.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r"(0x[0-9a-fA-F]{40})\b\s*(.*)", line)
        if m and m.group(1).lower() not in seen:
            seen.add(m.group(1).lower())
            out.append((m.group(1).lower(), m.group(2).strip()))
    return out


def short_addr(addr):
    return f"{addr[:6]}…{addr[-4:]}"


def wallet_name(addr, label):
    return label or short_addr(addr)


def hyperdash_url(addr):
    return f"https://hyperdash.com/trader/{addr}"


def hl_trade_url(coin):
    return f"https://app.hyperliquid.xyz/trade/{requests.utils.quote(coin, safe=':')}"


def hl_info(body, retries=2):
    for attempt in range(retries + 1):
        r = requests.post(HL_API, json=body, timeout=20)
        if r.status_code == 429 and attempt < retries:
            time.sleep(2 + attempt * 3)
            continue
        r.raise_for_status()
        return r.json()


_SPOT_NAMES = None


def spot_names():
    """Spot fills name the pair by index ("@107"); map those to the token's name (HYPE)."""
    global _SPOT_NAMES
    if _SPOT_NAMES is None:
        _SPOT_NAMES = {}
        try:
            meta = hl_info({"type": "spotMeta"})
            tokens = {t["index"]: t["name"] for t in meta.get("tokens", [])}
            for pair in meta.get("universe", []):
                base = tokens.get((pair.get("tokens") or [None])[0])
                if base:
                    _SPOT_NAMES[pair["name"]] = base
                    _SPOT_NAMES[f"@{pair.get('index')}"] = base
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            print(f"hyperliquid: spot names unavailable: {e}", file=sys.stderr)
    return _SPOT_NAMES


def is_spot(coin):
    return coin.startswith("@") or "/" in coin


def coin_name(coin):
    """How a coin reads in a ping: BTC, xyz:TSLA, or HYPE (spot)."""
    if is_spot(coin):
        return spot_names().get(coin) or coin.split("/")[0]
    return coin


_PERP_DEXES = None


def perp_dexes():
    """"" (the main dex) plus every builder dex, such as xyz for stocks."""
    global _PERP_DEXES
    if _PERP_DEXES is None:
        try:
            _PERP_DEXES = [""] + [d["name"] for d in hl_info({"type": "perpDexs"}) if d and d.get("name")]
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            print(f"hyperliquid: dex list unavailable, main dex only: {e}", file=sys.stderr)
            return [""]
    return _PERP_DEXES


def wallet_fills(addr, since_ms):
    """Fills since since_ms, oldest first. Partial fills of one order in the same moment come merged."""
    fills, start, seen = [], since_ms, set()
    for _ in range(5):  # 2000 fills a page; more than that in one run is a market maker, not a trader
        page = hl_info({"type": "userFillsByTime", "user": addr, "startTime": start, "aggregateByTime": True})
        new = [f for f in page if (f.get("tid"), f.get("hash"), f.get("oid"), f.get("time")) not in seen]
        for f in new:
            seen.add((f.get("tid"), f.get("hash"), f.get("oid"), f.get("time")))
        fills += new
        if len(page) < 2000 or not new:
            break
        start = max(f["time"] for f in page)
    return sorted(fills, key=lambda f: f["time"])


def wallet_positions(addr, dexes=("",)):
    """Open perp positions now: {coin: {...}} plus account value, from clearinghouseState (one call per dex)."""
    out, value = {}, 0.0
    for dex in dexes:
        body = {"type": "clearinghouseState", "user": addr}
        if dex:
            body["dex"] = dex
        st = hl_info(body) or {}
        value += float((st.get("marginSummary") or {}).get("accountValue") or 0)
        for ap in st.get("assetPositions", []):
            p = ap.get("position") or {}
            szi = float(p.get("szi") or 0)
            if not szi:
                continue
            lev = p.get("leverage") or {}
            out[p["coin"]] = {
                "size": szi, "side": "long" if szi > 0 else "short",
                "entry": float(p.get("entryPx") or 0), "value": abs(float(p.get("positionValue") or 0)),
                "upnl": float(p.get("unrealizedPnl") or 0),
                "lev": lev.get("value"), "margin": lev.get("type", ""),
                "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
            }
    return out, value


def fill_signed(f):
    return float(f["sz"]) * (1 if f.get("side") == "B" else -1)


def avg_px(fills):
    size = sum(float(f["sz"]) for f in fills)
    return sum(float(f["px"]) * float(f["sz"]) for f in fills) / size if size else 0.0


def wallet_events(fills):
    """Turn one run's fills into position changes, per coin in the order they happened.

    Each event: {coin, what: open|close|add|trim, side, size, value, px, pnl, liquidated, time, start, end}.
    A flip is a close then an open. A position opened and closed between two runs gives both."""
    events, by_coin = [], {}
    for f in fills:
        by_coin.setdefault(f["coin"], []).append(f)
    for coin, cf in by_coin.items():
        spot = is_spot(coin)
        px_now = float(cf[-1]["px"])
        flat = lambda size: abs(size) * px_now < HL_DUST_USD
        pos = float(cf[0].get("startPosition") or 0)
        leg, fresh, leg_start = [], flat(pos), pos  # fills since this position opened (or since the run began)

        def emit(what, start, end, used, extra=0.0):
            side = "long" if (start or end) > 0 else "short"
            size = sum(float(x["sz"]) for x in used) - extra if used else abs(end - start)
            size = abs(end - start) if what in ("open", "add") else size
            px = avg_px(used) or px_now
            events.append({
                "coin": coin, "what": what, "side": side, "size": size, "value": size * px, "px": px,
                "pnl": sum(float(x.get("closedPnl") or 0) for x in used) if what in ("close", "trim") else 0.0,
                "liquidated": any(x.get("liquidation") for x in used) and what in ("close", "trim"),
                "time": (used or cf)[-1]["time"], "start": start, "end": end, "spot": spot})

        def same_way(x, sign):
            return (fill_signed(x) > 0) == (sign > 0)

        for f in cf:
            before = pos
            after = pos + fill_signed(f)
            if spot:
                after = max(after, 0.0)
            if flat(before) and not flat(after):  # opened from flat
                leg, fresh = [f], True
            elif not flat(before) and (flat(after) or (before > 0) != (after > 0)):  # closed, or flipped
                if fresh:
                    emit("open", 0.0, before, [x for x in leg if same_way(x, before)])
                closing = [x for x in leg if not same_way(x, before)] + [f]
                flipped = not flat(after)
                # On a flip the last fill both closes and opens; only the closing part counts here.
                emit("close", leg_start if not fresh else before, 0.0, closing,
                     extra=abs(after) if flipped else 0.0)
                leg, fresh, leg_start = ([f], True, 0.0) if flipped else ([], True, 0.0)
            else:
                leg.append(f)
            pos = after
        if leg and not flat(pos):  # still in: a fresh open, or an add/trim to one held before the run
            if fresh:
                emit("open", 0.0, pos, [x for x in leg if same_way(x, pos)])
            elif abs(pos) > abs(leg_start):
                emit("add", leg_start, pos, [x for x in leg if same_way(x, pos)])
            elif abs(pos) < abs(leg_start):
                emit("trim", leg_start, pos, [x for x in leg if not same_way(x, pos)])
    return sorted(events, key=lambda e: e["time"])


def usd(v):
    a = abs(v)
    s = f"${a / 1e6:.2f}M" if a >= 1e6 else f"${a / 1e3:.1f}K" if a >= 1e3 else f"${a:,.0f}"
    return ("-" if v < 0 else "") + s


def px_str(p):
    return f"${p:,.2f}" if p >= 1 else f"${p:.4g}"


def wallet_ping_text(name, e, pos=None, held=""):
    """Title and body for one event, laid out like Hyperdash's alerts:
        ZEC 10x perp
        🟢 solanadoomer opened a $3.23M LONG at $645.41
    pos: the position's details (leverage) from the exchange, or from before it closed."""
    coin = coin_name(e["coin"])
    short = coin.split(":", 1)[-1]  # xyz:SP500 reads as SP500
    side = e["side"].upper()
    lev = (pos or {}).get("lev")
    title = f"{short} spot" if e["spot"] else f"{short} {lev}x perp" if lev else f"{short} perp"
    dot = "💀" if e["liquidated"] else "🟢" if e["side"] == "long" else "🔴"
    at = f"at {px_str(e['px'])}"
    pnl = f" · PnL {'+' if e['pnl'] >= 0 else '-'}{usd(abs(e['pnl']))}" if e["what"] in ("close", "trim") and not e["spot"] else ""
    if e["spot"]:
        verb = {"open": "bought", "add": "bought", "trim": "sold", "close": "sold all their"}[e["what"]]
        line = f"{name} {verb} {usd(e['value'])} {at}" if e["what"] != "close" else f"{name} sold all their {short}, {usd(e['value'])} {at}"
    elif e["liquidated"]:
        line = f"{name} got liquidated on {usd(e['value'])} of their {side} {at}{pnl}"
    elif e["what"] == "open":
        line = f"{name} opened a {usd(e['value'])} {side} {at}"
    elif e["what"] == "add":
        line = f"{name} added {usd(e['value'])} to their {side} {at}"
    elif e["what"] == "trim":
        line = f"{name} trimmed {usd(e['value'])} from their {side} {at}{pnl}"
    else:
        line = f"{name} closed their {usd(e['value'])} {side} {at}{pnl}"
    return title, f"{dot} {line}" + (f"\nHeld {held}" if held and e["what"] == "close" else "")


def send_wallet_ping(title, body, addr, coin, up, dry_run=False):
    """Wallet pings go where trade pings go. Tapping opens the wallet's page in the dashboard (Hyperdash
    when there's no dashboard), with Hyperdash and the coin on Hyperliquid a button away."""
    hd = hyperdash_url(addr)
    url = f"{dashboard_url()}#w/{addr}" if dashboard_url() else hd
    if dry_run:
        print(f"{title}\n{body}\n")
        return 0
    env = os.environ
    sent = 0
    devices = push_devices() if env.get("VAPID_PRIVATE_KEY") else []
    if devices:
        try:
            send_push(devices, title, body, url, f"hl-{addr[-6:]}-{coin}")
            sent += 1
            print("  sent to app")
        except requests.RequestException as e:
            print(f"  app push failed: {e}", file=sys.stderr)
    topic = env.get("NTFY_WALLETS_TOPIC") or env.get("NTFY_TOPIC")
    if topic and ntfy_on():
        msg = {"topic": topic, "title": title, "message": body, "click": url, "priority": 4,
               "tags": ["whale", "chart_with_upwards_trend" if up else "chart_with_downwards_trend"],
               "actions": [{"action": "view", "label": "Hyperdash", "url": hd, "clear": True},
                           {"action": "view", "label": "Trade", "url": hl_trade_url(coin)}]}
        headers = {"Authorization": f"Bearer {env['NTFY_TOKEN']}"} if env.get("NTFY_TOKEN") else {}
        try:
            requests.post(env.get("NTFY_SERVER") or "https://ntfy.sh", json=msg, headers=headers, timeout=15).raise_for_status()
            sent += 1
            print("  sent to ntfy")
        except requests.RequestException as e:
            print(f"  ntfy send failed: {e}", file=sys.stderr)
    if env.get("DISCORD_WEBHOOK_URL"):
        try:
            send_discord(env["DISCORD_WEBHOOK_URL"], {"username": "X Trade Bot", "embeds": [
                {"title": title[:250], "description": body[:4000], "url": hd,
                 "color": COLORS["long" if up else "short"]}]})
        except requests.RequestException as e:
            print(f"  discord send failed: {e}", file=sys.stderr)
    if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
        try:
            send_telegram(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], title, body, hd)
        except requests.RequestException as e:
            print(f"  telegram send failed: {e}", file=sys.stderr)
    return sent


def worth_ping(e):
    if e["what"] in ("add", "trim"):
        if not HL_SIZE_CHANGE or not e["start"] or abs(e["end"] - e["start"]) / abs(e["start"]) < HL_SIZE_CHANGE:
            return False
    if e["what"] == "close" and e["liquidated"]:
        return True
    size = e["value"] if e["what"] != "trim" else abs(e["start"]) * e["px"]
    return size >= HL_MIN_USD


def ms_iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds")


def check_wallet(addr, label, w, dry_run=False):
    """One wallet: read new fills, ping, and keep w (its state entry) up to date. Returns pings sent."""
    now_ms = int(time.time() * 1000)
    name = wallet_name(addr, label)
    w["label"] = label
    if "last_ms" not in w:
        # First look: record what's open now on every dex, ping nothing.
        w["positions"], w["account_value"] = wallet_positions(addr, perp_dexes())
        for p in w["positions"].values():
            p["opened"] = ""
        w["last_ms"], w["closed"] = now_ms, w.get("closed", [])
        w["checked_at"] = ms_iso(now_ms)
        print(f"wallet {name}: first look, {len(w['positions'])} open position(s), no pings")
        return 0
    fills = wallet_fills(addr, w["last_ms"] + 1)
    if not fills:
        return 0
    events = wallet_events(fills)
    # Builder dexes (xyz:SP500) keep their positions apart: ask each one this wallet trades on.
    dexes = sorted({""} | {c.split(":")[0] for c in [e["coin"] for e in events if not e["spot"]] + list(w.get("positions", {}))
                           if ":" in c})
    try:
        live, value = wallet_positions(addr, dexes)
    except (requests.RequestException, ValueError) as ex:
        print(f"wallet {name}: positions lookup failed, pinging without leverage: {ex}", file=sys.stderr)
        live, value = None, None
    positions = w.setdefault("positions", {})
    sent = 0
    for e in events:
        coin = e["coin"]
        held = ""
        known = dict(positions.get(coin) or {})  # what we knew before this change, e.g. leverage on a close
        if e["what"] == "open":
            positions[coin] = {"side": e["side"], "size": e["end"], "entry": e["px"], "opened": ms_iso(e["time"])}
        elif e["what"] == "close":
            was = positions.pop(coin, {})
            held = held_for(was["opened"], ms_iso(e["time"])) if was.get("opened") else ""
            e["pnl"] += was.get("realized", 0)  # the whole trade's PnL, trims included
            if not e["spot"]:
                w.setdefault("closed", []).append({
                    "coin": coin, "side": e["side"], "value": round(e["value"], 2), "px": e["px"],
                    "entry": was.get("entry"), "pnl": round(e["pnl"], 2), "liquidated": e["liquidated"],
                    "opened": was.get("opened", ""), "closed": ms_iso(e["time"])})
        elif coin in positions:
            positions[coin]["size"] = e["end"]
            if e["what"] == "trim":
                positions[coin]["realized"] = round(positions[coin].get("realized", 0) + e["pnl"], 2)
        if e["spot"]:
            positions.pop(coin, None)  # the board shows perps; spot shows in the pings and log only
        title, body = wallet_ping_text(name, e, (live or {}).get(coin) or known, held)
        print(f"wallet {name}: {title}")
        if not worth_ping(e):
            continue
        up = (e["side"] == "long") == (e["what"] in ("open", "add"))
        send_wallet_ping(title, body, addr, coin_name(coin), up, dry_run)
        sent += 1
        if not dry_run:
            with WALLET_EVENTS_PATH.open("a") as f:
                f.write(json.dumps({"sent_at": ms_iso(now_ms), "time": ms_iso(e["time"]), "wallet": addr,
                                    "label": label, "title": title, "body": body,
                                    **{k: e[k] for k in ("coin", "what", "side", "value", "px", "pnl", "liquidated", "spot")},
                                    "coin_name": coin_name(coin)}) + "\n")
    if live is not None:
        # Trust the exchange for what's open now; keep when each was opened from what we saw.
        for coin, p in live.items():
            p["opened"] = (positions.get(coin) or {}).get("opened", "")
            if (positions.get(coin) or {}).get("realized"):
                p["realized"] = positions[coin]["realized"]
        w["positions"] = {c: p for c, p in live.items()}
        w["account_value"] = value
    w["closed"] = w.get("closed", [])[-KEEP_WALLET_CLOSED:]
    w["last_ms"] = max(f["time"] for f in fills)
    w["checked_at"] = ms_iso(now_ms)
    return sent


def check_wallets(state, dry_run=False):
    """Every wallet in wallets.txt. Returns how many failed (a failure is retried from the same point)."""
    wallets = load_wallets()
    if not wallets and not state.get("wallets"):
        state.pop("wallets", None)
        return 0
    store_ = state.setdefault("wallets", {})
    for addr in list(store_):
        if addr not in {a for a, _ in wallets}:
            del store_[addr]  # removed from the list
    errors = 0
    for addr, label in wallets:
        try:
            check_wallet(addr, label, store_.setdefault(addr, {}), dry_run)
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            print(f"wallet {wallet_name(addr, label)}: check failed: {e}", file=sys.stderr)
            errors += 1
    return errors


# ---------- main loop ----------

def is_self_reply(p, uid):
    return bool(p["reply_to_id"]) and p["in_reply_to_user_id"] == uid


def is_own_post(p, uid):
    return not p["reply_to_id"] or is_self_reply(p, uid)


def store(acct, posts):
    uid = acct["user_id"]
    for p in posts:
        acct["posts" if is_own_post(p, uid) else "replies"].append(slim(p))
    acct["posts"] = acct["posts"][-KEEP_POSTS:]
    acct["replies"] = acct["replies"][-KEEP_REPLIES:]
    kept = {p["id"] for p in acct["posts"]}
    acct["reads"] = {k: v for k, v in acct.get("reads", {}).items() if k in kept}
    kept |= {p["id"] for p in acct["replies"]}
    acct["trading"] = {k: v for k, v in acct.get("trading", {}).items() if k in kept}
    acct["threads"] = dict(sorted(acct["threads"].items(), key=lambda kv: int(kv[0]))[-KEEP_THREADS:])


def process_account(x, handle, acct, posts, dry_run=False):
    """Classify new main posts (with their first self-reply) and late self-replies. Returns error count."""
    uid = acct["user_id"]
    by_id = {h["id"]: h for h in acct["posts"]}
    by_id.update({p["id"]: p for p in posts})
    selfs = [p for p in posts if is_self_reply(p, uid)]

    # One lookup call for quoted posts and for parents of self-replies we haven't stored.
    need = {p["quoted_id"] for p in posts if p["quoted_id"] and is_own_post(p, uid)}
    need |= {r["reply_to_id"] for r in selfs if r["reply_to_id"] not in by_id}
    try:
        fetched = x.lookup(need)
    except (requests.RequestException, RuntimeError) as e:
        print(f"@{handle}: lookup of quoted/parent posts failed: {e}", file=sys.stderr)
        fetched = {}
    for p in posts:
        if p["quoted_id"] in fetched:
            p["quoted_text"] = fetched[p["quoted_id"]]["text"]

    grouped, failed_at = set(), None
    for p in posts:
        if p["id"] in grouped:
            continue
        if not p["reply_to_id"]:
            reply = next((r for r in selfs if r["reply_to_id"] == p["id"]), None)
            if reply:
                grouped.add(reply["id"])
            unit = {"main": p, "reply": reply, "late": False}
            thread_id, already = p["id"], []
        elif is_self_reply(p, uid):
            if p["reply_to_id"] != p["conversation_id"]:
                continue  # further down their own thread, or a chain under someone else's post
            thread = acct["threads"].get(p["conversation_id"], {})
            if thread.get("self_replies", 0) >= SELF_REPLIES_PER_POST:
                continue
            already = thread.get("alerted", [])
            parent = by_id.get(p["reply_to_id"]) or fetched.get(p["reply_to_id"])
            unit = {"main": parent, "reply": p, "late": True, "already_alerted": already}
            thread_id = p["conversation_id"]
        else:
            continue  # a reply to someone else: kept as context only

        try:
            res = classify(handle, unit, acct)
        except (anthropic.APIError, json.JSONDecodeError, StopIteration) as e:
            print(f"@{handle} {p['id']}: classify failed: {e}", file=sys.stderr)
            failed_at = int(p["id"])
            break
        alerts = decide(res, acct["biases"], already)
        summary = json.dumps({k: res[k] for k in ("trade", "bias", "needs_more_context")}) if res else "model declined"
        print(f"@{handle} {p['id']}: {', '.join(a[1] for a in alerts) or 'no alert'} {summary}")
        target = unit["reply"] if unit["late"] else unit["main"]
        acct["reads"][target["id"]] = verdict(res, alerts)
        if unit["reply"] and not unit["late"]:
            acct["reads"][unit["reply"]["id"]] = "Read together with the post it replies to"
        for kind, _key, part, prev in alerts:
            if kind == "trade":
                # Update the board first, so an exit's ping can say when they got in and how price moved.
                prev = record_position(acct["positions"], part, target, f"https://x.com/{handle}/status/{target['id']}",
                                       res["prices"])
                add_closed(acct, prev)
            notify(kind, handle, unit, part, prev, res["prices"], dry_run)
        if res:
            record_bias(acct["biases"], res["bias"], target)
        thread = acct["threads"].setdefault(thread_id, {"self_replies": 0, "alerted": []})
        thread["self_replies"] += 1 if unit["reply"] else 0
        thread["alerted"] += [a[1] for a in alerts]

    # Everything before a failure is done; the failed post and anything after it is retried next run.
    done = [p for p in posts if failed_at is None or int(p["id"]) < failed_at]
    store(acct, done)
    if done:
        acct["last_id"] = done[-1]["id"]
    return 0 if failed_at is None else 1


STATUS_RE = re.compile(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/(\d+)", re.I)


def learn(handle, fb, post, acct):
    """Ask Claude for a general lesson from one correction."""
    lines = [f"The owner's correction: {fb['text'].strip()}", ""]
    if handle:
        lines.append(f"Account: @{handle}")
    if post:
        lines += [f"The post they mean (posted {post.get('created_at') or 'unknown'}):", post["text"], ""]
        logged = [a for a in read_alerts() if a.get("url", "").endswith(f"/status/{post['id']}")]
        did = [f"{a['kind']}: {a.get('direction') or a.get('stance')} {a.get('asset') or a.get('scope')}" for a in logged]
        lines.append("What the bot reported for it: " + ("; ".join(did) if did else "nothing"))
    if acct is not None:
        views = [f"{v['scope']}: {v['stance']}" for v in acct.get("biases", {}).values()]
        lines.append("Views the bot has recorded for them: " + (", ".join(views) or "none"))
    if handle and load_notes(handle):
        lines += ["", f"The owner's notes about @{handle}:", load_notes(handle)]
    have = load_lessons(handle)
    lines += ["", "Lessons the bot already has:"] + ([f"- {x}" for x in have] or ["- none"])
    kwargs = dict(model=MODEL, max_tokens=1000, system=LESSON_PROMPT,
                  messages=[{"role": "user", "content": [{"type": "text", "text": "\n".join(lines)}]}],
                  output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": LESSON_SCHEMA}})
    if MODEL in FALLBACK_MODELS:
        kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    resp = claude().beta.messages.create(**kwargs)
    if resp.stop_reason == "refusal":
        return {"lesson": "", "applies_to": "this account"}
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def read_alerts():
    if not ALERTS_PATH.exists():
        return []
    out = []
    for line in ALERTS_PATH.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def reread(handle, acct, post):
    """Read a flagged post again (now with the new lesson) and put the board right: add what it finds, and
    drop a trade or view that came from this post if the new read no longer sees it. No pings."""
    unit = {"main": post, "reply": None, "late": False}
    res = classify(handle, unit, acct)
    if not res:
        return "Re-read the post: Claude declined to read it."
    thread = acct["threads"].setdefault(post["id"], {"self_replies": 0, "alerted": []})
    found = []
    url = f"https://x.com/{handle}/status/{post['id']}"
    for kind, key, part, _prev in decide(res, acct["biases"], thread["alerted"]):
        ended = []
        if kind == "trade":
            ended = record_position(acct["positions"], part, post, url)
            add_closed(acct, ended)
        log_alert(kind, handle, unit, part, res["prices"], correction=True, sent_at=post.get("created_at", ""),
                  **({"ended": ended} if ended else {}))
        thread["alerted"].append(key)
        found.append(f"{part['direction'].upper()} {part['asset']}" if kind == "trade" else f"{part['stance']} on {part['scope']}")
    t, b = res["trade"], res["bias"]
    if not (t["present"] and t["confidence"] >= MIN_CONFIDENCE):
        for k in [k for k, p in acct["positions"].items() if p.get("post_id") == post["id"]]:
            del acct["positions"][k]
            found.append(f"removed the {k} trade")
    if not (b["present"] and b["confidence"] >= MIN_CONFIDENCE):
        for k in [k for k, v in acct["biases"].items() if v.get("post_id") == post["id"]]:
            del acct["biases"][k]
            found.append(f"removed the {k} view")
    record_bias(acct["biases"], b, post)
    acct.setdefault("reads", {})[post["id"]] = "Corrected: " + (", ".join(found) if found else verdict(res, []))
    return "Re-read the post: " + (", ".join(found) if found else "nothing to change") + "."


def process_feedback(x, state, dry_run=False):
    """Handle new corrections from the dashboard: save a lesson the bot reads from now on, and re-read the
    post they point at. Done ones are tracked in state (feedback.jsonl itself is only written by the page)."""
    if not FEEDBACK_PATH.exists():
        return 0
    done = state.setdefault("feedback", {})
    errors = 0
    for line in FEEDBACK_PATH.read_text().splitlines():
        try:
            fb = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not fb.get("id") or fb["id"] in done:
            continue
        if fb.get("close"):
            if not dry_run:
                done[fb["id"]] = close_by_hand(state, fb)
            continue
        if not str(fb.get("text", "")).strip():
            continue
        m = STATUS_RE.search(fb.get("url") or "")
        handle = (m.group(1) if m else fb.get("handle") or "").lstrip("@")
        acct = state["accounts"].get(handle.lower()) if handle else None
        post = None
        try:
            if m:
                post = x.lookup({m.group(2)}).get(m.group(2))
            res = learn(handle, fb, post, acct)
        except (requests.RequestException, RuntimeError, anthropic.APIError, json.JSONDecodeError, StopIteration) as e:
            print(f"correction {fb['id']}: failed, will retry next run: {e}", file=sys.stderr)
            errors += 1
            continue
        lesson = res["lesson"].strip()
        target = lesson_file(handle if res["applies_to"] == "this account" else "")
        print(f"correction {fb['id']} (@{handle or 'all'}): lesson for {target.stem}: {lesson or '(none)'}")
        if dry_run:
            continue
        if lesson:
            LESSONS_DIR.mkdir(exist_ok=True)
            with target.open("a") as f:
                f.write(f"- {lesson}\n")
        outcome = ""
        if post and acct is not None and acct.get("user_id") and (post.get("author_id") or acct["user_id"]) == acct["user_id"]:
            try:
                outcome = reread(handle, acct, post)
            except (anthropic.APIError, json.JSONDecodeError, StopIteration) as e:
                outcome = f"Couldn't re-read the post: {e}"
            print(f"  {outcome}")
        done[fb["id"]] = {"lesson": lesson, "file": target.stem, "handle": handle, "outcome": outcome,
                          "done_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    state["feedback"] = dict(sorted(done.items(), key=lambda kv: kv[1].get("done_at", ""))[-200:])
    return errors


def close_by_hand(state, fb):
    """"They're out" on the dashboard: close an open trade the account never posted an exit for. No ping."""
    handle = (fb.get("handle") or "").lstrip("@")
    acct = state["accounts"].get(handle.lower()) or {}
    key = str(fb["close"]).upper()
    was = (acct.get("positions") or {}).pop(key, None)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if was:
        priced = was.get("market", "crypto") == "crypto" and was.get("open_price")
        price = asset_price(was.get("asset") or key, was.get("chain", ""), was.get("contract_address", "")) if priced else None
        add_closed(acct, [{
            "asset": was.get("asset") or key, "direction": was.get("direction", ""), "market": was.get("market", ""),
            "structure": was.get("structure", ""), "opened": was.get("since", ""), "open_url": was.get("url", ""),
            "open_price": was.get("open_price"), "closed": now, "close_url": "", "close_price": price,
            "move": move_pct(was.get("direction"), was.get("open_price"), price), "partial": False, "flipped": False,
            "by_hand": True,
        }])
    outcome = f"Closed {key} by hand" if was else f"{key} was already closed"
    print(f"@{handle}: {outcome}")
    return {"lesson": "", "file": "", "handle": handle, "close": key, "outcome": outcome, "done_at": now}


TOPIC_SCHEMA = {
    "type": "object",
    "properties": {"trading_ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["trading_ids"],
    "additionalProperties": False,
}
TOPIC_PROMPT = """You sort a trader's posts on X for a dashboard that shows only posts about trading and markets.

Return the ids of the posts about trading or markets: a coin, token, stock or other asset; prices, charts, levels \
or setups; positions, entries, exits or P&L; where the market is heading; macro or news discussed for its effect \
on markets; launches, airdrops or protocols discussed as investments. Short reactions to price action ("we're so \
back", "send it") count. Leave out everything else: jokes, life updates, politics, sports, banter, and replies \
with no market content. A post marked [image] may be a chart; count it if the words fit."""


def tag_topics(handle, acct):
    """Mark which stored posts and replies are about trading or markets, for the Posts tab's filter. One
    short call per account, only for posts not tagged yet. A failure just leaves them for the next run."""
    tags = acct.setdefault("trading", {})
    todo = [p for p in acct["posts"] + acct["replies"] if p["id"] not in tags]
    if not todo:
        return
    lines = []
    for p in todo:
        line = f"[{p['id']}] {p['text']}"
        if p.get("quoted_text"):
            line += f"\n  (quoting: {p['quoted_text']})"
        if p.get("images"):
            line += " [image]"
        lines.append(line)
    kwargs = dict(model=MODEL, max_tokens=2000, system=TOPIC_PROMPT,
                  messages=[{"role": "user", "content": [{"type": "text", "text": f"Posts by @{handle}:\n\n" + "\n\n".join(lines)}]}],
                  output_config={"effort": "low", "format": {"type": "json_schema", "schema": TOPIC_SCHEMA}})
    if MODEL in FALLBACK_MODELS:
        kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        resp = claude().beta.messages.create(**kwargs)
        if resp.stop_reason == "refusal":
            return
        ids = set(json.loads(next(b.text for b in resp.content if b.type == "text"))["trading_ids"])
    except (anthropic.APIError, json.JSONDecodeError, StopIteration, KeyError) as e:
        print(f"@{handle}: sorting posts for the dashboard failed, will retry next run: {e}", file=sys.stderr)
        return
    for p in todo:
        tags[p["id"]] = p["id"] in ids
    print(f"@{handle}: {len(ids & {p['id'] for p in todo})} of {len(todo)} newly saved post(s) are about trading")


MARKET_SCHEMA = {
    "type": "object",
    "properties": {"labels": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "market": {"type": "string", "enum": MARKETS}},
        "required": ["id", "market"], "additionalProperties": False}}},
    "required": ["labels"],
    "additionalProperties": False,
}


def label_markets(state):
    """One time: tag the trades and views recorded before markets were tracked as crypto, stocks or macro,
    in state.json and alerts.jsonl. New reads get their market from the classifier."""
    if state.get("markets_labeled"):
        return
    alerts = read_alerts()
    found = {}  # id -> description shown to Claude
    tagged = []  # (record, id) pairs to fill in

    def want(rec, kind):
        if rec.get("market"):
            return
        name = rec.get("asset") or rec.get("contract_address") if kind == "trade" else rec.get("scope")
        key = f"{kind}:{(name or '?').lower()}"
        hint = ", ".join(x for x in (rec.get("chain"), rec.get("contract_address"), (rec.get("reason") or "")[:160]) if x)
        found.setdefault(key, f"{'a trade in' if kind == 'trade' else 'a view on'} {name or '?'}" + (f" ({hint})" if hint else ""))
        tagged.append((rec, key))

    for acct in state.get("accounts", {}).values():
        for rec in acct.get("positions", {}).values():
            want(rec, "trade")
        for rec in acct.get("closed", []):
            want(rec, "trade")
        for rec in acct.get("biases", {}).values():
            want(rec, "bias")
    for a in alerts:
        want(a, a.get("kind", "trade"))
    if found:
        text = "\n".join(f"[{k}] {v}" for k, v in found.items())
        kwargs = dict(model=MODEL, max_tokens=2000,
                      system="Label each trade or market view by the market it's about: crypto (coins, tokens, "
                             "crypto sectors), stocks (shares, ETFs, indices like SPX or QQQ, options on them), or "
                             "macro (rates, the dollar, commodities, forex, or all markets at once). Return one "
                             "label per id.",
                      messages=[{"role": "user", "content": [{"type": "text", "text": text}]}],
                      output_config={"effort": "low", "format": {"type": "json_schema", "schema": MARKET_SCHEMA}})
        if MODEL in FALLBACK_MODELS:
            kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        try:
            resp = claude().beta.messages.create(**kwargs)
            labels = {x["id"]: x["market"] for x in json.loads(next(b.text for b in resp.content if b.type == "text"))["labels"]}
        except (anthropic.APIError, json.JSONDecodeError, StopIteration, KeyError) as e:
            print(f"labelling earlier calls by market failed, will retry next run: {e}", file=sys.stderr)
            return
        for rec, key in tagged:
            if labels.get(key) in MARKETS:
                rec["market"] = labels[key]
        if alerts:
            ALERTS_PATH.write_text("".join(json.dumps(a) + "\n" for a in alerts))
        print(f"labelled {len(labels)} earlier trade(s) and view(s) by market")
    state["markets_labeled"] = True


def dashboard_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    owner, _, name = repo.partition("/")
    return f"https://{owner.lower()}.github.io/{name}/" if owner and name else ""


def app_link(handle, post_id=""):
    """The dashboard opened on an account's profile. post= has the page wait for that call, which is
    saved a few seconds after the ping goes out."""
    base = dashboard_url()
    return f"{base}{f'?post={post_id}' if post_id else ''}#@{handle}" if base else ""


def summary_line(a):
    who = f"@{a['handle']}"
    if a["kind"] == "bias":
        return f"{who} now {a['stance']} on {a['scope']}{market_tag(a)}"
    d = a.get("direction", "")
    if d in ("exit", "trim"):
        word = "closed" if d == "exit" else "trimmed"
        ended = a.get("ended") or []
        moves = [f"{e['asset']} {e['move']:+.1f}%" for e in ended if e.get("move") is not None]
        side = {e["direction"] for e in ended if e.get("direction")}
        return (f"{who} {word} {a.get('asset') or '?'}{' ' + side.pop() if len(side) == 1 else ''}{market_tag(a)}"
                + (f" ({', '.join(moves)} their way)" if moves else ""))
    return f"{who} {d.upper()} {a.get('asset') or '?'}{market_tag(a)}"


def morning_summary(state, now=None, dry_run=False):
    """Once a day, at the first run after SUMMARY_HOUR local time, one ping listing the calls from the 12
    hours before (8pm to 8am by default). Nothing is sent on a quiet night, or if the bot first runs that
    day after noon (by then it's old news)."""
    try:
        tz = ZoneInfo(SUMMARY_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"::warning::SUMMARY_TZ {SUMMARY_TZ!r} isn't a known time zone; using UTC for the morning summary.")
        tz = timezone.utc
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    today = local.date().isoformat()
    if local.hour < SUMMARY_HOUR or state.get("summary_date") == today:
        return
    end = local.replace(hour=SUMMARY_HOUR, minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=12)

    def when(a):
        try:
            return datetime.fromisoformat(a["sent_at"].replace("Z", "+00:00"))
        except (KeyError, ValueError, AttributeError):
            return None

    night = [a for a in read_alerts() if not a.get("backfill") and not a.get("correction")
             and when(a) and start <= when(a) < end]
    state["summary_date"] = today
    if local - end > timedelta(hours=4):
        print("morning summary: skipped, the bot's first run today came too late for it")
        return
    if not night:
        print("morning summary: quiet night, nothing sent")
        return
    trades = sum(a["kind"] == "trade" for a in night)
    views = len(night) - trades
    counts = [f"{trades} trade call{'s' * (trades != 1)}" if trades else "", f"{views} view change{'s' * (views != 1)}" if views else ""]
    title = "Overnight: " + " and ".join(c for c in counts if c)
    body = "\n".join(f"• {summary_line(a)}" for a in night)
    if dry_run:
        print(f"{title}\n{body}\n")
        return
    send_summary(title, body, dashboard_url())


def send_summary(title, body, url):
    """The morning summary goes to the same places as trade pings, at normal priority."""
    env = os.environ
    devices = push_devices() if env.get("VAPID_PRIVATE_KEY") else []
    if devices:
        try:
            send_push(devices, title, body, url or dashboard_url(), "summary")
        except requests.RequestException as e:
            print(f"  app push failed: {e}", file=sys.stderr)
    if env.get("NTFY_TOPIC") and ntfy_on():
        msg = {"topic": env["NTFY_TOPIC"], "title": title, "message": body.encode()[:3500].decode(errors="ignore"),
               "priority": 3, "tags": ["sunrise"]}
        if url:
            msg.update(click=url, actions=[{"action": "view", "label": "Open dashboard", "url": url, "clear": True}])
        headers = {"Authorization": f"Bearer {env['NTFY_TOKEN']}"} if env.get("NTFY_TOKEN") else {}
        try:
            requests.post(env.get("NTFY_SERVER") or "https://ntfy.sh", json=msg, headers=headers, timeout=15).raise_for_status()
        except requests.RequestException as e:
            print(f"  ntfy send failed: {e}", file=sys.stderr)
    if env.get("DISCORD_WEBHOOK_URL"):
        try:
            embed = {"title": title[:250], "description": body[:4000], "color": COLORS["neutral"]}
            if url:
                embed["url"] = url
            send_discord(env["DISCORD_WEBHOOK_URL"], {"username": "X Trade Bot", "embeds": [embed]})
        except requests.RequestException as e:
            print(f"  discord send failed: {e}", file=sys.stderr)
    if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
        try:
            send_telegram(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], title, body, url)
        except requests.RequestException as e:
            print(f"  telegram send failed: {e}", file=sys.stderr)
    print(f"morning summary sent: {title}")


def backfill(x, handle, acct, posts=None, dry_run=False):
    """Read an account's last BACKFILL_POSTS main posts once, oldest first, to fill in its open trades and
    views on the dashboard. Finds go to the feed marked as history; no pings. Same reading as live posts:
    their first self-reply, images, quoted posts, and a deeper look when unsure. Nothing is saved unless
    every post was read, so a failure is retried in full on the next run."""
    uid = acct["user_id"]
    if posts is None:
        posts = x.timeline(uid, until_id=str(int(acct["last_id"]) + 1))
    mains = [p for p in posts if not p["reply_to_id"]][-BACKFILL_POSTS:]
    selfs = [p for p in posts if is_self_reply(p, uid)]
    replies = {}
    for m in mains:
        replies[m["id"]] = next((r for r in selfs if r["reply_to_id"] == m["id"]), None)
    need = {p["quoted_id"] for p in mains + [r for r in replies.values() if r] if p["quoted_id"]}
    try:
        fetched = x.lookup(need)
    except (requests.RequestException, RuntimeError) as e:
        print(f"@{handle}: history lookup of quoted posts failed: {e}", file=sys.stderr)
        fetched = {}
    for p in posts:
        if p["quoted_id"] in fetched:
            p["quoted_text"] = fetched[p["quoted_id"]]["text"]

    own = [slim(p) for p in posts if is_own_post(p, uid)]
    others = [slim(p) for p in posts if not is_own_post(p, uid)]
    positions, biases, found, threads, reads, closed = {}, {}, [], {}, {}, []
    for m in mains:
        unit = {"main": m, "reply": replies[m["id"]], "late": False}
        before = lambda items: [h for h in items if int(h["id"]) < int(m["id"])]
        ctx = {"posts": before(own), "replies": before(others), "biases": biases, "positions": positions}
        res = classify(handle, unit, ctx)
        alerts = decide(res, biases)
        print(f"@{handle} {m['id']} (history): {', '.join(a[1] for a in alerts) or 'nothing'}")
        reads[m["id"]] = verdict(res, alerts)
        if unit["reply"]:
            reads[unit["reply"]["id"]] = "Read together with the post it replies to"
        for kind, _key, part, _prev in alerts:
            ended = record_position(positions, part, m, f"https://x.com/{handle}/status/{m['id']}") if kind == "trade" else []
            closed += ended
            found.append((kind, unit, part, res["prices"], ended))
        if res:
            record_bias(biases, res["bias"], m)
        threads[m["id"]] = {"self_replies": 1 if unit["reply"] else 0, "alerted": [a[1] for a in alerts]}

    if dry_run:
        return
    for kind, unit, part, prices, ended in found:
        log_alert(kind, handle, unit, part, prices, backfill=True, sent_at=unit["main"].get("created_at", ""),
                  **({"ended": ended} if ended else {}))
    add_closed(acct, closed)
    # Anything recorded from live posts since the account was added is newer, so it wins.
    acct["positions"] = {**positions, **acct["positions"]}
    acct["biases"] = {**biases, **acct["biases"]}
    acct["reads"] = {**reads, **acct["reads"]}
    for tid, t in threads.items():
        cur = acct["threads"].setdefault(tid, {"self_replies": 0, "alerted": []})
        cur["self_replies"] = max(cur["self_replies"], t["self_replies"])
        cur["alerted"] = sorted(set(cur["alerted"]) | set(t["alerted"]))
    acct["backfilled"] = True
    print(f"@{handle}: read last {len(mains)} post(s) once: {len(positions)} open trade(s), {len(biases)} view(s)")


def poll(dry_run=False):
    state = load_state()
    PUSH_GONE.update(state.get("push_gone", []))
    # Hyperliquid wallets need no keys, so they're checked even while X or Claude is down.
    wallet_errors = check_wallets(state, dry_run)
    missing = [k for k in ("X_BEARER_TOKEN", "ANTHROPIC_API_KEY") if not os.environ.get(k)]
    if missing:
        # Keeps the 5-minute schedule from failing (and emailing you) until the secrets are added.
        print(f"::warning::Skipping X accounts: {', '.join(missing)} not set yet. "
              "Add them under Settings > Secrets and variables > Actions.")
        if not dry_run and "wallets" in state:
            remember_push_gone(state)
            save_state(state)
        return wallet_errors
    x = XClient(os.environ["X_BEARER_TOKEN"])
    accounts = state.setdefault("accounts", {})
    errors = process_feedback(x, state, dry_run)
    if not dry_run:
        label_markets(state)
    for handle in load_accounts():
        acct = accounts.setdefault(handle.lower(), new_account(handle))
        for key, val in new_account(handle).items():
            acct.setdefault(key, val)
        try:
            if "user_id" not in acct:
                acct["user_id"] = x.user_id(handle)
            first_run = "last_id" not in acct
            posts = x.timeline(acct["user_id"], acct.get("last_id"))
        except (requests.RequestException, RuntimeError, KeyError) as e:
            print(f"@{handle}: fetch failed: {e}", file=sys.stderr)
            errors += 1
            continue
        if first_run:
            # Baseline: keep recent posts as context, don't alert on old ones.
            for p in posts:
                if not p["reply_to_id"]:
                    acct["threads"][p["id"]] = {"self_replies": 0, "alerted": []}
            store(acct, posts)
            acct["last_id"] = posts[-1]["id"] if posts else "0"
            print(f"@{handle}: baseline saved from {len(posts)} recent post(s), no alerts")
        if not acct.get("backfilled") and acct["last_id"] != "0":
            try:
                backfill(x, handle, acct, posts if first_run else None, dry_run)
            except (requests.RequestException, RuntimeError, anthropic.APIError, json.JSONDecodeError,
                    StopIteration) as e:
                print(f"@{handle}: reading recent history failed, will retry next run: {e}", file=sys.stderr)
                errors += 1
        if not first_run:
            print(f"@{handle}: {len(posts)} new post(s) and replies")
            errors += process_account(x, handle, acct, posts, dry_run)
        if not dry_run:
            tag_topics(handle, acct)
    morning_summary(state, dry_run=dry_run)
    if not dry_run:
        remember_push_gone(state)
        save_state(state)
    return errors + wallet_errors


# ---------- manual testing ----------

def test_post(text, pid="0", images=None, created_at=""):
    return {"id": pid, "text": text, "created_at": created_at, "images": images or [], "quoted_text": ""}


def send_test_pings():
    """Send one sample TRADE and one sample VIEW ping through every configured notifier."""
    trade = {"present": True, "asset": "BTC", "chain": "", "contract_address": "", "direction": "short",
             "structure": "long puts", "entry": "", "horizon": "2d-2w", "source": "disclosed", "confidence": 0.9,
             "reason": "TEST PING. Discloses long puts on BTC with a 2 day to 2 week horizon."}
    view = {"present": True, "scope": "alts", "stance": "bearish", "change": "changed", "horizon": "few weeks",
            "confidence": 0.8, "reason": "TEST PING. Says alts bleed for a few weeks, after being bullish."}
    unit = {"main": test_post("(Discl long puts) 2d-2w", pid="2108074591104926044"), "reply": None, "late": False}
    prev = {"stance": "bullish", "since": "2026-10-01"}
    sent = notify("trade", "based16z", unit, trade, None, ["BTC: $84,000.00"], log=False)
    sent += notify("bias", "based16z", unit, view, prev, [], log=False)
    wallets = load_wallets()
    if wallets:
        addr, label = wallets[0]
        sent += send_wallet_ping("BTC 10x perp", f"🟢 TEST PING. {wallet_name(addr, label)} opened a $250.0K LONG at $97,000.00",
                                 addr, "BTC", True)
    print(f"{sent} test ping(s) sent")
    return sent


def run_test(text, handle, reply=None, image=None):
    unit = {"main": test_post(text, images=[image] if image else []),
            "reply": test_post(reply, "1") if reply else None, "late": False}
    res = classify(handle, unit, {"posts": [], "replies": [], "biases": {}})
    print(json.dumps(res, indent=2))
    alerts = decide(res, {})
    print("would send: " + (", ".join(a[1] for a in alerts) or "nothing"))


def check_case(c, res):
    """Compare a model result with a test case's expectations. Returns a list of problems."""
    alerts = {a[0]: a[2] for a in decide(res, c.get("biases", {}))}
    problems = []
    for kind in ("trade", "bias"):
        want = c.get(f"expect_{kind}", False)
        if bool(want) != (kind in alerts):
            problems.append(f"{kind}: expected {'an alert' if want else 'no alert'}")
        elif isinstance(want, dict):
            got = alerts[kind]
            for field, value in want.items():
                if value.lower() not in str(got.get(field, "")).lower():
                    problems.append(f"{kind}.{field}: expected {value!r}, got {got.get(field)!r}")
    return problems


def run_cases():
    cases = json.loads(CASES_PATH.read_text())
    misses = 0
    for c in cases:
        unit = {"main": test_post(c["text"], images=c.get("images"), created_at=c.get("created_at", "")),
                "reply": test_post(c["reply"], "1") if c.get("reply") else None, "late": False}
        ctx = {"posts": [dict(h, id=f"h{i}") for i, h in enumerate(c.get("history", []))],
               "replies": [], "biases": c.get("biases", {}), "positions": c.get("positions", {})}
        res = classify(c.get("handle", "someone"), unit, ctx, c.get("prices"))
        problems = check_case(c, res) if res else ["model declined"]
        misses += bool(problems)
        print(f"{'MISS' if problems else 'PASS'}  {c['name']}")
        for prob in problems:
            print(f"      {prob}")
        for kind in ("trade", "bias"):
            if res and res[kind]["present"]:
                print(f"      read {kind}: conf={res[kind]['confidence']:.2f} {res[kind]['reason']}")
    print(f"\n{len(cases) - misses}/{len(cases)} passed")
    return misses


SECRET_ENV = ("X_BEARER_TOKEN", "ANTHROPIC_API_KEY", "NTFY_TOPIC", "NTFY_VIEWS_TOPIC", "NTFY_WALLETS_TOPIC", "NTFY_TOKEN",
              "DISCORD_WEBHOOK_URL", "DISCORD_BIAS_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")


def clean_env():
    """Strip stray spaces/newlines that sneak in when pasting secrets into GitHub."""
    for key in SECRET_ENV:
        if key in os.environ:
            os.environ[key] = os.environ[key].strip()


def main():
    clean_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", metavar="TEXT")
    ap.add_argument("--reply", metavar="TEXT", help="with --test: the author's first reply to their own post")
    ap.add_argument("--image", metavar="URL", help="with --test: an image attached to the post")
    ap.add_argument("--handle", default="someone")
    ap.add_argument("--test-cases", action="store_true")
    ap.add_argument("--test-notify", action="store_true", help="send a sample trade and view ping to your notifiers")
    a = ap.parse_args()
    if a.test_notify:
        sys.exit(0 if send_test_pings() else 1)
    elif a.test:
        run_test(a.test, a.handle, a.reply, a.image)
    elif a.test_cases:
        sys.exit(1 if run_cases() else 0)
    else:
        # Any failure marks the run red in GitHub (and emails you), so a bad key or empty credit
        # balance can't go unnoticed while posts quietly pile up for retry.
        sys.exit(1 if poll(dry_run=a.dry_run) else 0)


if __name__ == "__main__":
    main()
