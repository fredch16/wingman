# Wingman

Wingman is an AI-assisted creator comment inbox for prioritizing conversations,
drafting replies in a creator's voice, learning from edits, and publishing
responses without leaving the workflow.

The project started as a hackathon MVP at the Cursor Social Media Hackathon in
Stuttgart in July 2026, where it won second place. Since then, Wingman has
evolved into a tool I use daily to manage real creator conversations: it syncs
comments, ranks what deserves attention, prepares contextual replies, learns
reusable preferences, and posts approved text directly to YouTube or Instagram.

## What Wingman does

- Discovers every upload on an authenticated YouTube channel.
- Discovers Instagram Reels and posts through the Instagram Graph API.
- Synchronizes top-level comments with full pagination and incremental refreshes.
- Detects existing creator replies and keeps completed threads out of the inbox.
- Classifies comments by priority, category, reply-worthiness, and research need.
- Generates editable replies from creator, video, comment, and thread context.
- Publishes replies to the originating platform and removes completed
  conversations immediately.
- Learns durable voice preferences from changes to AI drafts.
- Learns video-specific model answers for recurring questions.
- Prefills review-ready replies with video-specific keyword automations.
- Preserves ignored conversations in a separate view.
- Supports a fast keyboard-driven review workflow.
- Supports persistent light, dark, and system-following appearance modes.

Wingman stores its working state in SQLite. Existing databases are migrated
automatically as fields are added.

## Daily workflow

The main screen is a two-pane inbox. Conversations are ranked on the left; the
selected comment, context, and editable reply are shown on the right.

1. Synchronize the latest comments.
2. Optionally classify new conversations individually or with **Classify**.
3. Use **Generate** to create every missing draft, or select **Only rated above
   0.2** first to limit generation to higher-priority classified comments.
4. Review or edit the selected reply.
5. Optionally teach Wingman a creator-wide preference or video-specific answer.
6. Post the reply. The completed conversation fades out and the next one opens.
7. Hide conversations that do not need a response.

The sidebar **Refetch** controls run synchronization without restarting the
application: **All** refreshes YouTube then Instagram, while **YT** and **IG**
refresh only that platform. Refetch, bulk classification, and bulk generation
run in the background and display live item counts and progress in the sidebar.
Only one long-running workflow runs at a time to avoid competing database writes.

AI is optional for replying. Every conversation opens with an empty response
editor, so you can type a manual reply and press `Ctrl+Enter` to post it
directly to YouTube or Instagram without classifying, generating, or approving
it first. You can also type a rough answer, tone note, or instruction and then
choose **Generate Draft**: Wingman treats the existing text as explicit reply
direction and shapes the generated answer around it. Directions are saved while
you browse and are also used by bulk generation when that comment is reached.
An empty editor keeps the normal generation behavior. **Generate Draft** remains
available beside the direct post action.
Posting now queues the reply locally and lets you continue through the inbox
immediately. A single background worker sends queued replies in order. If a
send fails, Wingman shows the error in the inbox; check the platform before
retrying, since a timed-out request may still have published. Unsent queued
replies resume after an app restart, but interrupted in-flight sends are not
automatically retried to avoid duplicates.

### Keyboard controls

On macOS, `Cmd` also works wherever `Ctrl` is listed below. All existing
`Ctrl` shortcuts remain available, including on macOS.

| Key | Action |
| --- | --- |
| `j` | Select the next comment |
| `k` | Select the previous comment |
| `r` or `g` | Generate or regenerate the selected reply |
| `Ctrl+g` | Generate all missing drafts using the current batch scope |
| `Ctrl+x` | Cancel active single and batch reply generation |
| `e` or `a` | Focus the reply editor |
| `Ctrl+Enter` | Post the selected reply |
| `h` | Hide the selected conversation |
| `o` or `O` | Open the source comment in a new tab |
| `Esc` | Leave the reply editor |

Shortcuts are inactive while typing, apart from `Ctrl+Enter`, `Ctrl+x`, and
`Esc`.

Use **Settings → Appearance** to choose Light, Dark, or System. The preference
is stored in the current browser, and System mode follows live device-theme
changes without requiring an application restart.

## Keyword automations

Open **Automations** in the sidebar to create a review-first response rule:

1. Select one stored YouTube video or Instagram post. Available thumbnails are
   shown beside each item.
2. Enter comma-separated, case-sensitive keyword variations such as
   `PCB, pcb, Pcb`.
3. Enter replies in one box, one complete reply per line. Inbox prefill uses
   the first line; AutoDM rotates through all lines.

When a comment on that specific video contains any configured string, Wingman
places the default response in the normal reply editor and identifies the
matched keyword. Matching is a simple case-sensitive substring comparison. The
response remains fully editable and is never posted automatically; review it,
then use `Ctrl+Enter` or the platform post button. Automations can be edited,
paused, enabled, or deleted from the same page.

For YouTube, choose **YouTube auto-reply** instead of Inbox prefill to post a
configured public reply when a future comment on the selected video matches a
keyword. This mode is opt-in per video; comments from before the rule was
created, edited, or re-enabled are not sent. Replies go out with the ten-minute
comment check described below, not instantly.
Wingman records each attempt to prevent duplicates, skips creator comments and
threads that already have replies, and shows failures in Automations activity.
Failed or interrupted sends are never automatically retried because the
platform might already have accepted the post.

The **Analytics** page in the sidebar summarizes recorded automation attempts
across both platforms and videos. A trigger is counted once per unique comment
ID, so repeated syncs cannot inflate the total. Public replies, completed
Instagram follow-up DMs, and current failures are shown separately. Historical
deliveries remain in the totals even if their automation rule is deleted;
manual replies and activity before Wingman began recording deliveries are not
included. These figures are calculated from the delivery records rather than
stored as a separate counter.

### Instagram DM opt-in

Create an **AutoDM** rule for one stored Instagram Reel or post. Enter
comma-separated keywords, a public acknowledgement (for example, “Check your
DMs for my question”), an opening DM asking whether the viewer wants the
resource, an editable opt-in button label, and a follow-up DM. Add up to three
follow-up link buttons with separate label and URL fields. If no buttons are
configured, the follow-up is sent as plain text. DM keyword
matching is case-insensitive by default; **Exact comment** instead requires
the full comment to match the keyword, including case. Existing review-first
rules are unchanged.
Enter public-reply variants on separate lines in the same replies box; Wingman
cycles through them for successive matching comments.

Click **Run on new matching comments** on the rule to process comments that
arrived after the rule was created. Wingman sends the opening private reply with
an inline opt-in button, then posts the public acknowledgement only
if Meta accepts that DM. It records each comment ID before sending, so reruns
do not resend messages, including after an uncertain network failure. The
Automations page shows recent delivery status and errors. Only comments within
Meta's seven-day private-reply window are considered. Once the signed webhook is
configured and subscribed to **comments**, new matching top-level comments
start this flow automatically. The webhook currently runs in the Flask request;
a persistent background worker is not included yet.
Other new top-level Instagram comments are saved directly to the inbox by the
webhook. Successfully automated comments are hidden from the active inbox;
failed deliveries remain available for manual attention. A repeated webhook
event updates the same comment instead of creating a duplicate.

To enable the button follow-up, set `INSTAGRAM_APP_SECRET` (from Instagram's
API setup with Instagram login, not the parent Meta app settings) and
`INSTAGRAM_WEBHOOK_VERIFY_TOKEN` in `.env`, expose the webhook-only listener over
HTTPS, and configure Meta's Instagram **comments** and **messages** webhook callback as
`https://YOUR_HOST/webhooks/instagram` using that verify token. Meta must send
`X-Hub-Signature-256`; unsigned events are rejected. When the viewer taps **Yes
please**, Wingman verifies the event, checks that the sender is the recipient
of the original DM, and sends the follow-up once. The follow-up requires the
`instagram_business_manage_messages` permission. Do not expose the app
publicly without access controls for its dashboard. Test the button with a new
comment first: accepting a private reply at the API does not by itself prove
that Instagram rendered the button or delivered the message.
After setting up fields in Meta's dashboard, the Instagram professional account
must also be subscribed via Meta's `POST /me/subscribed_apps` API with
`subscribed_fields=comments,messages,messaging_postbacks`. Dashboard callback
verification alone does not activate real comment events. Confirm this with
`GET /me/subscribed_apps` using the same Instagram access token Wingman uses.

For a local webhook test, run
`.venv/bin/python -m wingman.instagram.webhook_server` in one terminal. This separate
listener binds to `127.0.0.1:5001` (or `WINGMAN_WEBHOOK_PORT`) and returns 404
for every dashboard route. In another terminal run
`cloudflared tunnel --url http://127.0.0.1:5001`. Copy the generated HTTPS
hostname and add `/webhooks/instagram` for Meta's callback URL. The quick-tunnel
hostname changes when restarted; update the Meta callback each time. Keep both
processes running while testing. For always-on use, use a stable hostname and
supervised services instead of a quick tunnel.

### Raspberry Pi deployment

On a 64-bit Pi with Python 3.11+, copy the application and the required local
state into `/home/fred/wingman-hackathon`. Keep `.env`, OAuth files, and the
SQLite database out of Git, and set credential file permissions to `600`.
Create a virtual environment there and install the package with
`python3 -m venv .venv && .venv/bin/python -m pip install -e .`.

The two systemd units in `deploy/` run the dashboard on loopback port 5000 and
the webhook-only app on loopback port 5001. Install and start them on the Pi:

```bash
sudo cp deploy/wingman-web.service deploy/wingman-webhook.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wingman-web wingman-webhook
systemctl status wingman-web wingman-webhook
```

Tailscale Funnel can give the webhook a stable public HTTPS URL without moving
the domain's DNS. After installing and joining Tailscale on the Pi, run
`tailscale funnel --bg 5001` and use its HTTPS hostname plus
`/webhooks/instagram` as Meta's callback. Enable Funnel only for port 5001:
port 5000 contains the unprotected dashboard and must stay private. For local
dashboard access over SSH, use
`ssh -L 5080:127.0.0.1:5000 fred@wingman-pi.local` and open
<http://127.0.0.1:5080>. Switch Meta's callback only after the new HTTPS
endpoint passes verification, then test one fresh comment end to end.

## Setup

### Automatic Pi deployment

Pushing to `main` runs the **Deploy to Pi** GitHub Actions workflow on the
`wingman-pi` self-hosted ARM64 runner. It installs dependencies in a separate
checkout, runs the test suite, and calls `deploy/deploy-pi.sh`. You can also
run the workflow manually on `main` from GitHub's Actions tab.

The deployment backs up application files to `/home/fred/wingman-deploy-backups`,
updates `/home/fred/wingman-hackathon`, and restarts the dashboard and webhook
services. It checks both listeners and the served JavaScript before recording
the commit in `.deployed-revision`. Failed deployments restore the code backup;
dependency updates and database migrations are not rolled back automatically.
Credentials, `.env`, `creator.md`, and database state are never copied from Git.

The runner runs as `fred` and needs `python3`, `venv`, `rsync`, `curl`, and
`flock`. Its sudo rule allows only
`/usr/bin/systemctl restart wingman-web wingman-webhook` without a password.
The runner service starts on boot and connects outbound to GitHub, so no public
SSH port or GitHub deployment secret is required. Deployment runs only for
`main`, never for pull requests, and deployments are serialized.

Wingman requires Python 3.11 or newer, an OpenAI API key, and credentials for at
least one supported platform.

1. Create a project in the
   [Google Cloud Console](https://console.cloud.google.com/).
2. Enable **YouTube Data API v3**.
3. Configure the OAuth consent screen.
4. Create an OAuth client with application type **Desktop app**.
5. Save the downloaded credentials as `client_secret.json` in the repository
   root.
6. Create the local environment file:

   ```bash
   cp .env.example .env
   ```

7. Configure the required values:

   ```dotenv
   OPENAI_API_KEY=...
   YOUTUBE_CLIENT_SECRETS_FILE=client_secret.json
   YOUTUBE_TOKEN_FILE=token.json
   DATABASE_PATH=comments.db
   ```

   To enable Instagram, add a professional-account Graph API token:

   ```dotenv
   INSTAGRAM_ACCESS_TOKEN=...
   INSTAGRAM_ACCOUNT_ID=...
   INSTAGRAM_GRAPH_API_VERSION=v25.0
   ```

8. Create an environment and install Wingman:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -e .
   ```

The first authenticated YouTube operation opens the Google consent flow.
Wingman requests `youtube.force-ssl` because publishing replies requires it.
The resulting token is stored locally in `token.json`.

## Run the application

Start the web inbox:

```bash
wingman-web
```

Then open <http://127.0.0.1:5000>.

The compatibility launcher remains available:

```bash
python app.py
```

Print the active inbox in the terminal:

```bash
wingman inbox
```

The repository-local `./wingman inbox` launcher also works before installation.

## Several channels

Wingman can look after more than one channel. Once a second one exists, the top
left of the sidebar becomes a switcher showing each channel and how many
comments are waiting. The main channel stays at `/` and keeps using `.env`; the
others live at `/channels/<slug>/`.

Every extra channel has a folder, `channels/<slug>/` (gitignored), with its own
`comments.db`, `token.json`, `creator.md` and `channel.env`. Accounts are never
shared between channels. The OpenAI key, the models, the Google OAuth client and
the Meta app are.

```bash
wingman channel add "Second Channel"
wingman channel connect-youtube second-channel
wingman channel connect-instagram second-channel < token.txt
wingman channel list
```

Then restart Wingman. `add` copies the main `creator.md` as a starting point.
Connecting refuses an account that another channel already uses.

On a server without a browser, forward a port so Google can return to it, then
open the printed link on your own computer:

```bash
ssh -t -L 8765:localhost:8765 <server> \
  "cd <app folder> && .venv/bin/wingman channel connect-youtube second-channel --port 8765 --no-browser"
```

In the account chooser, pick the channel itself, not only the Google account.

While the Google app's publishing status is "Testing", each sign-in lasts seven
days. Wingman shows a warning on that channel once Google refuses it; repeat the
command above to sign in again.

For Instagram, add the account to the same Meta app and generate its token
there. Webhook events for all accounts arrive at the same address, and Wingman
hands each one to the channel it belongs to.

The scheduled check covers every channel. For one channel from the command line,
use `wingman-sync --channel <slug>`, `wingman-instagram --channel <slug>` or
`wingman --channel <slug> inbox`. `wingman daily` syncs only the main channel.
All channels share one YouTube API quota.

## Quick synchronization

Run synchronization commands from the repository root with `.venv` activated:

```bash
cd /home/fredch/Projects/cursor-hackathon-wingman
source .venv/bin/activate
```

To synchronize YouTube only:

```bash
wingman-sync
```

To synchronize Instagram only:

```bash
wingman-instagram
```

For the normal daily workflow—synchronize both platforms and then launch the
inbox on port 5000—run:

```bash
wingman daily
```

This runs a complete YouTube sync followed by a complete Instagram sync. The app
starts at <http://127.0.0.1:5000> only after both succeed and stays attached to
the terminal; stop it with `Ctrl+C`. Add `--refresh` to bypass both platforms'
freshness caches:

```bash
wingman daily --refresh
```

The equivalent standalone entry point is `wingman-daily` after reinstalling the
package. To synchronize both platforms without launching the app, run:

```bash
wingman-sync
wingman-instagram
```

Both platforms write into the same SQLite inbox configured by `DATABASE_PATH`.

## Synchronize YouTube

The default command performs the complete YouTube workflow: it discovers the
authenticated channel's uploads, updates the local video catalog, synchronizes
comments for every enabled video, and checks those threads for existing creator
replies.

```bash
wingman-sync
```

Use `--sync-enabled` when the catalog is already current and you only want to
refresh comments. By default, videos checked within the last hour are skipped;
add `--refresh` to force API checks.

Additional YouTube commands:

```bash
# Discover uploads without syncing comments
wingman-sync --discover-only

# Sync comments for every enabled stored video, without discovering uploads
wingman-sync --sync-enabled

# Force comment refreshes for every enabled stored video
wingman-sync --sync-enabled --refresh

# Sync one video regardless of its stored enabled state
wingman-sync --video-id VIDEO_ID

# Manage the stored video catalog
wingman-sync --list-videos
wingman-sync --enable-video VIDEO_ID
wingman-sync --disable-video VIDEO_ID

# Check stored threads for creator replies
wingman-sync --backfill-replies

# Force a fresh creator-reply check
wingman-sync --backfill-replies --refresh
```

`python fetch_comments.py` remains as a compatibility entrypoint and accepts the
same arguments.

### Count-gated YouTube check (prototype)

After a normal discovery/sync has populated the video catalog, run:

```bash
python3 -m wingman.youtube.watch
# Or, after reinstalling the package: wingman-youtube-watch
```

This checks the comment counts of enabled **YouTube** videos in batches of up
to 50. When a video's count changes, it reads that video's comments newest first
and stops after a page that holds nothing new, so a viral video costs one or two
requests per check. Every video is still read in full once every 24 hours, which
also updates edits, likes, and reply counts on older comments. The first run scans each enabled YouTube video to establish a baseline.
Use `--refresh` for an immediate full scan, or `--reconcile-hours N` to adjust
the safety interval. The command is one-shot. On the Pi, the optional
`deploy/wingman-youtube-watch.timer` runs it roughly every ten minutes. Install
and enable the timer with:

```bash
sudo cp deploy/wingman-youtube-watch.service deploy/wingman-youtube-watch.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wingman-youtube-watch.timer
systemctl list-timers wingman-youtube-watch.timer
```

The check updates the inbox and posts replies only for enabled **YouTube
auto-reply** rules. YouTube's total includes replies, so a count increase may
produce no new top-level comments. Counts are a cheap signal, not proof that
no comments changed: deletions or new replies can affect the total, so the
periodic reconciliation remains important.

Synchronization is resilient across videos: disabled comments, empty results,
or a failure on one video do not stop later videos. Successful comment and reply
checks are committed incrementally so interrupted runs can resume.

The same command also runs the Instagram safety net below when it is due.

## Synchronize Instagram

New Instagram comments normally arrive through the webhook. As a safety net, the
ten-minute check above also reads Instagram once an hour: it adds new posts and
fetches comments for posts whose comment count changed, plus every post once a
day. It only fills the inbox and never sends replies or DMs. If Instagram cannot
be read, it retries on every run and Wingman shows a warning at the top of each
page: at once for a rejected access token, otherwise after two failed checks in
a row.

The default Instagram command discovers all available media, synchronizes their
top-level conversations, reconstructs reply threads, and detects existing
creator replies:

```bash
wingman-instagram
```

Instagram skips comment requests for media checked within the last 60 minutes.
The media catalog is still refreshed, but cached comments are reused. Force all
comment requests with:

```bash
wingman-instagram --refresh
```

Change the cache duration for one run with
`--freshness-minutes MINUTES`, or set the daily default in `.env`:

```dotenv
INSTAGRAM_SYNC_FRESHNESS_MINUTES=60
```

To verify the authenticated account and list its media without changing the
local database:

```bash
wingman-instagram --list-media
```

To limit a run to one or more posts:

```bash
wingman-instagram --media-id MEDIA_ID
```

Instagram's flat comment response is reconstructed into conversations using
parent IDs. Existing replies from `@charbonnierlabs` are detected during sync,
so answered threads stay out of the active inbox.

## Sort the inbox into lanes

Set `WINGMAN_LANES=true` to replace the single ranked list with a **Today** view:
5 gratitude, 7 technical, and 3 banter comments, with pushback listed separately.
Quiet lanes give their places to busy ones, and comments making the same point on
one video are grouped. **See all** still opens the full inbox.

The classifier is shown a sample of comments you answered and skipped, read from
the database when it runs. Test it against your past decisions first:

```bash
wingman backtest               # noise rules only, no API calls
wingman backtest --sample 200  # also scores both classifiers, up to 400 API calls
```

Use **Filter by video** to show only some videos. It lists every video, newest
first, with its number of comments in the current view. Classify and Generate then
act on the selected videos only.

To clear a backlog without teaching the classifier that you disliked it, archive
it instead of ignoring it. Archived comments stay under **Archived**, where you can
reply or move them back. Without `--apply`, this only counts:

```bash
wingman archive-backlog --before 2026-12-01 --keep state/keep.txt --apply
```

## Move inbox state between devices

Wingman can save a consistent compressed database snapshot:

```bash
wingman state save
wingman state status
```

This writes two local files:

```text
state/wingman-state.db.gz
state/wingman-state.db.gz.meta
```

The save operation uses SQLite's backup mechanism, compacts the result, and
records a SHA-256 checksum. Manually entered video summaries and learned
`## Response Guidance` are included with the database state. Wingman records a
separate count and checksum for those contexts and verifies them during status
checks and restoration, so a restore cannot silently lose or alter them. It
does not copy `.env`, API keys, OAuth tokens, or `creator.md`.

`state/` and `creator.md` are gitignored: this repository is public and the
snapshot holds viewer data. Copy them between devices directly, for example
over Tailscale. On the device with the newest state:

```bash
wingman state save
scp -r state creator.md <other-device>:~/wingman/
```

On the other device, stop Wingman before restoring, then run:

```bash
wingman state status
wingman state restore
```

Before restoration, Wingman saves the receiving device's current database under
`.wingman-backups/`. If the snapshot checksum or SQLite integrity check fails,
the current database is left untouched.

This is a single-writer workflow: always publish from one device and pull before
working on another. Git cannot merge two database snapshots. The snapshot is
compressed but **not encrypted** and contains viewer usernames, comments,
drafts, classifications, ignored state, and learned video context. Never commit it.

## Classification and reply generation

Classification is explicit. Opening the inbox never calls OpenAI. Use the inbox
menu to classify or reclassify comments and to generate or regenerate drafts in
bulk. Bulk generation only processes classified comments with priority strictly
above `0.2`; comments rated exactly `0.2`, lower-rated comments, and unclassified
comments can still be generated individually. Developer mode reveals numerical
scores, reasons, model metadata, and the classification playground.

Reply generation combines:

1. The shared reply-generation instructions.
2. The editable creator profile in `creator.md`.
3. The selected video's stored context and learned response guidance.
4. The viewer comment and available thread context.
5. Any reply direction already written in the editor for that conversation.

Reply direction is included only when the editor is non-empty and is cleared
after generation succeeds. The generated text stays editable until it is
posted. A successful post is recorded locally only after the source platform
confirms it.

## Learning

### Creator-wide preferences

**Learn from Change** compares the untouched generated draft with the edited
reply. Wingman proposes up to two durable voice rules, such as preferred length,
acknowledgement style, tone, technical depth, or uncertainty handling.

Nothing is learned automatically. Proposed rules can be edited, accepted, or
rejected. Accepted, non-duplicate rules are appended to `creator.md` under
`## Learned Preferences`.

### Video-specific response guidance

**Learn for This Video** compares the viewer's comment with the current reply
and infers:

- the kind of future question for which the answer is relevant; and
- a reusable model answer grounded in the creator's response.

After review, the guidance is appended to that video's context under
`## Response Guidance`. Future drafts for the same video receive it
automatically; unrelated videos do not.

Video summaries and learned guidance can also be reviewed from **Video context**
in the sidebar.

## Project structure

```text
.
├── src/wingman/
│   ├── ai/             # prompts, classification, generation, and learning
│   ├── db/             # SQLite schema, repositories, and video catalog
│   ├── instagram/      # Graph API client, synchronization, and publishing
│   ├── youtube/        # synchronization, reply detection, and publishing
│   ├── static/         # browser JavaScript and styles
│   ├── templates/      # Flask/Jinja views
│   ├── cli.py          # terminal inbox command
│   ├── daily.py        # all-platform synchronization and app launch
│   ├── playground.py   # fixed classification regression scenarios
│   └── web.py          # Flask application factory and routes
├── tests/              # isolated unit and route tests
├── app.py              # compatibility web launcher
├── fetch_comments.py   # compatibility synchronization launcher
├── creator.md          # creator voice profile (local only, gitignored)
├── pyproject.toml      # package metadata and console commands
└── requirements.txt    # dependency-only compatibility install
```

The `src` layout prevents accidental imports from the repository root and keeps
runtime code separate from tests and local data.

## Tests

The suite covers pagination, synchronization, migrations, repository behavior,
classification, reply generation, preference learning, video-specific learning,
creator-reply detection, YouTube and Instagram publishing, routes, and keyboard
workflow regressions. Tests use fakes and temporary SQLite databases; they do
not contact Instagram, YouTube, or OpenAI.

```bash
python -m unittest -v
```

## Local files and secrets

These files are intentionally ignored and must not be committed:

- `.env`
- `client_secret.json`
- `token.json`
- `comments.db`
- virtual environments and Python caches

Set `CREATOR_CONTEXT_FILE` only when the creator profile should live somewhere
other than the root `creator.md`. `OPENAI_MODEL` writes replies and learns
preferences, `OPENAI_CLASSIFICATION_MODEL` sorts comments. Use `WINGMAN_CLASSIFICATION_DRY_RUN=true` for temporary,
process-local classification experiments.

## Privacy

What Wingman reads, stores and sends is described in [PRIVACY.md](PRIVACY.md).
