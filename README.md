# Instagram news agent (with Telegram review)

Finds news, drafts original news cards, and sends each draft to you on Telegram.
**Nothing posts to Instagram until you tap ✅ Approve.**

**Draft run (every 3 h):** reads tech and auto RSS feeds → Claude picks one story, tags it
TECH / CARS / BIKES / EV, and
writes the card text + caption using only facts from the feed → renders a 1080×1350 card (no
publisher photos) → sends it to your Telegram with **✅ Approve / ❌ Reject** buttons.

**Check run (every 10 min):** reads your taps → approved drafts are published through the official
Instagram Graph API and you get the post link on Telegram. Rejected drafts are dropped.

Limits (edit `config.json`):

| Setting | Default | Meaning |
|---|---|---|
| `max_drafts_per_day` | 8 | drafts sent to you per day |
| `max_open_drafts` | 4 | stop drafting while this many await review |
| `draft_expiry_hours` | 12 | unreviewed (or approved but not yet posted) drafts expire |
| `max_posts_per_day` | 4 | hard cap on Instagram posts |
| `min_gap_hours` | 1.5 | approved drafts queue so posts are spaced out |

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

### 3. Claude API key
Create a key at <https://console.anthropic.com> → API keys.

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
   `ANTHROPIC_API_KEY`, `IG_USER_ID`, `IG_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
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
- Model: `CLAUDE_MODEL` env var (default `claude-opus-5-5`, ~$0.05–0.08 per draft; `claude-haiku-5-5` is ~20× cheaper).
- Pause everything: **Actions → the workflow → ⋯ → Disable workflow**.
