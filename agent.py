"""Instagram news agent.

Each run: fetch RSS feeds -> Claude picks one story and writes the card text + caption
-> render an original news card -> host the image publicly -> publish via the
Instagram Graph API -> record it in state/state.json.

Env vars (see README): ANTHROPIC_API_KEY, IG_USER_ID, IG_ACCESS_TOKEN,
optional CLOUDINARY_CLOUD_NAME/_API_KEY/_API_SECRET, CLAUDE_MODEL, GRAPH_API_VERSION,
DRY_RUN=1 (render + print, never post), NO_AI=1 (skip Claude; for local layout tests).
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

from card import render_card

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


def log(msg: str) -> None:
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- state
def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"posted": []}


def save_state(state: dict) -> None:
    state["posted"] = state["posted"][-500:]
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def posted_at(p: dict) -> datetime:
    return datetime.fromisoformat(p["posted_at"])


# ---------------------------------------------------------------- feeds
def clean(text: str, limit: int) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def story_id(link: str, title: str) -> str:
    return hashlib.sha1((link or title).encode()).hexdigest()[:16]


def fetch_candidates(state: dict) -> list[dict]:
    seen = {p["id"] for p in state["posted"]} | {p.get("title", "").lower() for p in state["posted"]}
    cutoff = datetime.now(timezone.utc) - timedelta(hours=CONFIG["lookback_hours"])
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
            out.append({
                "id": sid, "category": feed["category"], "source": feed["source"],
                "title": title, "summary": clean(e.get("summary", ""), 600),
                "link": link, "hours_ago": round((datetime.now(timezone.utc) - published).total_seconds() / 3600, 1),
            })
            count += 1
            if count >= CONFIG["max_items_per_feed"]:
                break
    log(f"{len(out)} fresh candidates from {len(CONFIG['feeds'])} feeds")
    return out


# ---------------------------------------------------------------- Claude
SYSTEM = """You are the editor of an Instagram news page that posts neutral, factual news cards.
From the candidate stories, choose at most ONE to post now, then write the card text and caption.

Rules:
- Use ONLY facts stated in the candidate's title and summary. Never add numbers, names, quotes or context that are not there. If the summary is too thin to write an accurate card, pick another story or skip.
- Neutral, plain-language tone. No opinions, no clickbait, no emojis in the headline. Attribute claims ("police said", "according to the report") the way the source does.
- Prefer significant, broadly interesting stories. Prefer categories that have had fewer posts today, so the page stays balanced across tech, India, world and business.
- Do NOT pick: a story that duplicates or closely follows one already posted (see recent posts), live blogs, opinion/analysis pieces, sponsored or promotional items, quizzes, horoscopes, celebrity gossip, unverified rumours, or stories centred on graphic violence, suicide or the identity of minors or victims.
- If nothing is suitable, set post=false and explain in reason.

Output fields:
- headline: max 90 characters, sentence case, accurate.
- summary: 2-3 short sentences, max 260 characters, for the card image.
- caption: 2-4 sentences for the Instagram caption expanding slightly on the summary (still only source facts), max 600 characters. Do not include hashtags or the source line in it.
- hashtags: 4-8 relevant hashtags without the # sign, no spaces.
- candidate_index: index of the chosen candidate (-1 if post=false)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "post": {"type": "boolean"},
        "candidate_index": {"type": "integer"},
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
    "required": ["post", "candidate_index", "headline", "summary", "caption", "hashtags", "reason"],
    "additionalProperties": False,
}


def choose_story(candidates: list[dict], state: dict) -> dict | None:
    today = datetime.now(TZ).date()
    todays = [p for p in state["posted"] if posted_at(p).astimezone(TZ).date() == today]
    counts = {c: sum(p["category"] == c for p in todays) for c in CONFIG["categories"]}
    recent = [p["title"] for p in state["posted"]
              if posted_at(p) > datetime.now(timezone.utc) - timedelta(hours=48)]
    listing = [{"index": i, **{k: c[k] for k in ("category", "source", "title", "summary", "hours_ago")}}
               for i, c in enumerate(candidates)]

    if NO_AI:  # layout testing only - no editorial judgement
        c = candidates[0]
        return {"post": True, "candidate_index": 0, "headline": c["title"][:90],
                "summary": c["summary"][:260] or c["title"], "caption": c["summary"][:600],
                "hashtags": ["news", c["category"]], "reason": "NO_AI test mode"}

    import anthropic
    client = anthropic.Anthropic()
    user = (f"Posts today by category: {json.dumps(counts)}\n"
            f"Recently posted headlines (avoid duplicates): {json.dumps(recent, ensure_ascii=False)}\n\n"
            f"Candidates:\n{json.dumps(listing, ensure_ascii=False, indent=1)}")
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
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


def validate(choice: dict, candidates: list[dict]) -> dict | None:
    if not choice or not choice.get("post"):
        log(f"Nothing to post: {choice.get('reason') if choice else 'no decision'}")
        return None
    i = choice["candidate_index"]
    if not (0 <= i < len(candidates)) or not choice["headline"].strip() or not choice["summary"].strip():
        log(f"Invalid choice from model, skipping: {choice}")
        return None
    tags = []
    for t in choice["hashtags"][:8]:
        t = re.sub(r"[^\w]", "", t)
        if t:
            tags.append("#" + t)
    choice["hashtags"] = tags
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

    # Default: commit the card to this (public) GitHub repo and use its raw URL.
    repo, branch = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_REF_NAME", "main")
    if not repo:
        raise RuntimeError("No image host: set CLOUDINARY_* or run inside GitHub Actions (public repo).")
    rel = path.relative_to(ROOT).as_posix()
    subprocess.run(["git", "add", rel], cwd=ROOT, check=True)
    subprocess.run(["git", "commit", "-m", f"card: {path.name}"], cwd=ROOT, check=True)
    subprocess.run(["git", "push"], cwd=ROOT, check=True)
    url = f"https://raw.githubusercontent.com/{repo}/{branch}/{rel}"
    for _ in range(12):  # wait for the raw CDN to serve it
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


# ---------------------------------------------------------------- main
def main() -> int:
    state = load_state()
    now = datetime.now(timezone.utc)
    today = datetime.now(TZ).date()
    todays = [p for p in state["posted"] if posted_at(p).astimezone(TZ).date() == today]
    if not DRY_RUN:
        if len(todays) >= CONFIG["max_posts_per_day"]:
            log(f"Daily cap reached ({len(todays)}); nothing to do.")
            return 0
        if state["posted"] and now - posted_at(state["posted"][-1]) < timedelta(hours=CONFIG["min_gap_hours"]):
            log("Last post was too recent; waiting for the next run.")
            return 0

    candidates = fetch_candidates(state)
    if not candidates:
        log("No fresh stories.")
        return 0
    choice = validate(choose_story(candidates, state), candidates)
    if not choice:
        return 0
    story = candidates[choice["candidate_index"]]
    cat = CONFIG["categories"][story["category"]]
    log(f"Chosen [{story['category']}] {story['source']}: {story['title']}")

    card = render_card(
        CARDS_DIR / f"{datetime.now(TZ):%Y%m%d-%H%M}-{story['id'][:8]}.jpg",
        headline=choice["headline"], summary=choice["summary"], category_label=cat["label"],
        accent=cat["color"], source=story["source"], date_text=f"{datetime.now(TZ):%d %b %Y}",
        brand=CONFIG["brand_handle"])
    caption = (f"{choice['headline']}\n\n{choice['caption'].strip()}\n\n"
               f"Source: {story['source']}\n{story['link']}\n\n{' '.join(choice['hashtags'])}")[:2200]

    if DRY_RUN:
        log(f"DRY RUN - card saved to {card}\n----- caption -----\n{caption}\n-------------------")
        return 0

    url = host_image(card)
    permalink = publish(url, caption)
    log(f"Published: {permalink}")
    state["posted"].append({"id": story["id"], "title": story["title"], "category": story["category"],
                            "source": story["source"], "link": story["link"],
                            "permalink": permalink, "posted_at": now.isoformat()})
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
