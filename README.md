# Agent HQ

An AI clipping team that runs on your own server.

- **Clip Studio** (`clips.` address): add a long video by link or upload. The agents transcribe it, pick the best moments, and cut vertical 9:16 clips with burned-in captions. You approve each clip, then download it and post it.
- **Trend Scout** (Trending page in Clip Studio): every few hours it finds long videos that are taking off right now, scores how clippable each one is, and lists them for you. Tap **Clip this** to send one to the queue.
- **n8n** (`n8n.` address): automations, like the Scout workflow that sends a channel's new uploads to Clip Studio every 6 hours.

| Agent (floor 1) | What runs it |
|---|---|
| Trend Scout | Built into Clip Studio (`clipper/app/scout.py`): YouTube search, trending lists and your campaign channels, scored and rated by the AI |
| Channel Scout | n8n workflow `n8n/youtube-channel-scout.json` (optional: Trend Scout also watches campaign channels) |
| Transcriber | faster-whisper, running on the server |
| Editor-in-Chief | Any AI key you add: Gemini (free), Groq (free), Claude or OpenAI. Falls back to a simple pick with no key |
| Cutter | ffmpeg: 9:16, captions, watermark |
| Rules checker + approvals | You, on the Review page |
| Poster | You, from your phone or tablet apps, for now |

## Install

On a fresh Ubuntu 24.04 server (4 GB RAM or more), as root:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/goodvibesncreations-hue/agent-hq/main/setup.sh)
```

It asks for any AI keys you have (one is enough, and you can skip all of them) and a Clip Studio password, then prints your two web addresses. Running the same command again updates everything and keeps your settings.

## Autopilot (hands-free mode)

Open **Autopilot** in Clip Studio:

1. **Sources.** Add one campaign source per line: a Twitch or YouTube channel link, a Kick or YouTube video link, or a campaign's Google Drive folder (shared as "Anyone with the link"):
   `link | campaign name | watermark | #tag | clips per section | rules`
2. Every few hours it checks the sources for new videos and streams. Long streams are clipped in sections, spread across the stream.
3. Clips scoring at or above **Auto-approve** go straight to the posting queue. The rest wait on Review.
4. **Posting** goes through [Upload-Post](https://upload-post.com). The free plan allows 10 posts a month. Connect your YouTube channel there, then paste the API key and profile name on the Autopilot page and tick **Post approved clips automatically**.

Transcription uses Groq's free speech-to-text when a Groq key is saved, and falls back to the server otherwise.
Most campaigns still require you to submit each post's link on Content Rewards yourself.

## Everyday use

1. Open Clip Studio and paste a video link, or upload a file.
2. Wait. Expect roughly 10–20 minutes per hour of video on a 4 GB server.
3. **Review:** watch each clip, then tap Approve or Reject.
4. **Approved:** download the clip, copy the caption, post it, then tap **Mark as posted**.

## Settings (`/opt/agent-hq/.env`)

| Setting | Default | Meaning |
|---|---|---|
| `WHISPER_MODEL` | `base` | `small` is more accurate but about 3x slower |
| `DEFAULT_CLIPS` | `5` | clips per video |
| `AI_ORDER` | `anthropic,openai,gemini,groq` | which AI to try first; if one fails, the next is used |
| `GEMINI_MODEL`, `GROQ_MODEL`, `OPENAI_MODEL`, `CLAUDE_MODEL` | auto | force a specific model |
| `KEEP_SOURCE` | `false` | keep the long video after clipping |

After editing: `cd /opt/agent-hq && docker compose up -d`. To add or change an AI key: `bash /opt/agent-hq/set-key.sh`.

Groq's free tier allows only a few thousand words per minute, so very long videos (over about 30 minutes) work better with Gemini.

## Trend Scout

Open **Trending** in Clip Studio, then **Scout settings**:

- **Campaign channels**: channels you're allowed to clip, one per line: `@handle | campaign name | watermark | #tag | clips`. Their new uploads are listed first with a green Campaign badge, and Clip this uses that campaign's watermark, tag and clip count.
- **Search words** and **trending lists**: where to look for videos that are blowing up. These get a "Check permission" badge, because clipping other creators without permission risks copyright strikes.
- **Auto-send**: send the top campaign-channel finds (score 50+) straight to the clipping queue each run. Only campaign channels are ever auto-sent.
- **YouTube key** (free, recommended): in console.cloud.google.com, create a project, enable **YouTube Data API v3**, then Credentials → Create API key. Paste it in Scout settings. Without a key the scout uses a basic search with no upload times or like counts. A run with 4 search words uses about 450 of the key's 10,000 free daily units.

How the score works: views per hour since upload (the biggest part), likes and comments per view, a length that suits clipping (20 min to 3 h), freshness, and talk-heavy titles. With an AI key, the AI also rates the top 15 new finds and writes the best clip angle.

API: `GET /api/finds`, `POST /api/finds/{video_id}/clip|dismiss|restore`, `POST /api/scout/run`, `GET /api/scout`.

## Using the Scout workflow

In n8n, go to **Workflows → Import from file**, then choose `n8n/youtube-channel-scout.json`. Paste the channel ID and campaign name, then activate it. Clip Studio skips videos it has already seen.

## Troubleshooting

- **"Sign in to confirm you're not a bot"**: YouTube often blocks downloads from servers. Open **Cookies** in Clip Studio and upload a cookies.txt from a signed-in browser (use a spare Google account). The page has step-by-step instructions, warns when cookies expire, and restarts blocked jobs when you upload. Or upload the video file instead. The Trend Scout isn't affected when it has a YouTube API key.
- **A job failed:** the error shows under the job. Tap Retry.
- **Logs:** `cd /opt/agent-hq && docker compose logs -f clipper`

## API (for n8n)

From inside the server, the base address is `http://clipper:8000`.

- `POST /api/jobs` with `{"url", "campaign", "clips", "mode": "blur|crop", "watermark", "tag", "rules"}`. Returns 409 if the video was already added.
- `GET /api/clips?status=pending|approved|posted`
- `POST /api/clips/{id}/approve|reject|posted`
- `GET /api/status`

Only clip videos you have permission to clip, such as campaign content.
