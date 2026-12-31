# Instagram news agent (with Telegram review)

Finds news, drafts original news cards, and sends each draft to you on Telegram.
**Nothing posts to Instagram until you tap ✅ Approve.**

**Autopilot (on by default, `autopilot` in config.json):** a draft is made every hour
(7 AM–midnight IST) and posts itself 5 minutes later unless you tap ❌ Reject on Telegram. It uses the
source photo where one exists (card otherwise) and posts as a carousel (single picture post for one story). Reels are off (`"reels": false`). You can still change
photo/card/drop or tap a Post button to post at once. Set `"enabled": false` to go back to
review-only, where nothing posts until you tap Post.

**Hourly draft (7 AM–midnight IST, made by the first check run each hour):** reads
~29 RSS feeds (India, world, cricket and sports, films, business, viral, tech and gadgets, cars and bikes)
→ Claude picks the 1–4 stories most likely to get reach this hour and writes the slide
text and a conversational caption, using only facts from the feeds → renders a card for each story,
a version with the article's photo where one is available, and a cover slide → sends the draft to
your Telegram.

**On Telegram you decide per story:** 🖼 Photo / 🗂 Card / 🚫 Drop, then **✅ Post** or **❌ Reject**.
One story kept → a normal post; 2–4 kept → a carousel (cover + one slide per story, caption numbered
1️⃣ 2️⃣ … with each source, plus "📷 image" credit on photo slides). Slides default to the card design.
Photo slides use other people's photos: prefer them for official manufacturer images, and use the
card for spy shots, watermarked or agency photos (copyright strikes can get an account disabled).

**Reels:** every draft also comes with a 🎬 Reel preview: a 9:16 video of the cover and each story
(slow zoom, cross-fades, ~4 s per story). Tap **🎬 Post as Reel** instead of ✅ Post to publish it as a Reel;
it uses your photo/card/drop choices. Music comes from tracks you put in `music/` (see `music/README.md`);
without tracks, Reels are silent. Videos are uploaded straight to Instagram, nothing extra to host.

**Check run (every 10 min):** makes the hourly draft when one is due, and stays connected to Telegram
for ~7 minutes so taps respond in seconds; approved drafts are published through the official Instagram Graph API. The bot messages you
⏳ when posting starts and ✅ with the link when it's live. Tapping Post publishes right away: no queue.

**Draft on demand:** send `/draft` to the bot. The next check run that's listening makes a draft
straight away, even during quiet hours or when the hourly limits are reached. Commands from anyone
other than your chat are ignored.

Limits (edit `config.json`):

| Setting | Default | Meaning |
|---|---|---|
| `quiet_hours` | [0, 7] | no new drafts between midnight and 7 AM IST (taps and `/draft` still work) |
| `max_stories_per_post` | 1 | stories per post (1 = one article per post; 2-4 = carousel roundups) |
| `max_drafts_per_day` | 0 | 0 = no limit; drafts sent to you per day (17 hourly slots plus room for `/draft`) |
| `max_open_drafts` | 4 | stop drafting while this many await review |
| `draft_expiry_hours` | 12 | unreviewed (or approved but not yet posted) drafts expire |
| `max_posts_per_day` | 0 | 0 = no limit; once this many posts went out today, no more automatic hourly drafts (`/draft` and posts you approve still work) |

## One-time setup

### 1. Instagram token
Follow the walkthrough: Meta Business Suite system user → token with `instagram_basic`,
`instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, `business_management`
(expiration: Never) → find your `IG_USER_ID` via
`https://graph.facebook.com/v23.0/me/accounts?fields=instagram_business_account&access_token=TOKEN`.

### 2. Telegram bot
1. In Telegram, open **@BotFather** → `/newbot` → choose a name and username → copy the **bot token**.
2. Open your new bot and send it `/start`.
3. Find your chat id (PowerShell, in this folder):
   ```powershell
   $env:TELEGRAM_BOT_TOKEN = Read-Host "Bot token"
   python agent.py telegram-setup
   ```
   Your `chat id` number is `TELEGRAM_CHAT_ID`. Only taps from this id can approve posts.

### 3. Claude (uses your Claude Pro/Max subscription, no API key)
Run once on your PC; it opens a browser to log in and prints a long-lived token (starts `sk-ant-oat`):
```powershell
& "$env:USERPROFILE\.vscode\extensions\anthropic.claude-code-2.1.354-win32-x64\resources\native-binary\claude.exe" setup-token
```
(or just `claude setup-token` if Claude Code is on your PATH). Save it as the GitHub secret
`CLAUDE_CODE_OAUTH_TOKEN`. Drafts count toward your plan's usage limits (about 8 short requests a day).
The token lasts about a year; if it stops working the bot tells you on Telegram and you rerun `setup-token`.
Alternatively, set an `ANTHROPIC_API_KEY` secret instead to use pay-per-use API billing.

### 4. Image hosting (pick one)
- **Public GitHub repo (default):** cards are committed to `cards/` and served from
  `raw.githubusercontent.com`. Secrets stay private. Note that draft cards, including rejected ones,
  are visible in the public repo.
- **Cloudinary (works with a private repo):** free account at <https://cloudinary.com>; add the three
  `CLOUDINARY_*` secrets and it's used automatically. With a private repo, change the check schedule
  in `.github/workflows/post.yml` from `*/10` to `*/30` to stay within the 2,000 free Actions
  minutes per month.

### 5. GitHub
1. Create a repo and push this folder.
2. **Settings → Secrets and variables → Actions**, add:
   `CLAUDE_CODE_OAUTH_TOKEN`, `IG_USER_ID`, `IG_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
   (optional `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET`).
3. Set `brand_handle` in `config.json`.
4. **Actions → Instagram news agent → Run workflow → mode: draft.** A draft should arrive on Telegram.
   Tap Approve, then run it again with **mode: check** (or wait up to ~10 min). From then on it runs by itself.

### 6. Keep it running (cron-job.org)
GitHub's own schedule (`schedule:` in the workflow) never started for this repo, so a free outside timer
starts the check run every 10 minutes instead:
1. GitHub → Settings → Developer settings → Fine-grained tokens → **Generate new token**: resource owner
   = the repo's owner, **only this repository**, permission **Actions: Read and write**. Copy the token.
2. cron-job.org → **Create cronjob**: URL
   `https://api.github.com/repos/Swarag-s-Org/GearCheckIndia/actions/workflows/post.yml/dispatches`,
   every 10 minutes. Advanced: method **POST**; headers `Authorization: Bearer <token>`,
   `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`; body
   `{"ref":"main","inputs":{"mode":"check"}}`. A test run should answer **204**.
3. Turn on cron-job.org's failure emails: an expired token shows up there as 401. Renew the token before
   it expires and paste the new one into the job's Authorization header.

## Local testing
```powershell
pip install -r requirements.txt
$env:DRY_RUN='1'; $env:NO_AI='1'   # NO_AI optional: skip Claude, test feeds + layout
python agent.py draft              # card goes to cards/, caption printed, nothing sent
```

## Tuning
- Feeds, categories, colours, limits: `config.json`.
- Editorial rules (what to skip, tone, lengths): `SYSTEM` prompt in `agent.py`.
- Model: `CLAUDE_MODEL` env var (default: your Claude Code default model; with an API key, `claude-opus-5-5`).
- Pause everything: **Actions → the workflow → ⋯ → Disable workflow**.

## Removing duplicate posts

Instagram sometimes answers a post with an error (for example `4/2207051`) even though the post went live.
The agent now checks the account before reporting a failure or retrying, so it never posts the same caption twice.

To clean up repeats, put any new text in `dedupe.request` and push. The next run deletes every post whose
caption repeats an earlier post from the last 5 days, keeps the first one, and reports on Telegram.
Posts it can't delete are listed there so you can delete them in the Instagram app.

## Growth features

- **Posting times** (`autopilot.post_times`, IST): a draft at 08:00, 11:00, 13:30, 17:30, 19:30 and 21:30, each
  posting itself 5 minutes later unless you reject it. `/draft` still adds one any time (no daily cap while `max_posts_per_day` is 0). Send the bot a news link, a forwarded post, plain news text or a picture of the news (Inshorts card, screenshot) to get a draft of that story. Send a topic (`electric scooters`, or `/topic electric scooters`) and it searches the web for the latest news on it. `autopilot.section_slots` reserves posting times for a section (11:00 tech, 17:30 auto); if nothing good is there, any topic is used.
- **Explainer slides** (`explainer`): for a one-story post Claude reads the full article and adds 2-4 slides
  ("What happened", "Why it matters", ...), only from facts in the article. Toggle per draft with 📚 on Telegram.
- **Reels** (`reels`): one-story Reels open with the hook on screen in the first second, then the headline and
  2-3 key points animate in over the article photo (or the brand background if you pick the card), ending on a
  follow card. Autopilot posts a Reel when the voice was recorded and pictures when it wasn't (`autopilot.reel_when_voice`; set it to false to alternate via `autopilot.formats`). Add licensed tracks to `music/` for sound.
- **Stories** (`share_to_story`): every new post is also put on your Story as a 9:16 image. Never retried.
- **Performance**: each morning the agent reads every recent post's numbers (reach, saves, shares with the
  `instagram_manage_insights` permission; likes + comments without it) and the follower count. A weekly report
  arrives on Telegram every Monday morning, or any time with `/report`. Claude sees what performed best when it
  picks the next stories.

## Voiced Reels

One-story Reels are read aloud (`voice` in `config.json`) by [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M),
an open-source voice (Apache 2.0) that runs inside the GitHub job: no account, key or usage limit.
Claude writes a 40-55 word script from the article; each line of text appears as it is spoken, with music very
quietly underneath. The voice is recorded once with the draft (`cards/*-voice.m4a`), so the posted Reel sounds like
its Telegram preview. Voiced Reels carry Instagram's "AI info" label. If the voice fails, the Reel is music only.

`"enabled": false` returns to music-only Reels. Other female voices: `hf_beta`, `bf_emma`, `af_heart`.
