# Instagram news agent

Posts original news cards to Instagram automatically, every few hours, via GitHub Actions.

**Each run:** reads RSS feeds (tech, India, world, business) → Claude picks one story and writes
the card text + caption, using only facts from the feed → renders a 1080×1350 card (no publisher photos)
→ hosts the image → publishes through the official Instagram Graph API → records it in `state/state.json`.

Limits (edit `config.json`): max **4 posts/day**, at least **4.5 h apart**, only stories from the last
**8 h**, never the same story twice. The workflow runs every 3 hours.

## One-time setup

### 1. Instagram token (Meta)
Your Instagram must be a Business/Creator account linked to a Facebook Page.

1. Go to <https://developers.facebook.com/apps> → **Create app** → type **Business**.
2. Add the **Instagram** product (Graph API with Facebook Login).
3. In **Meta Business Suite → Settings → Users → System users**, create a system user (Admin),
   **Add assets** → your Facebook Page and Instagram account (full control), then **Generate token**
   for your app with these permissions:
   `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, `business_management`.
   A system-user token **does not expire**. (A token from Graph API Explorer works for testing, but
   expires in 1 hour / 60 days.)
4. Find your Instagram user ID:
   `https://graph.facebook.com/v23.0/me/accounts?fields=instagram_business_account&access_token=TOKEN`
   → the `instagram_business_account.id` value is `IG_USER_ID`.

### 2. Claude API key
Create a key at <https://console.anthropic.com> → API keys.

### 3. Image hosting (pick one)
- **Public GitHub repo (default, no extra account):** cards are committed to `cards/` and served from
  `raw.githubusercontent.com`. The repo must be public. Secrets stay private either way.
- **Cloudinary (works with a private repo):** free account at <https://cloudinary.com>; add the three
  `CLOUDINARY_*` secrets below and it's used automatically.

### 4. GitHub
1. Create a repo and push this folder to it.
2. Repo **Settings → Secrets and variables → Actions → New repository secret**:
   - `ANTHROPIC_API_KEY`
   - `IG_USER_ID`
   - `IG_ACCESS_TOKEN`
   - (optional) `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET`
3. Edit `config.json`: set `brand_handle` (shown on every card) and `brand_name`.
4. **Actions → Post news to Instagram → Run workflow** with *dry run* ticked. Download the `cards`
   artifact and check the card; the caption is in the log.
5. Run it once with *dry run* unticked to make a real post. After that the schedule runs on its own.

## Local testing
```
pip install -r requirements.txt
set DRY_RUN=1          # PowerShell: $env:DRY_RUN='1'
set NO_AI=1            # optional: skip Claude, just test feeds + layout
python agent.py        # card goes to cards/, caption printed
```

## Tuning
- Feeds, categories, colours, caps: `config.json`.
- Editorial rules (what to skip, tone, lengths): `SYSTEM` prompt in `agent.py`.
- Model: `CLAUDE_MODEL` env var (default `claude-opus-5-5`, ~$0.05–0.08 per run; `claude-haiku-5-5` is ~20× cheaper).
- Pause posting: **Actions → the workflow → ⋯ → Disable workflow**.
