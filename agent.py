"""Instagram news agent with Telegram review.

  python agent.py draft   fetch RSS feeds -> Claude picks one story and writes the card text +
                          caption -> render an original news card -> send it to you on Telegram
                          with Approve / Reject buttons.
  python agent.py check   read your Telegram button taps -> expire stale drafts -> publish the
                          oldest approved draft via the Instagram Graph API (within daily caps).
  python agent.py telegram-setup   print the chat id of whoever messaged your bot.

Nothing is posted to Instagram without your Approve tap.

Env vars (see README): CLAUDE_CODE_OAUTH_TOKEN (your Claude subscription, from `claude setup-token`;
or ANTHROPIC_API_KEY instead), CLAUDE_BIN (path to the claude CLI if not on PATH), IG_USER_ID, IG_ACCESS_TOKEN, TELEGRAM_BOT_TOKEN,
TELEGRAM_CHAT_ID, optional CLOUDINARY_CLOUD_NAME/_API_KEY/_API_SECRET, CLAUDE_MODEL,
GRAPH_API_VERSION, DRY_RUN=1 (draft: render + print only), NO_AI=1 (skip Claude; layout tests).
"""
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests

from io import BytesIO

from PIL import Image

from card import render_card, render_photo_card

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STATE_PATH = ROOT / "state" / "state.json"
CARDS_DIR = ROOT / "cards"
TZ = ZoneInfo(CONFIG["timezone"])
DRY_RUN = os.environ.get("DRY_RUN") == "1"
NO_AI = os.environ.get("NO_AI") == "1"
MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
GRAPH = f"https://graph.facebook.com/{os.environ.get('GRAPH_API_VERSION', 'v23.0')}"
UA = {"User-Agent": "Mozilla/5.0 (compatible; news-card-bot/1.0)"}
OPEN = ("pending", "approved")


def log(msg: str) -> None:
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def local_date(iso: str):
    return datetime.fromisoformat(iso).astimezone(TZ).date()


# ---------------------------------------------------------------- state
def load_state() -> dict:
    state = {"drafts": [], "tg_offset": 0}
    if STATE_PATH.exists():
        state.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    return state


def save_state(state: dict) -> None:
    state["drafts"] = state["drafts"][-500:]
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def posted_today(state: dict) -> list[dict]:
    today = datetime.now(TZ).date()
    return [d for d in state["drafts"] if d["status"] == "posted" and local_date(d["posted_at"]) == today]


# ---------------------------------------------------------------- Telegram
def tg(method: str, files=None, **params):
    params = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items()}
    r = requests.post(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}",
                      data=params, files=files, timeout=60)
    body = r.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")
    return body["result"]


def tg_quiet(method: str, **params) -> None:
    """Best-effort Telegram call (e.g. editing an old message); failures are only logged."""
    try:
        tg(method, **params)
    except Exception as e:
        log(str(e))


def notify(text: str) -> None:
    tg_quiet("sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"], text=text,
             disable_web_page_preview=True)


def close_buttons(d: dict, note: str) -> None:
    if d.get("tg_message_id"):
        tg_quiet("editMessageReplyMarkup", chat_id=os.environ["TELEGRAM_CHAT_ID"],
                 message_id=d["tg_message_id"], reply_markup={"inline_keyboard": [[
                     {"text": note, "callback_data": "noop"}]]})


# ---------------------------------------------------------------- feeds
def clean(text: str, limit: int) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def story_id(link: str, title: str) -> str:
    return hashlib.sha1((link or title).encode()).hexdigest()[:16]


def fetch_candidates(state: dict) -> list[dict]:
    seen = {d["id"] for d in state["drafts"]} | {d["title"].lower() for d in state["drafts"]}
    cutoff = now_utc() - timedelta(hours=CONFIG["lookback_hours"])
    out = []
    for feed in CONFIG["feeds"]:
        try:
            resp = requests.get(feed["url"], headers=UA, timeout=20)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except Exception as e:  # one bad feed should not stop the run
            log(f"feed failed: {feed['source']}: {e}")
            continue
        count = 0
        for e in parsed.entries:
            ts = e.get("published_parsed") or e.get("updated_parsed")
            if not ts:
                continue
            published = datetime(*ts[:6], tzinfo=timezone.utc)
            title = clean(e.get("title", ""), 300)
            link = e.get("link", "")
            sid = story_id(link, title)
            if published < cutoff or not title or sid in seen or title.lower() in seen:
                continue
            media = (e.get("media_content") or []) + (e.get("media_thumbnail") or []) + [
                x for x in e.get("enclosures", []) if str(x.get("type", "")).startswith("image")]
            out.append({
                "id": sid, "section": feed["section"], "source": feed["source"],
                "title": title, "summary": clean(e.get("summary", ""), 600), "link": link,
                "feed_image": next((m.get("url") or m.get("href") for m in media if m.get("url") or m.get("href")), None),
                "hours_ago": round((now_utc() - published).total_seconds() / 3600, 1),
            })
            count += 1
            if count >= CONFIG["max_items_per_feed"]:
                break
    log(f"{len(out)} fresh candidates from {len(CONFIG['feeds'])} feeds")
    return out


def fetch_source_photo(story: dict) -> Image.Image | None:
    """The article's main photo: og:image / twitter:image from the page, else the feed's media."""
    urls = []
    try:
        page = requests.get(story["link"], headers=UA, timeout=20).text[:300_000]
        for prop in ("og:image", "twitter:image"):
            m = (re.search(rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']+)', page, re.I)
                 or re.search(rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{prop}["\']', page, re.I))
            if m:
                urls.append(html.unescape(m.group(1)))
    except requests.RequestException as e:
        log(f"article page fetch failed: {e}")
    if story.get("feed_image"):
        urls.append(story["feed_image"])
    for url in urls:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            if r.status_code != 200 or len(r.content) > 15_000_000:
                continue
            img = Image.open(BytesIO(r.content))
            img.load()
            if img.width >= 600 and img.height >= 400:
                return img
        except Exception as e:
            log(f"image fetch failed ({url[:80]}): {e}")
    return None


# ---------------------------------------------------------------- Claude
CATEGORY_KEYS = list(CONFIG["categories"])

SYSTEM = f"""You are the editor of an Instagram news page that posts neutral, factual news cards.
The page: {CONFIG.get("page_description", CONFIG["brand_name"])}.
From the candidate stories, choose at most ONE to draft now, then write the card text and caption.
A human editor reviews every draft before it is posted.

Rules:
- Use ONLY facts stated in the candidate's title and summary. Never add numbers, prices, specs, names, quotes or dates that are not there. If the summary is too thin to write an accurate card, pick another story or skip.
- Neutral, plain-language tone. No opinions, no clickbait, no emojis in the headline. Attribute claims ("the company said", "according to the report") the way the source does. Clearly label spy shots, leaks and rumoured launches as unconfirmed.
- Prefer stories Indian tech and auto fans care about: India launches and prices, bookings and deliveries, sales figures, recalls, EV policy and charging, and major global tech or auto news. Prefer categories ({", ".join(CATEGORY_KEYS)}) with fewer drafts today, so the page stays balanced.
- Do NOT pick: a story that duplicates or closely follows one already drafted (see recent drafts), live blogs, opinion pieces, reviews or comparisons, deals/discount/coupon posts, sponsored or promotional items, buying guides, quizzes, or stories centred on fatal crashes or graphic injuries.
- If nothing is suitable, set post=false and explain in reason.

Output fields:
- category: one of {", ".join(CATEGORY_KEYS)}. tech = gadgets, phones, AI, software, internet; cars = cars and SUVs (incl. hybrids); bikes = motorcycles and scooters (incl. electric two-wheelers only if the story is mainly about the bike itself); ev = electric cars, EV policy, batteries and charging.
- headline: max 90 characters, sentence case, accurate.
- summary: 2-3 short sentences, max 260 characters, for the card image.
- caption: the Instagram caption, max 700 characters, written like a friendly enthusiast talking to fellow fans (still only source facts):
  * line 1: a short, engaging hook (may use 1 fitting emoji), not a copy of the headline;
  * then 2-3 short sentences in plain, conversational language explaining what happened and why it matters to Indian buyers/users;
  * last line: one natural question inviting comments (e.g. "Would you pick this over the Creta?").
  Use line breaks between these parts. Max 3 emojis in total. No hashtags or source line in it. Keep unconfirmed details clearly marked as unconfirmed.
- hashtags: 4-8 relevant hashtags without the # sign, no spaces.
- candidate_index: index of the chosen candidate (-1 if post=false)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "post": {"type": "boolean"},
        "candidate_index": {"type": "integer"},
        "category": {"type": "string", "enum": CATEGORY_KEYS},
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
    "required": ["post", "candidate_index", "category", "headline", "summary", "caption", "hashtags", "reason"],
    "additionalProperties": False,
}


def choose_story(candidates: list[dict], state: dict) -> dict | None:
    today = datetime.now(TZ).date()
    todays = [d for d in state["drafts"] if local_date(d["created_at"]) == today]
    counts = {c: sum(d["category"] == c for d in todays) for c in CONFIG["categories"]}
    recent = [d["title"] for d in state["drafts"]
              if datetime.fromisoformat(d["created_at"]) > now_utc() - timedelta(hours=48)]
    listing = [{"index": i, **{k: c[k] for k in ("section", "source", "title", "summary", "hours_ago")}}
               for i, c in enumerate(candidates)]

    if NO_AI:  # layout testing only - no editorial judgement
        c = candidates[0]
        return {"post": True, "candidate_index": 0, "headline": c["title"][:90],
                "category": "tech" if c["section"] == "tech" else "cars",
                "summary": c["summary"][:260] or c["title"], "caption": c["summary"][:600],
                "hashtags": ["news", c["section"]], "reason": "NO_AI test mode"}

    user = (f"Drafts today by category: {json.dumps(counts)}\n"
            f"Recently drafted headlines (avoid duplicates): {json.dumps(recent, ensure_ascii=False)}\n\n"
            f"Candidates:\n{json.dumps(listing, ensure_ascii=False, indent=1)}")
    if os.environ.get("ANTHROPIC_API_KEY"):
        return ask_claude_api(user)
    return ask_claude_code(user)


def ask_claude_code(user: str) -> dict | None:
    """Uses your Claude subscription via the Claude Code CLI (CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`)."""
    cmd = [os.environ.get("CLAUDE_BIN", "claude"), "-p", "--output-format", "json",
           "--json-schema", json.dumps(SCHEMA), "--system-prompt", SYSTEM,
           "--tools", "", "--max-turns", "3"]
    if os.environ.get("CLAUDE_MODEL"):
        cmd += ["--model", os.environ["CLAUDE_MODEL"]]
    try:
        p = subprocess.run(cmd, input=user, capture_output=True, text=True, encoding="utf-8", timeout=600)
        out = json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        out, p = {}, None
        log(f"Claude Code did not run: {e}")
    if out.get("is_error") is False and isinstance(out.get("structured_output"), dict):
        return out["structured_output"]
    detail = out.get("result") or (p.stderr.strip()[:500] if p else "") or "no output"
    log(f"Claude Code failed: {detail}")
    if not DRY_RUN and os.environ.get("TELEGRAM_BOT_TOKEN"):
        notify(f"⚠️ Draft run could not use Claude: {detail[:300]}\n"
               "If this mentions login/auth, run `claude setup-token` again and update the "
               "CLAUDE_CODE_OAUTH_TOKEN secret on GitHub.")
    return None


def ask_claude_api(user: str) -> dict | None:
    """Alternative: Anthropic API key (ANTHROPIC_API_KEY), billed per use."""
    import anthropic
    client = anthropic.Anthropic()
    kwargs = dict(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    # Server-side refusal fallback: supported on these models; Haiku has none.
    if MODEL.startswith(("claude-opus-5", "claude-fable", "claude-sonnet-5-5")):
        kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        resp = client.beta.messages.create(**kwargs)
    except anthropic.RateLimitError as e:
        log(f"Claude rate limited, skipping this run: {e}")
        return None
    except anthropic.APIStatusError as e:
        log(f"Claude API error {e.status_code}: {e}")
        raise
    except anthropic.APIConnectionError as e:
        log(f"Could not reach Claude API: {e}")
        raise

    if resp.stop_reason in ("refusal", "max_tokens"):
        log(f"Claude stopped with {resp.stop_reason}; skipping this run")
        return None
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def validate(choice: dict | None, candidates: list[dict]) -> dict | None:
    if not choice or not choice.get("post"):
        log(f"Nothing to draft: {choice.get('reason') if choice else 'no decision'}")
        return None
    i = choice["candidate_index"]
    if (not (0 <= i < len(candidates)) or choice.get("category") not in CONFIG["categories"]
            or not choice["headline"].strip() or not choice["summary"].strip()):
        log(f"Invalid choice from model, skipping: {choice}")
        return None
    choice["hashtags"] = ["#" + t for t in (re.sub(r"[^\w]", "", t) for t in choice["hashtags"][:8]) if t]
    choice["headline"] = choice["headline"].strip()[:120]
    choice["summary"] = choice["summary"].strip()[:400]
    return choice


# ---------------------------------------------------------------- hosting
def host_image(path: Path) -> str:
    if os.environ.get("CLOUDINARY_CLOUD_NAME"):
        cloud = os.environ["CLOUDINARY_CLOUD_NAME"]
        ts = str(int(time.time()))
        to_sign = f"folder=insta-news&timestamp={ts}{os.environ['CLOUDINARY_API_SECRET']}"
        with path.open("rb") as f:
            r = requests.post(f"https://api.cloudinary.com/v1_1/{cloud}/image/upload", timeout=60,
                              files={"file": f},
                              data={"api_key": os.environ["CLOUDINARY_API_KEY"], "timestamp": ts,
                                    "folder": "insta-news",
                                    "signature": hashlib.sha1(to_sign.encode()).hexdigest()})
        r.raise_for_status()
        return r.json()["secure_url"]

    # Default: the card was committed to this (public) repo by the draft run; use its raw URL.
    repo, branch = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_REF_NAME", "main")
    if not repo:
        raise RuntimeError("No image host: set CLOUDINARY_* or run inside GitHub Actions (public repo).")
    url = f"https://raw.githubusercontent.com/{repo}/{branch}/{path.relative_to(ROOT).as_posix()}"
    for _ in range(12):
        if requests.head(url, timeout=10).status_code == 200:
            return url
        time.sleep(5)
    raise RuntimeError(f"Card not reachable at {url} (is the repo public?)")


# ---------------------------------------------------------------- Instagram
def graph(method: str, path: str, **params) -> dict:
    params["access_token"] = os.environ["IG_ACCESS_TOKEN"]
    r = requests.request(method, f"{GRAPH}/{path}", timeout=60,
                         **({"data": params} if method == "POST" else {"params": params}))
    body = r.json()
    if "error" in body:
        err = body["error"]
        raise RuntimeError(f"Graph API error {err.get('code')}: {err.get('message')}")
    return body


def publish(image_url: str, caption: str) -> str:
    ig = os.environ["IG_USER_ID"]
    container = graph("POST", f"{ig}/media", image_url=image_url, caption=caption)["id"]
    for _ in range(30):
        status = graph("GET", container, fields="status_code").get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Media container {status}")
        time.sleep(3)
    media_id = graph("POST", f"{ig}/media_publish", creation_id=container)["id"]
    return graph("GET", media_id, fields="permalink").get("permalink", media_id)


# ---------------------------------------------------------------- draft mode
def run_draft(state: dict) -> int:
    today = datetime.now(TZ).date()
    if not DRY_RUN:
        if len([d for d in state["drafts"] if local_date(d["created_at"]) == today]) >= CONFIG["max_drafts_per_day"]:
            log("Daily draft limit reached.")
            return 0
        if len([d for d in state["drafts"] if d["status"] in OPEN]) >= CONFIG["max_open_drafts"]:
            log("Enough drafts are waiting for review; not adding more.")
            return 0
        if len(posted_today(state)) >= CONFIG["max_posts_per_day"]:
            log("Daily post limit already reached; no new drafts today.")
            return 0

    candidates = fetch_candidates(state)
    if not candidates:
        log("No fresh stories.")
        return 0
    choice = validate(choose_story(candidates, state), candidates)
    if not choice:
        return 0
    story = candidates[choice["candidate_index"]]
    story["category"] = choice["category"]
    cat = CONFIG["categories"][story["category"]]
    log(f"Drafting [{story['category']}] {story['source']}: {story['title']}")

    stem = f"{datetime.now(TZ):%Y%m%d-%H%M}-{story['id'][:8]}"
    card = render_card(
        CARDS_DIR / f"{stem}.jpg",
        headline=choice["headline"], summary=choice["summary"], category_label=cat["label"],
        accent=cat["color"], source=story["source"], date_text=f"{datetime.now(TZ):%d %b %Y}",
        brand=CONFIG["brand_handle"])
    photo_card = None
    photo = fetch_source_photo(story)
    if photo is not None:
        photo_card = render_photo_card(
            CARDS_DIR / f"{stem}-photo.jpg", photo, headline=choice["headline"], summary=choice["summary"],
            category_label=cat["label"], accent=cat["color"], source=story["source"],
            brand=CONFIG["brand_handle"])
    else:
        log("No usable source photo; card version only.")

    tags = " ".join(choice["hashtags"])
    body = choice["caption"].strip()
    caption = f"{body}\n\nSource: {story['source']}\n{story['link']}\n\n{tags}"[:2200]
    caption_photo = f"{body}\n\nSource & 📷 Image: {story['source']}\n{story['link']}\n\n{tags}"[:2200]

    if DRY_RUN:
        log(f"DRY RUN - card: {card}\n         photo version: {photo_card}\n"
            f"----- caption -----\n{caption}\n-------------------")
        return 0

    chat = os.environ["TELEGRAM_CHAT_ID"]
    sid = story["id"]
    if photo_card:
        with photo_card.open("rb") as p, card.open("rb") as c:
            tg("sendMediaGroup", files={"p": p, "c": c}, chat_id=chat, media=[
                {"type": "photo", "media": "attach://p", "caption": "🖼 Photo version"},
                {"type": "photo", "media": "attach://c", "caption": "🗂 Card version"}])
        buttons = [[{"text": "✅ Post card", "callback_data": f"a:{sid}"},
                    {"text": "🖼 Post with photo", "callback_data": f"p:{sid}"}],
                   [{"text": "❌ Reject", "callback_data": f"r:{sid}"}]]
    else:
        with card.open("rb") as c:
            tg("sendPhoto", files={"photo": c}, chat_id=chat, caption="🗂 Card (no usable source photo)")
        buttons = [[{"text": "✅ Post card", "callback_data": f"a:{sid}"},
                    {"text": "❌ Reject", "callback_data": f"r:{sid}"}]]
    expires = datetime.now(TZ) + timedelta(hours=CONFIG["draft_expiry_hours"])
    header = f"📝 Draft · {cat['label']} · {story['source']} · expires {expires:%d %b %H:%M}\n\n"
    msg = tg("sendMessage", chat_id=chat, text=(header + caption)[:4096],
             disable_web_page_preview=True, reply_markup={"inline_keyboard": buttons})
    state["drafts"].append({
        "id": sid, "title": story["title"], "category": story["category"],
        "source": story["source"], "link": story["link"], "headline": choice["headline"],
        "caption": caption, "caption_photo": caption_photo,
        "card": card.relative_to(ROOT).as_posix(),
        "photo_card": photo_card.relative_to(ROOT).as_posix() if photo_card else None,
        "status": "pending", "created_at": now_utc().isoformat(), "tg_message_id": msg["message_id"],
    })
    log("Draft sent to Telegram for review.")
    return 0


# ---------------------------------------------------------------- check mode
def process_taps(state: dict, wait: int = 0) -> bool:
    """Handles button taps. wait > 0 long-polls Telegram that many seconds. Returns True if any tap was handled."""
    owner = str(os.environ["TELEGRAM_CHAT_ID"])
    updates = tg("getUpdates", offset=state["tg_offset"], timeout=wait,
                 allowed_updates=["callback_query"])
    drafts = {d["id"]: d for d in state["drafts"]}
    handled = False
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if not cq:
            continue
        if str(cq["from"]["id"]) != owner:  # only you can approve
            log(f"Ignoring tap from unknown Telegram user {cq['from']['id']}")
            continue
        action, _, did = (cq.get("data") or "").partition(":")
        d = drafts.get(did)
        if not d or d["status"] != "pending":
            tg_quiet("answerCallbackQuery", callback_query_id=cq["id"],
                     text="This draft was already handled." if d else "")
            continue
        handled = True
        tg_quiet("answerCallbackQuery", callback_query_id=cq["id"],
                 text="🗑 Rejected" if action == "r" else "👍 Got it – posting now (or as soon as limits allow)")
        if action == "a" or (action == "p" and d.get("photo_card")):
            d["status"], d["decided_at"] = "approved", now_utc().isoformat()
            d["use_photo"] = action == "p"
            close_buttons(d, "👍 Approved (photo) – queued" if d["use_photo"] else "👍 Approved (card) – queued")
            log(f"Approved ({'photo' if d['use_photo'] else 'card'}): {d['headline']}")
        elif action == "r":
            d["status"], d["decided_at"] = "rejected", now_utc().isoformat()
            close_buttons(d, "🗑 Rejected")
            log(f"Rejected: {d['headline']}")
    return handled


def expire_stale(state: dict) -> None:
    limit = now_utc() - timedelta(hours=CONFIG["draft_expiry_hours"])
    for d in state["drafts"]:
        if d["status"] in OPEN and datetime.fromisoformat(d["created_at"]) < limit:
            was_approved = d["status"] == "approved"
            d["status"] = "expired"
            close_buttons(d, "⌛ Expired")
            if was_approved:
                notify(f"⌛ Approved draft expired before it could post (daily limit): {d['headline']}")


def publish_next(state: dict) -> int:
    approved = [d for d in state["drafts"] if d["status"] == "approved"]
    if not approved:
        return 0
    if len(posted_today(state)) >= CONFIG["max_posts_per_day"]:
        log("Daily post limit reached; approved drafts wait (or expire).")
        for d in approved:
            if not d.get("queued_notified"):
                d["queued_notified"] = True
                notify(f"🕒 Queued: \"{d['headline']}\"\nToday's limit of {CONFIG['max_posts_per_day']} posts is "
                       f"reached. It will post tomorrow if it hasn't expired by then.")
        return 0
    posted = [d for d in state["drafts"] if d["status"] == "posted"]
    if posted:
        next_ok = datetime.fromisoformat(posted[-1]["posted_at"]) + timedelta(hours=CONFIG["min_gap_hours"])
        if now_utc() < next_ok:
            log("Last post was too recent; next approved draft waits.")
            for n, d in enumerate(approved):
                if not d.get("queued_notified"):
                    d["queued_notified"] = True
                    eta = (next_ok + timedelta(hours=CONFIG["min_gap_hours"] * n)).astimezone(TZ)
                    notify(f"🕒 Queued: \"{d['headline']}\"\nPosts are spaced {CONFIG['min_gap_hours']} h apart, "
                           f"so this goes out around {eta:%H:%M} (or a little later).")
            return 0
    d = approved[0]
    notify(f"⏳ Posting to Instagram now: \"{d['headline']}\" "
           f"({'photo' if d.get('use_photo') else 'card'} version)…")
    close_buttons(d, "⏳ Posting…")
    try:
        if d.get("use_photo"):
            permalink = publish(host_image(ROOT / d["photo_card"]), d["caption_photo"])
        else:
            permalink = publish(host_image(ROOT / d["card"]), d["caption"])
    except Exception as e:
        d["status"], d["error"] = "failed", str(e)
        close_buttons(d, "⚠️ Failed to post")
        notify(f"⚠️ Could not post \"{d['headline']}\":\n{e}")
        log(f"Publish failed: {e}")
        return 1
    d["status"], d["posted_at"], d["permalink"] = "posted", now_utc().isoformat(), permalink
    close_buttons(d, "✅ Posted")
    notify(f"✅ Posted: {d['headline']}\n{permalink}")
    log(f"Published: {permalink}")
    return 0


def run_check(state: dict) -> int:
    """Listens for taps for LISTEN_SECONDS (default 0 = one quick pass), publishing as they arrive."""
    deadline = time.monotonic() + int(os.environ.get("LISTEN_SECONDS", "0"))
    rc = 0
    while True:
        remaining = int(deadline - time.monotonic())
        process_taps(state, wait=max(0, min(50, remaining)))
        expire_stale(state)
        rc = publish_next(state) or rc
        save_state(state)
        if time.monotonic() >= deadline:
            return rc


def telegram_setup() -> int:
    for u in tg("getUpdates", timeout=0):
        m = u.get("message") or {}
        if m.get("chat"):
            print(f"chat id {m['chat']['id']}  (from {m['chat'].get('first_name', '')} "
                  f"@{m['chat'].get('username', '')}): {m.get('text', '')!r}")
    print("Use your own chat id as TELEGRAM_CHAT_ID. Nothing listed? Send /start to your bot first.")
    return 0


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "draft"
    if mode == "telegram-setup":
        return telegram_setup()
    needed = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
    needed += ["IG_USER_ID", "IG_ACCESS_TOKEN"] if mode == "check" else []
    if not DRY_RUN and not all(os.environ.get(k) for k in needed):
        log(f"Not configured yet (missing secrets: {', '.join(k for k in needed if not os.environ.get(k))}); skipping.")
        return 0
    if (mode == "draft" and not DRY_RUN and not NO_AI
            and not (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY"))
            and os.environ.get("GITHUB_ACTIONS")):
        log("Not configured yet (missing CLAUDE_CODE_OAUTH_TOKEN); skipping.")
        return 0
    state = load_state()
    try:
        if mode == "draft":
            # handle any pending taps first, so approvals never wait on the check schedule
            process_taps(state)
            expire_stale(state)
            rc = publish_next(state)
            return run_draft(state) or rc
        if mode == "check":
            return run_check(state)
        print(f"unknown mode {mode!r}; use draft | check | telegram-setup")
        return 2
    finally:
        if not DRY_RUN:
            save_state(state)


if __name__ == "__main__":
    sys.exit(main())
