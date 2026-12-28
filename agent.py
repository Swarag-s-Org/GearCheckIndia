"""Instagram news agent with Telegram review.

  python agent.py draft   (hourly) handle pending taps, then fetch RSS feeds -> Claude picks 1-4
                          stories and writes the slide text + caption -> render cards, source-photo
                          versions and a cover -> send the draft to you on Telegram, where you set
                          each slide to photo / card / drop, then Post or Reject.
  python agent.py check   listen for your Telegram taps (LISTEN_SECONDS) -> expire stale drafts ->
                          publish approved drafts via the Instagram Graph API (single post or carousel).
  python agent.py telegram-setup   print the chat id of whoever messaged your bot.

Nothing is posted to Instagram without your Post tap.

Env vars (see README): CLAUDE_CODE_OAUTH_TOKEN (your Claude subscription, from `claude setup-token`;
or ANTHROPIC_API_KEY instead), CLAUDE_BIN (path to the claude CLI if not on PATH), IG_USER_ID,
IG_ACCESS_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, optional CLOUDINARY_CLOUD_NAME/_API_KEY/
_API_SECRET, CLAUDE_MODEL, GRAPH_API_VERSION, LISTEN_SECONDS, DRY_RUN=1 (draft: render + print
only), NO_AI=1 (skip Claude; layout tests).
"""
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from PIL import Image

from card import render_card, render_cover, render_photo_card
from reel import build_reel, pick_music

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STATE_PATH = ROOT / "state" / "state.json"
CARDS_DIR = ROOT / "cards"
REELS_DIR = ROOT / "reels"   # rendered videos (not committed)
MUSIC_DIR = ROOT / "music"   # your licensed tracks for Reels
TZ = ZoneInfo(CONFIG["timezone"])
DRY_RUN = os.environ.get("DRY_RUN") == "1"
NO_AI = os.environ.get("NO_AI") == "1"
MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
GRAPH = f"https://graph.facebook.com/{os.environ.get('GRAPH_API_VERSION', 'v23.0')}"
UA = {"User-Agent": "Mozilla/5.0 (compatible; news-card-bot/1.0)"}
OPEN = ("pending", "approved")
NUM = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
MAX_STORIES = int(CONFIG.get("max_stories_per_post", 4))
AUTO = CONFIG.get("autopilot", {})
REELS = bool(CONFIG.get("reels", False))   # off: image slides don't make good Reels (user's call, 28 Dec)
AUTOPILOT = bool(AUTO.get("enabled"))   # drafts post themselves after a veto window unless rejected


def log(msg: str) -> None:
    line = f"[{datetime.now(TZ):%H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:  # consoles that can't show emoji (e.g. Windows cp1252) must not crash a run
        print(line.encode("ascii", "replace").decode(), flush=True)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def local_date(iso: str):
    return datetime.fromisoformat(iso).astimezone(TZ).date()


# ---------------------------------------------------------------- state
def _normalize(d: dict) -> dict:
    """Older single-story drafts -> the slide-based format."""
    if "slides" not in d:
        d["slides"] = [{
            "id": d["id"], "title": d["title"], "category": d["category"], "source": d["source"],
            "link": d["link"], "headline": d["headline"], "blurb": None, "card": d["card"],
            "photo_card": d.get("photo_card"), "choice": "photo" if d.get("use_photo") else "card"}]
        d["legacy_caption"], d["legacy_caption_photo"] = d.get("caption"), d.get("caption_photo")
    return d


def load_state() -> dict:
    state = {"drafts": [], "tg_offset": 0}
    if STATE_PATH.exists():
        state.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    state["drafts"] = [_normalize(d) for d in state["drafts"]]
    return state


def save_state(state: dict) -> None:
    state["drafts"] = state["drafts"][-500:]
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def posted_today(state: dict) -> list[dict]:
    today = datetime.now(TZ).date()
    return [d for d in state["drafts"] if d["status"] == "posted" and local_date(d["posted_at"]) == today]


def all_slides(state: dict):
    for d in state["drafts"]:
        for s in d["slides"]:
            yield d, s


# ---------------------------------------------------------------- Telegram
def tg(method: str, files=None, **params):
    params = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items()}
    for attempt in range(4):
        if files:
            for f in files.values():  # rewind uploads when retrying
                f.seek(0)
        try:
            r = requests.post(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}",
                              data=params, files=files, timeout=90)
            body = r.json()
        except (requests.ConnectionError, requests.Timeout, ValueError) as e:  # network blip or non-JSON reply
            if attempt < 3:
                log(f"Telegram {method}: {type(e).__name__}; retrying")
                time.sleep(5 * (attempt + 1))
                continue
            raise
        if body.get("ok"):
            return body["result"]
        retry = (body.get("parameters") or {}).get("retry_after")
        if body.get("error_code") == 429 and retry and attempt < 3:  # Telegram flood control: wait and retry
            log(f"Telegram asked to slow down; waiting {retry}s")
            time.sleep(int(retry) + 1)
            continue
        raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")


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


def kept(d: dict) -> list[dict]:
    return [s for s in d["slides"] if s["choice"] != "drop"]


def controls(d: dict) -> tuple[str, dict]:
    """Text + buttons of the draft's review message, reflecting the current slide choices."""
    expires = datetime.fromisoformat(d["created_at"]).astimezone(TZ) + timedelta(hours=CONFIG["draft_expiry_hours"])
    k = kept(d)
    multi = len(d["slides"]) > 1
    lines = [f"📝 Draft · {len(d['slides'])} stor{'ies' if multi else 'y'} · expires {expires:%d %b %H:%M}", ""]
    if d.get("auto_post_at") and d["status"] == "pending":
        at = datetime.fromisoformat(d["auto_post_at"]).astimezone(TZ)
        fmt = "a Reel" if d.get("as_reel") else ("a carousel" if len(k) > 1 else "a picture post")
        lines = [f"🤖 Auto-posts at {at:%H:%M} as {fmt} unless you tap ❌ Reject.",
                 "Change photo/card/drop below, or tap a Post button to post now.", ""] + lines
    if multi:
        for n, s in enumerate(d["slides"]):
            mark = {"photo": "🖼 photo", "card": "🗂 card", "drop": "🚫 dropped"}[s["choice"]]
            lines.append(f"{NUM[n]} {s['headline']} ({s['source']}) → {mark}")
        lines += ["", f"Will post: {'carousel of ' + str(len(k) + 1) + ' slides (cover + ' + str(len(k)) + ')' if len(k) > 1 else ('single post' if k else 'nothing – all dropped')}", ""]
    lines += ["— caption —", build_caption(d)]
    rows = []
    for n, s in enumerate(d["slides"]):
        tag = NUM[n] if multi else ""
        row = []
        if s.get("photo_card"):
            row.append({"text": f"{tag} 🖼 Photo{' ✓' if s['choice'] == 'photo' else ''}".strip(),
                        "callback_data": f"s:{d['id']}:{n}:p"})
        row.append({"text": f"{tag} 🗂 Card{' ✓' if s['choice'] == 'card' else ''}".strip(),
                    "callback_data": f"s:{d['id']}:{n}:c"})
        if multi:
            row.append({"text": f"{tag} 🚫 Drop{' ✓' if s['choice'] == 'drop' else ''}".strip(),
                        "callback_data": f"s:{d['id']}:{n}:x"})
        rows.append(row)
    post_label = f"✅ Post carousel ({len(k) + 1} slides)" if len(k) > 1 else "✅ Post"
    post_row = [{"text": post_label, "callback_data": f"a:{d['id']}"}]
    if REELS:
        post_row.append({"text": "🎬 Post as Reel", "callback_data": f"v:{d['id']}"})
    rows.append(post_row)
    rows.append([{"text": "❌ Reject", "callback_data": f"r:{d['id']}"}])
    return "\n".join(lines)[:4096], {"inline_keyboard": rows}


# ---------------------------------------------------------------- feeds
def clean(text: str, limit: int) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def story_id(link: str, title: str) -> str:
    return hashlib.sha1((link or title).encode()).hexdigest()[:16]


def fetch_candidates(state: dict) -> list[dict]:
    seen = set()
    for _, s in all_slides(state):
        seen |= {s["id"], s["title"].lower()}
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

FORMAT_RULE = ("Each post covers exactly ONE story (one news article): pick the single best story, never combine several."
               if MAX_STORIES == 1 else
               f"One post can hold 1 to {MAX_STORIES} stories: a single story becomes a normal post; "
               f"2-{MAX_STORIES} stories become a carousel (cover slide + one slide per story).")

SYSTEM = f"""You are the editor of an Instagram news page.
The page: {CONFIG.get("page_description", CONFIG["brand_name"])}.
Regularly through the day you pick news worth posting from the candidate stories. {FORMAT_RULE}
A human editor can stop any draft before it is posted.

Choosing (goal: the most reach and new followers on Instagram in India):
- Pick only stories that are genuinely worth posting; never pad the post. One strong story beats several weak ones. Lead with the biggest story.
- Favour what Indians are talking about right now and will share, save or comment on: big national news, major world events Indians follow, cricket and big sporting moments, box office and film/OTT news, viral and human-interest stories, money matters that affect ordinary people, and big tech, gadget, car and bike news. Prefer fresh stories (low hours_ago).
- Vary topics across the day: favour categories with fewer stories today.
- Politics is fine when reported neutrally (what happened, who said what, attributed); never take sides or present claims as fact. Major disasters and accidents may be covered factually and respectfully, without graphic detail.
- Each story must be a different event. Do NOT pick: anything that duplicates or closely follows a recently drafted headline, live blogs, opinion pieces, reviews or comparisons, explainers, how-tos and tips, guides or codes, deals/discount/coupon posts, price-drop sales pitches, sponsored or promotional items, quizzes, horoscopes, individual crime or accident stories, stories centred on graphic violence, sexual crimes or suicide, communal or caste-inflammatory stories, unverified rumours about named people, or celebrity personal-life gossip.
- If nothing is suitable, set post=false, stories=[], and explain in reason.

Accuracy:
- Use ONLY facts stated in each candidate's title and summary. Never add numbers, prices, specs, names, quotes or dates that are not there.
- Attribute claims ("the company said", "according to the report") the way the source does. Clearly mark leaks, spy shots, rumours and unconfirmed reports as unconfirmed.

Output fields:
- stories: list of 0-{MAX_STORIES} items, each with:
  * candidate_index: index of the candidate;
  * category: one of {", ".join(CATEGORY_KEYS)}. india = national news; world = international news; sports = cricket and other sports; entertainment = films, OTT, music, celebrities' work; business = economy, markets, companies, personal finance; viral = trending, offbeat and human-interest stories; tech = gadgets, phones, AI, software, internet; cars = cars and SUVs (incl. hybrids); bikes = motorcycles and scooters; ev = electric cars, EV policy, batteries and charging;
  * headline: max 90 characters, sentence case, neutral, accurate, no emojis;
  * summary: 2-3 short neutral sentences, max 260 characters, printed on the slide;
  * blurb: the story's part of the caption, conversational, like a friendly person telling friends the news. 1-2 short sentences when there are several stories; 2-3 when it is the only story. Say why it matters to people in India where the facts allow.
- cover_title: max 40 characters, a catchy neutral title for the cover slide naming the main subjects (e.g. "Boxing Day Test, King box office & a Kia milestone"). Used only for carousels.
- hook: the caption's first line: short and engaging, may use 1 fitting emoji, not a copy of a headline.
- question: one natural question inviting comments (e.g. "Which of these would you pick?").
- hashtags: 4-8 relevant hashtags without the # sign, no spaces.
Max 4 emojis across hook, blurbs and question."""

STORY_SCHEMA = {
    "type": "object",
    "properties": {
        "candidate_index": {"type": "integer"},
        "category": {"type": "string", "enum": CATEGORY_KEYS},
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "blurb": {"type": "string"},
    },
    "required": ["candidate_index", "category", "headline", "summary", "blurb"],
    "additionalProperties": False,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "post": {"type": "boolean"},
        "stories": {"type": "array", "items": STORY_SCHEMA},
        "cover_title": {"type": "string"},
        "hook": {"type": "string"},
        "question": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
    "required": ["post", "stories", "cover_title", "hook", "question", "hashtags", "reason"],
    "additionalProperties": False,
}


def choose_stories(candidates: list[dict], state: dict) -> dict | None:
    today = datetime.now(TZ).date()
    counts = {c: 0 for c in CONFIG["categories"]}
    recent = []
    for d, s in all_slides(state):
        if local_date(d["created_at"]) == today and s["category"] in counts:
            counts[s["category"]] += 1
        if datetime.fromisoformat(d["created_at"]) > now_utc() - timedelta(hours=48):
            recent.append(s["title"])
    listing = [{"index": i, **{k: c[k] for k in ("section", "source", "title", "hours_ago")}, "summary": c["summary"][:300]}
               for i, c in enumerate(candidates)]

    if NO_AI:  # layout testing only - no editorial judgement
        picks = candidates[:3]
        return {"post": True, "reason": "NO_AI test mode", "cover_title": "Test roundup",
                "hook": "Here's what's new 👇", "question": "Which one caught your eye?",
                "hashtags": ["news", "tech", "auto"],
                "stories": [{"candidate_index": i, "category": c["section"] if c["section"] in CATEGORY_KEYS else ("tech" if c["section"] == "tech" else "cars"),
                             "headline": c["title"][:90], "summary": c["summary"][:260] or c["title"],
                             "blurb": c["title"]} for i, c in enumerate(picks)]}

    user = (f"Stories drafted today by category: {json.dumps(counts)}\n"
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
    stories, used = [], set()
    for s in choice.get("stories", []):
        i = s.get("candidate_index", -1)
        if (0 <= i < len(candidates) and i not in used and s.get("category") in CONFIG["categories"]
                and s.get("headline", "").strip() and s.get("summary", "").strip()):
            used.add(i)
            stories.append({**s, "headline": s["headline"].strip()[:120],
                            "summary": s["summary"].strip()[:400], "blurb": s.get("blurb", "").strip()})
    if not stories:
        log(f"No valid stories in model output, skipping: {choice}")
        return None
    choice["stories"] = stories[:MAX_STORIES]
    choice["hashtags"] = ["#" + t for t in (re.sub(r"[^\w]", "", t) for t in choice["hashtags"][:8]) if t]
    choice["cover_title"] = (choice.get("cover_title") or "This hour in tech & auto").strip()[:60]
    return choice


# ---------------------------------------------------------------- captions
def build_caption(d: dict) -> str:
    k = kept(d)
    if not k:
        return "(all slides dropped)"
    if len(k) == 1 and d.get("legacy_caption"):
        return d["legacy_caption_photo"] if k[0]["choice"] == "photo" and d.get("legacy_caption_photo") else d["legacy_caption"]
    tags = " ".join(d["hashtags"])
    if len(k) == 1:
        s = k[0]
        credit = "Source & 📷 Image" if s["choice"] == "photo" else "Source"
        return f"{d['hook']}\n\n{s['blurb']}\n\n{d['question']}\n\n{credit}: {s['source']}\n{s['link']}\n\n{tags}"[:2200]
    body = "\n\n".join(f"{NUM[n]} {s['blurb']}" for n, s in enumerate(k))
    sources = "\n".join(f"{NUM[n]} {s['source']}{' (📷 image)' if s['choice'] == 'photo' else ''}: {s['link']}"
                        for n, s in enumerate(k))
    cap = f"{d['hook']}\n\n{body}\n\n{d['question']}\n\nSources:\n{sources}\n\n{tags}"
    if len(cap) > 2200:  # drop the links before cutting text
        sources = "\n".join(f"{NUM[n]} {s['source']}{' (📷 image)' if s['choice'] == 'photo' else ''}"
                            for n, s in enumerate(k))
        cap = f"{d['hook']}\n\n{body}\n\n{d['question']}\n\nSources:\n{sources}\n\n{tags}"
    return cap[:2200]


# ---------------------------------------------------------------- hosting
def git(*args: str) -> None:
    subprocess.run(["git", *args], cwd=ROOT, check=True)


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

    # Default: serve from this (public) repo. Images made in this run are pushed first.
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        raise RuntimeError("No image host: set CLOUDINARY_* or run inside GitHub Actions (public repo).")
    rel = path.relative_to(ROOT).as_posix()
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=ROOT, capture_output=True).returncode == 0
    if not tracked:
        git("add", rel)
        git("commit", "-q", "-m", f"image: {path.name}")
        git("pull", "-q", "--rebase", "--autostash")
        git("push", "-q")
    # address the image by the exact commit that holds it (the run's own branch name, e.g. "trigger", may not have it)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    url = f"https://raw.githubusercontent.com/{repo}/{sha or 'main'}/{rel}"
    for _ in range(18):
        if requests.head(url, timeout=10).status_code == 200:
            return url
        time.sleep(5)
    raise RuntimeError(f"Image not reachable at {url} (is the repo public?)")


# ---------------------------------------------------------------- Instagram
class RateLimited(RuntimeError):
    """Meta is throttling this app or account; the post should be retried later, not dropped."""


RATE_LIMIT_CODES = {4, 17, 32, 613, 80002}
GRAPH_STATS = {"calls": 0, "usage": {}}


def graph(method: str, path: str, **params) -> dict:
    params["access_token"] = os.environ["IG_ACCESS_TOKEN"]
    r = requests.request(method, f"{GRAPH}/{path}", timeout=60,
                         **({"data": params} if method == "POST" else {"params": params}))
    GRAPH_STATS["calls"] += 1
    for h in ("X-App-Usage", "X-Business-Use-Case-Usage", "X-Ad-Account-Usage"):
        if r.headers.get(h):
            GRAPH_STATS["usage"][h] = r.headers[h][:500]
    body = r.json()
    if "error" in body:
        err = body["error"]
        msg = (f"Graph API error {err.get('code')}/{err.get('error_subcode')}: {err.get('message')} "
               f"[{method} {path.split('/')[-1]}, call #{GRAPH_STATS['calls']}]")
        log(f"{msg} usage={GRAPH_STATS['usage']}")
        raise (RateLimited if err.get("code") in RATE_LIMIT_CODES else RuntimeError)(msg)
    return body


def wait_ready(container: str, tries: int = 40, every: int = 3) -> None:
    """Polls a container until Instagram has processed it. Waits before each check and backs off,
    so a slow container costs a handful of API calls, not dozens."""
    budget, waited, gap = tries * every, 0, every
    while waited < budget:
        time.sleep(gap)
        waited += gap
        status = graph("GET", container, fields="status_code").get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Media container {status}")
        gap = min(gap * 2, 30)
    raise RuntimeError(f"Media container not ready after {budget // 60} minutes")


def _cap_key(caption: str | None) -> str:
    return " ".join((caption or "").split()).lower()[:400]


def ig_time(m: dict) -> str:
    return datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")).isoformat()


def recent_media(days: float = 5, cap: int = 100) -> list[dict]:
    """The account's own posts from the last few days, newest first."""
    ig, out, after = os.environ["IG_USER_ID"], [], None
    since = now_utc() - timedelta(days=days)
    while len(out) < cap:
        page = graph("GET", f"{ig}/media", fields="id,caption,timestamp,permalink", limit=50,
                     **({"after": after} if after else {}))
        data = page.get("data", [])
        for m in data:
            m["timestamp"] = ig_time(m)
            if datetime.fromisoformat(m["timestamp"]) < since:
                return out
            out.append(m)
        after = page.get("paging", {}).get("cursors", {}).get("after")
        if not data or not page.get("paging", {}).get("next"):
            break
    return out


def already_published(caption: str, container: str | None = None) -> dict | None:
    """Instagram sometimes returns an error from media_publish even though the post went live.
    Returns the live post if this caption (or this container) is already on the account."""
    published = False
    if container:
        try:
            published = graph("GET", container, fields="status_code").get("status_code") == "PUBLISHED"
            if published:
                log(f"Container {container} is PUBLISHED despite the error")
        except Exception as e:
            log(f"Container check failed: {e}")
    try:
        key = _cap_key(caption)
        for attempt in range(3 if published else 1):
            live = next((m for m in recent_media(days=2, cap=50) if _cap_key(m.get("caption")) == key), None)
            if live or not published:
                return live
            time.sleep(10)
        return {"id": container, "permalink": "", "timestamp": now_utc().isoformat()}
    except Exception as e:
        log(f"Recent-media check failed: {e}")
        raise RuntimeError(f"Could not check whether the post went live ({e}); not retrying, to avoid a duplicate")


def publish(image_urls: list[str], caption: str, d: dict | None = None) -> str:
    """One image -> single post; 2-10 images -> carousel. Returns the permalink.
    Never publishes the same caption twice: if media_publish fails, it checks whether the post went live."""
    ig = os.environ["IG_USER_ID"]
    if len(image_urls) == 1:
        container = graph("POST", f"{ig}/media", image_url=image_urls[0], caption=caption)["id"]
    else:
        children = [graph("POST", f"{ig}/media", image_url=url, is_carousel_item="true")["id"] for url in image_urls]
        for cid in children:  # Instagram processes them in parallel, so most are ready by the time we ask
            wait_ready(cid)
        container = graph("POST", f"{ig}/media", media_type="CAROUSEL",
                          children=",".join(children), caption=caption)["id"]
    wait_ready(container)
    if d is not None:
        d["container_id"] = container
    try:
        media_id = graph("POST", f"{ig}/media_publish", creation_id=container)["id"]
    except Exception:
        time.sleep(8)  # give Instagram a moment to show the post if it did go out
        live = already_published(caption, container)
        if live:
            log(f"media_publish errored but the post is live: {live.get('permalink')}")
            return live.get("permalink") or live["id"]
        raise
    return graph("GET", media_id, fields="permalink").get("permalink", media_id)


def upload_reel(video: Path, caption: str) -> str:
    """Creates a Reels container and uploads the video straight to Instagram. Returns the ready container id."""
    ig = os.environ["IG_USER_ID"]
    container = graph("POST", f"{ig}/media", media_type="REELS", upload_type="resumable",
                      caption=caption, share_to_feed="true")["id"]
    data = video.read_bytes()
    version = GRAPH.rsplit("/", 1)[-1]
    r = requests.post(f"https://rupload.facebook.com/ig-api-upload/{version}/{container}", data=data, timeout=300,
                      headers={"Authorization": f"OAuth {os.environ['IG_ACCESS_TOKEN']}",
                               "offset": "0", "file_size": str(len(data))})
    if not r.ok or not r.json().get("success"):
        raise RuntimeError(f"Reel upload failed: HTTP {r.status_code} {r.text[:200]}")
    wait_ready(container, tries=60, every=5)  # Instagram processes the video; allow up to 5 minutes
    return container


def publish_reel(video: Path, caption: str) -> str:
    container = upload_reel(video, caption)
    media_id = graph("POST", f"{os.environ['IG_USER_ID']}/media_publish", creation_id=container)["id"]
    return graph("GET", media_id, fields="permalink").get("permalink", media_id)


def reel_for(d: dict, name: str) -> Path:
    """Reel of the draft as it stands: cover (2+ stories) + each kept story in its chosen version."""
    k = kept(d)
    images = [ROOT / (s["photo_card"] if s["choice"] == "photo" else s["card"]) for s in k]
    if len(k) > 1:
        stem = Path(k[0]["card"]).stem.rsplit("-", 1)[0]
        images.insert(0, cover_for(d, k, f"{stem}-cover-final.jpg"))
    return build_reel(images, REELS_DIR / name, brand_name=CONFIG["brand_name"], handle=CONFIG["brand_handle"],
                      music=pick_music(MUSIC_DIR))


# ---------------------------------------------------------------- draft mode
def in_quiet_hours() -> bool:
    start, end = CONFIG.get("quiet_hours", [0, 7])
    h = datetime.now(TZ).hour
    return (start <= h or h < end) if start > end else (start <= h < end)


def cover_for(d: dict, slides: list[dict], name: str) -> Path:
    when = datetime.fromisoformat(d["created_at"]).astimezone(TZ)
    return render_cover(
        CARDS_DIR / name, title=d["cover_title"], kicker=f"Roundup · {when:%d %b, %I %p}".replace(" 0", " "),
        items=[(CONFIG["categories"][s["category"]]["label"], CONFIG["categories"][s["category"]]["color"],
                s["headline"]) for s in slides],
        brand_name=CONFIG["brand_name"], brand=CONFIG["brand_handle"])


def ensure_claude_cli() -> None:
    """Check runs don't preinstall Claude Code; install it on demand when you ask for a draft from Telegram."""
    if os.environ.get("ANTHROPIC_API_KEY") or shutil.which(os.environ.get("CLAUDE_BIN", "claude")):
        return
    if os.environ.get("GITHUB_ACTIONS"):
        log("Installing Claude Code for a requested draft…")
        subprocess.run(["npm", "install", "-g", "@anthropic-ai/claude-code"], check=False,
                       capture_output=True, text=True, timeout=300)


def run_draft(state: dict, manual: bool = False) -> int:
    """manual = you asked for it with /draft on Telegram: skips quiet hours and draft limits, and always replies."""
    before = len(state["drafts"])
    try:
        rc = _run_draft(state, manual)
    except Exception as e:
        if not manual or DRY_RUN:
            raise
        log(f"Requested draft failed: {e}")
        notify(f"⚠️ Couldn't make the draft: {str(e)[:300]}")
        return 1
    if manual and not DRY_RUN and len(state["drafts"]) == before:
        notify("🤷 No draft this time – no fresh stories worth posting right now. Try /draft again later.")
    return rc


def _run_draft(state: dict, manual: bool) -> int:
    today = datetime.now(TZ).date()
    if not DRY_RUN and not manual:
        if in_quiet_hours():
            log("Quiet hours; no new drafts.")
            return 0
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
    choice = validate(choose_stories(candidates, state), candidates)
    if not choice:
        return 0

    created = now_utc()
    stem = f"{created.astimezone(TZ):%Y%m%d-%H%M}"
    did = hashlib.sha1("".join(candidates[s["candidate_index"]]["id"] for s in choice["stories"]).encode()).hexdigest()[:12]
    slides = []
    for n, s in enumerate(choice["stories"], 1):
        story = candidates[s["candidate_index"]]
        cat = CONFIG["categories"][s["category"]]
        log(f"Slide {n}: [{s['category']}] {story['source']}: {story['title']}")
        card = render_card(CARDS_DIR / f"{stem}-{did}-{n}.jpg", headline=s["headline"], summary=s["summary"],
                           category_label=cat["label"], accent=cat["color"], source=story["source"],
                           date_text=f"{created.astimezone(TZ):%d %b %Y}", brand=CONFIG["brand_handle"])
        photo = fetch_source_photo(story)
        photo_card = None
        if photo is not None:
            photo_card = render_photo_card(CARDS_DIR / f"{stem}-{did}-{n}-photo.jpg", photo, headline=s["headline"],
                                           summary=s["summary"], category_label=cat["label"], accent=cat["color"],
                                           source=story["source"], brand=CONFIG["brand_handle"])
        slides.append({"id": story["id"], "title": story["title"], "category": s["category"],
                       "source": story["source"], "link": story["link"], "headline": s["headline"],
                       "summary": s["summary"], "blurb": s["blurb"],
                       "card": card.relative_to(ROOT).as_posix(),
                       "photo_card": photo_card.relative_to(ROOT).as_posix() if photo_card else None,
                       "choice": "photo" if (photo_card and AUTOPILOT and AUTO.get("use_photos")) else "card"})

    d = {"id": did, "status": "pending", "created_at": created.isoformat(), "slides": slides,
         "cover_title": choice["cover_title"], "hook": choice["hook"].strip(),
         "question": choice["question"].strip(), "hashtags": choice["hashtags"],
         "headline": choice["cover_title"] if len(slides) > 1 else slides[0]["headline"]}
    if AUTOPILOT:
        formats = AUTO.get("formats") or ["carousel"]
        fmt = formats[int(state.get("auto_format_index", 0)) % len(formats)]
        if not DRY_RUN:
            state["auto_format_index"] = int(state.get("auto_format_index", 0)) + 1
        d["as_reel"] = REELS and fmt == "reel"
        d["auto_post_at"] = (created + timedelta(minutes=int(AUTO.get("veto_minutes", 30)))).isoformat()
    cover = cover_for(d, slides, f"{stem}-{did}-cover.jpg") if len(slides) > 1 else None

    if DRY_RUN:
        log(f"DRY RUN - {len(slides)} stories; cover: {cover}")
        for s in slides:
            log(f"   card {s['card']} | photo {s['photo_card']}")
        log(f"----- caption (all cards) -----\n{build_caption(d)}\n-------------------")
        return 0

    chat = os.environ["TELEGRAM_CHAT_ID"]
    media, files = [], {}
    if cover:
        files["cover"] = cover.open("rb")
        media.append({"type": "photo", "media": "attach://cover", "caption": "Cover"})
    for n, s in enumerate(slides):
        tag = NUM[n] if len(slides) > 1 else ""
        if s["photo_card"]:
            files[f"p{n}"] = (ROOT / s["photo_card"]).open("rb")
            media.append({"type": "photo", "media": f"attach://p{n}", "caption": f"{tag} 🖼 photo".strip()})
        files[f"c{n}"] = (ROOT / s["card"]).open("rb")
        media.append({"type": "photo", "media": f"attach://c{n}", "caption": f"{tag} 🗂 card".strip()})
    try:
        if len(media) == 1:
            tg("sendPhoto", files={"photo": files["c0"]}, chat_id=chat, caption=media[0]["caption"])
        else:
            tg("sendMediaGroup", files=files, chat_id=chat, media=media[:10])
    finally:
        for f in files.values():
            f.close()
    time.sleep(2)  # an album counts as several messages for Telegram's rate limit
    try:  # Reel preview (optional: a failure here never blocks the draft)
        if not REELS:
            raise LookupError("Reels are turned off")
        video = reel_for(d, f"{stem}-{did}-preview.mp4")
        music_note = "" if pick_music(MUSIC_DIR) else " (no music yet: add tracks to music/)"
        with video.open("rb") as f:
            tg("sendVideo", files={"video": f}, chat_id=chat, supports_streaming="true", width=1080, height=1920,
               caption=f"🎬 Reel preview{music_note}. Posting as a Reel uses your photo/card/drop choices.")
        time.sleep(1)
    except LookupError:
        pass
    except Exception as e:
        log(f"Reel preview failed: {e}")
    text, markup = controls(d)
    d["tg_message_id"] = tg("sendMessage", chat_id=chat, text=text, disable_web_page_preview=True,
                            reply_markup=markup)["message_id"]
    state["drafts"].append(d)
    log(f"Draft with {len(slides)} stor{'ies' if len(slides) > 1 else 'y'} sent to Telegram for review.")
    return 0


# ---------------------------------------------------------------- check mode
def process_taps(state: dict, wait: int = 0) -> bool:
    """Handles button taps. wait > 0 long-polls Telegram that many seconds. Returns True if any tap was handled."""
    owner = str(os.environ["TELEGRAM_CHAT_ID"])
    updates = tg("getUpdates", offset=state["tg_offset"], timeout=wait,
                 allowed_updates=["callback_query", "message"])
    drafts = {d["id"]: d for d in state["drafts"]}
    handled = False
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        m = u.get("message")
        if m:
            if str(m.get("chat", {}).get("id")) != owner:  # only your chat can give commands
                continue
            cmd = (m.get("text") or "").strip().lower().split("@")[0]
            if cmd in ("/draft", "draft"):
                if state.get("draft_requested"):
                    notify("⏳ Already making a draft – it'll arrive shortly.")
                else:
                    state["draft_requested"] = True
                    notify("📝 On it – a fresh draft will arrive in about 2 minutes.")
                handled = True
            else:
                notify("Commands:\n/draft – make a new draft now\n\n"
                       "Drafts also arrive hourly (7 AM–midnight). Use the buttons under a draft to post or reject it.")
            continue
        cq = u.get("callback_query")
        if not cq:
            continue
        if str(cq["from"]["id"]) != owner:  # only you can approve
            log(f"Ignoring tap from unknown Telegram user {cq['from']['id']}")
            continue
        parts = (cq.get("data") or "").split(":")
        action, did = parts[0], (parts[1] if len(parts) > 1 else "")
        d = drafts.get(did)
        answer = lambda text="": tg_quiet("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        if not d or d["status"] != "pending":
            answer("This draft was already handled." if d else "")
            continue
        handled = True
        if action == "s" and len(parts) == 4:  # per-slide choice
            n, pick = int(parts[2]), parts[3]
            if 0 <= n < len(d["slides"]) and pick in ("p", "c", "x"):
                s = d["slides"][n]
                if pick == "p" and not s.get("photo_card"):
                    answer("No photo for this story")
                    continue
                s["choice"] = {"p": "photo", "c": "card", "x": "drop"}[pick]
                answer(f"Story {n + 1} → {s['choice']}")
                text, markup = controls(d)
                tg_quiet("editMessageText", chat_id=owner, message_id=d["tg_message_id"], text=text,
                         disable_web_page_preview=True, reply_markup=markup)
        elif action in ("a", "p", "v"):  # post; "v" = as a Reel; "p" = legacy single-draft "post with photo"
            d["as_reel"] = REELS and action == "v"  # old Reel buttons post pictures once Reels are off
            if action == "p" and d["slides"][0].get("photo_card"):
                d["slides"][0]["choice"] = "photo"
            if not kept(d):
                answer("All stories are dropped – tap Reject instead")
                continue
            d["status"], d["decided_at"] = "approved", now_utc().isoformat()
            answer("🎬 Got it – posting as a Reel now" if d["as_reel"] else "👍 Got it – posting now")
            close_buttons(d, "🎬 Approved – posting Reel…" if d["as_reel"] else "👍 Approved – posting…")
            log(f"Approved: {d['headline']} ({len(kept(d))} stories)")
        elif action == "r":
            d["status"], d["decided_at"] = "rejected", now_utc().isoformat()
            answer("🗑 Rejected")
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
    """Publishes every approved draft right away: tapping Post means post now (no queue, no spacing).
    On autopilot, a pending draft whose veto window has passed counts as approved."""
    rc = 0
    for d in state["drafts"]:
        if d["status"] == "pending" and d.get("auto_post_at") and now_utc() >= datetime.fromisoformat(d["auto_post_at"]):
            if not kept(d):
                d["status"] = "rejected"
                close_buttons(d, "🚫 Not posted – every story was dropped")
                continue
            d["status"], d["auto_posted"] = "approved", True
            log(f"Veto window over; auto-posting {d['id']}")
    for d in [d for d in state["drafts"] if d["status"] == "approved"]:
        if d.get("retry_at") and now_utc() < datetime.fromisoformat(d["retry_at"]):
            continue
        rc = publish_one(d) or rc
    if GRAPH_STATS["calls"]:
        state["ig_usage"] = {"at": now_utc().isoformat(), **GRAPH_STATS}
    return rc


def publish_one(d: dict) -> int:
    k = kept(d)
    if not REELS:
        d["as_reel"] = False  # drafts made while Reels were on now post as pictures
    kind = f"carousel of {len(k) + 1} slides" if len(k) > 1 else ("photo post" if k[0]["choice"] == "photo" else "card post")
    if d.get("as_reel"):
        kind = f"Reel, {len(k)} stor{'ies' if len(k) > 1 else 'y'}"
    if (d.get("attempts") or d.get("container_id")) and not d.get("as_reel"):
        try:
            live = already_published(build_caption(d))
        except Exception as e:
            d["status"], d["error"] = "failed", str(e)
            close_buttons(d, "⚠️ Not retried")
            notify(f"⚠️ Didn't retry \"{d['headline']}\": {e}")
            return 0
        if live:  # an earlier "failed" attempt actually went out: never post it again
            d["status"], d["posted_at"], d["permalink"] = "posted", live["timestamp"], live.get("permalink", "")
            d.pop("retry_at", None)
            close_buttons(d, "✅ Posted")
            log(f"Already live, not reposting: {d['permalink']}")
            return 0
    notify(f"⏳ {'Auto-posting' if d.get('auto_posted') else 'Posting'} to Instagram now: \"{d['headline']}\" ({kind})…")
    close_buttons(d, "⏳ Posting…")
    try:
        if d.get("as_reel"):
            stem = Path(k[0]["card"]).stem.rsplit("-", 1)[0]
            permalink = publish_reel(reel_for(d, f"{stem}-reel.mp4"), build_caption(d))
            d["status"], d["posted_at"], d["permalink"] = "posted", now_utc().isoformat(), permalink
            close_buttons(d, "✅ Posted (Reel)")
            notify(f"✅ Posted as a Reel: {d['headline']}\n{permalink}")
            log(f"Published Reel: {permalink}")
            return 0
        images = [ROOT / (s["photo_card"] if s["choice"] == "photo" else s["card"]) for s in k]
        if len(k) > 1:
            stem = Path(k[0]["card"]).stem.rsplit("-", 1)[0]
            images.insert(0, cover_for(d, k, f"{stem}-cover-final.jpg"))
        permalink = publish([host_image(p) for p in images], build_caption(d), d)
    except RateLimited as e:
        d["attempts"] = d.get("attempts", 0) + 1
        if d["attempts"] < 4:  # try again later instead of losing the post or failing the run
            d["retry_at"] = (now_utc() + timedelta(minutes=40)).isoformat()
            d["error"] = str(e)
            at = datetime.fromisoformat(d["retry_at"]).astimezone(TZ)
            close_buttons(d, f"🕒 Instagram busy – retrying at {at:%H:%M}")
            notify(f"🕒 Instagram is limiting requests right now, so \"{d['headline']}\" didn't go out. "
                   f"I'll retry automatically at {at:%H:%M} (attempt {d['attempts'] + 1} of 4).")
            log(f"Rate limited; retry at {d['retry_at']}: {e}")
            return 0
        d["status"], d["error"] = "failed", str(e)
        close_buttons(d, "⚠️ Failed to post")
        notify(f"⚠️ Gave up on \"{d['headline']}\" after 4 tries – Instagram kept limiting requests:\n{e}")
        log(f"Publish failed after retries: {e}")
        return 0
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


DEDUPE_REQUEST = ROOT / "dedupe.request"


def dedupe(state: dict) -> None:
    """Deletes posts whose caption repeats an earlier post from the last 5 days (keeps the first),
    and marks drafts that really did go out as posted."""
    media = sorted(recent_media(days=5), key=lambda m: m["timestamp"])
    first, extra = {}, []
    for m in media:
        k = _cap_key(m.get("caption"))
        if not k:
            continue
        if k in first:
            extra.append(m)
        else:
            first[k] = m
    deleted, failed = [], []
    for m in extra[:40]:
        try:
            graph("DELETE", m["id"])
            deleted.append(m)
            log(f"Deleted duplicate {m.get('permalink')} ({m['timestamp']})")
        except Exception as e:
            failed.append((m, str(e)))
            log(f"Could not delete {m.get('permalink')}: {e}")
    fixed = 0
    for d in state["drafts"]:
        if d["status"] in ("failed", "approved") and kept(d):
            live = first.get(_cap_key(build_caption(d)))
            if live:
                d["status"], d["posted_at"], d["permalink"] = "posted", live["timestamp"], live.get("permalink", "")
                d.pop("retry_at", None)
                fixed += 1
    msg = (f"🧹 Duplicate cleanup: checked {len(media)} posts from the last 5 days, "
           f"found {len(extra)} duplicate{'s' if len(extra) != 1 else ''}, deleted {len(deleted)}.")
    if fixed:
        msg += f"\nFixed {fixed} draft record{'s' if fixed != 1 else ''}: Instagram reported an error, but the post went out."
    if failed:
        msg += ("\n\nCouldn't delete these, please delete them in the Instagram app:\n"
                + "\n".join(f"• {m.get('permalink')}" for m, _ in failed[:20])
                + f"\nReason: {failed[0][1][:200]}")
    state["dedupe_result"] = {"at": now_utc().isoformat(), "checked": len(media), "duplicates": len(extra),
                              "deleted": [m.get("permalink") for m in deleted],
                              "not_deleted": [m.get("permalink") for m, _ in failed],
                              "reason": failed[0][1][:200] if failed else None}
    notify(msg)
    log(msg)


def reel_selftest(state: dict) -> None:
    """Once: builds a Reel from the newest draft and uploads it to Instagram WITHOUT publishing, to prove Reels work.
    The unpublished upload simply expires on Instagram's side."""
    d = next((x for x in reversed(state["drafts"])
              if x["slides"] and all((ROOT / s["card"]).exists() for s in x["slides"])), None)
    if not d:
        return
    state["reel_selftest"] = {"at": now_utc().isoformat(), "draft": d["id"]}
    try:
        video = reel_for(d, "selftest.mp4")
        state["reel_selftest"]["container"] = upload_reel(video, "Upload test - not published")
        state["reel_selftest"]["ok"] = True
        notify("🎬 Reels are ready: a test Reel uploaded to Instagram fine (it was NOT posted). "
               "Use 🎬 Post as Reel on any draft.")
    except Exception as e:
        state["reel_selftest"].update(ok=False, error=str(e)[:500])
        notify(f"⚠️ Reel test upload failed (nothing was posted):\n{str(e)[:300]}")
    log(f"Reel self-test: {state['reel_selftest']}")


def hourly_draft_due(state: dict) -> bool:
    """Due when it isn't quiet hours and no draft (or hourly attempt) happened in the last 55 minutes."""
    if in_quiet_hours():
        return False
    times = [d["created_at"] for d in state["drafts"]] + [state.get("last_auto_draft_at") or ""]
    latest = max((datetime.fromisoformat(t) for t in times if t), default=None)
    every = float(AUTO.get("every_hours", 1)) if AUTOPILOT else 1.0
    return latest is None or now_utc() - latest >= timedelta(minutes=60 * every - 5)


def run_check(state: dict) -> int:
    """Listens for taps for LISTEN_SECONDS (default 0 = one quick pass), publishing as they arrive.
    Also makes the hourly draft when one is due, so a single 10-minute timer drives everything."""
    deadline = time.monotonic() + int(os.environ.get("LISTEN_SECONDS", "0"))
    rc, first = 0, True
    token = DEDUPE_REQUEST.read_text(encoding="utf-8").strip() if DEDUPE_REQUEST.exists() else ""
    if not DRY_RUN and os.environ.get("IG_ACCESS_TOKEN") and token and state.get("dedupe_done") != token:
        state["dedupe_done"] = token  # once per request, even if it fails part-way
        save_state(state)
        try:
            dedupe(state)
        except Exception as e:
            log(f"Dedupe failed: {e}")
            notify(f"⚠️ Duplicate cleanup failed: {str(e)[:300]}")
        save_state(state)
    while True:
        remaining = int(deadline - time.monotonic())
        # past the deadline we only linger for a due auto-post: keep long-polling Telegram, never spin
        process_taps(state, wait=0 if first else (min(50, remaining) if remaining > 0 else 20))
        expire_stale(state)
        rc = publish_next(state) or rc
        if state.get("draft_requested"):
            save_state(state)
            ensure_claude_cli()
            try:
                rc = run_draft(state, manual=True) or rc
            finally:
                state.pop("draft_requested", None)
        elif first and os.environ.get("AUTO_DRAFT", "1") == "1" and hourly_draft_due(state):
            state["last_auto_draft_at"] = now_utc().isoformat()  # one attempt per hour, even if nothing is new
            save_state(state)
            ensure_claude_cli()
            try:
                rc = run_draft(state) or rc
            except Exception as e:
                log(f"Hourly draft failed: {e}")
                notify(f"⚠️ The hourly draft failed: {str(e)[:300]}")
                rc = 1
        if REELS and first and not state.get("reel_selftest") and os.environ.get("IG_ACCESS_TOKEN") and not DRY_RUN:
            reel_selftest(state)
        first = False
        save_state(state)
        if time.monotonic() >= deadline:
            # a draft that auto-posts within the next few minutes: stay until it goes out, so it isn't
            # left for the next run (10 min later)
            soon = [datetime.fromisoformat(d["auto_post_at"]) for d in state["drafts"]
                    if d["status"] == "pending" and d.get("auto_post_at")]
            soon = [t for t in soon if timedelta(0) < t - now_utc() <= timedelta(minutes=6)]
            if not soon or time.monotonic() >= deadline + 600:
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
            rc = 0
            if not DRY_RUN:  # handle pending taps first, so approvals never wait on the check schedule
                process_taps(state)
                expire_stale(state)
                rc = publish_next(state)
            manual = bool(state.pop("draft_requested", None))  # a /draft that arrived just now
            return run_draft(state, manual=manual) or rc
        if mode == "check":
            return run_check(state)
        print(f"unknown mode {mode!r}; use draft | check | telegram-setup")
        return 2
    except Exception as e:
        if DRY_RUN:
            raise
        err = f"{type(e).__name__}: {e}"[:500]
        log(f"Run failed: {err}")
        prev = state.get("last_error") or {}
        # tell you on Telegram, but not every 10 minutes for the same problem
        if prev.get("error") != err or now_utc() - datetime.fromisoformat(prev["at"]) > timedelta(hours=1):
            notify(f"⚠️ The {mode} run hit an error:\n{err[:350]}")
            prev = {"at": now_utc().isoformat()}
        state["last_error"] = {"at": prev.get("at", now_utc().isoformat()), "mode": mode, "error": err,
                               "last_seen": now_utc().isoformat()}
        return 1
    finally:
        if not DRY_RUN:
            save_state(state)


if __name__ == "__main__":
    sys.exit(main())
