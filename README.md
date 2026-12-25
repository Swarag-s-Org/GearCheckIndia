# Instagram news agent (with Telegram review)

Finds news, drafts original news cards, and sends each draft to you on Telegram.
**Nothing posts to Instagram until you tap ✅ Approve.**

**Draft run (hourly, 7 AM–11 PM IST):** first handles any taps waiting on Telegram, then reads
tech and auto RSS feeds → Claude picks the 1–4 stories worth posting this hour and writes the slide
text and a conversational caption, using only facts from the feeds → renders a card for each story,
a version with the article's photo where one is available, and a cover slide → sends the draft to
your Telegram.

**On Telegram you decide per story:** 🖼 Photo / 🗂 Card / 🚫 Drop, then **✅ Post** or **❌ Reject**.
One story kept → a normal post; 2–4 kept → a carousel (cover + one slide per story, caption numbered
1️⃣ 2️⃣ … with each source, plus "📷 image" credit on photo slides). Slides default to the card design.
Photo slides use other people's photos: prefer them for official manufacturer images, and use the
card for spy shots, watermarked or agency photos (copyright strikes can get an account disabled).

**Check run (every 10 min):** stays connected to Telegram for ~7 minutes so taps respond in seconds,
then publishes approved drafts through the official Instagram Graph API. The bot messages you
⏳ when posting starts, ✅ with the link when it's live, or 🕒 if it's queued behind a limit.

**Draft on demand:** send `/draft` to the bot. The next check run that's listening makes a draft
straight away, even during quiet hours or when the hourly limits are reached. Commands from anyone
other than your chat are ignored.

Limits (edit `config.json`):

| Setting | Default | Meaning |
|---|---|---|
| `quiet_hours` | [23, 7] | no new drafts between 11 PM and 7 AM (taps are still handled) |
| `max_stories_per_post` | 4 | stories per carousel |
| `max_drafts_per_day` | 17 | drafts sent to you per day |
| `max_open_drafts` | 4 | stop drafting while this many await review |
| `draft_expiry_hours` | 12 | unreviewed (or approved but not yet posted) drafts expire |
| `max_posts_per_day` | 8 | hard cap on Instagram posts (a carousel counts as one) |
| `min_gap_hours` | 1 | approved drafts queue so posts are spaced out |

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

GitHub's scheduled runs can start a few minutes late, so a post may take 10–20 minutes after you approve it.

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
