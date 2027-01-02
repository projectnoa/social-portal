# social-portal

A small self-hosted portal for running an Instagram account **without the Instagram app**.
It lives on your home network (a Proxmox container) and does four things:

- **Messages** – checks your Instagram inbox every couple of minutes, **emails you** when
  someone writes (so you hear about it anywhere), and lets you **reply from the portal** – or
  from anywhere by **replying to the email**. Photos, videos, shared posts and reels, and the
  stories people mention you in show up as pictures in the portal and in the email, with a link
  to the original. It reminds you before Instagram's 24-hour reply window closes, and you can
  **mark conversations as seen** when they need no answer.
- **Posts** – upload photos, carousels, reels and stories, **edit photos in the portal** (crop
  to Instagram's shapes, straighten, filters and adjustments, text), add the caption and
  details, and **schedule** them. The portal publishes them on time. It never crops for you:
  a photo Instagram would reject or cut off opens in the editor first, so you see exactly what
  will be posted.
- **Likes & comments** – follows your newest posts: new comments and likes go to the activity
  log, and there's a page with every post's counts and comments where you can **reply**, add a
  comment or hide one.
- **Summary email** – daily, weekly, every two weeks or monthly: messages received and
  waiting, posts published and coming up, likes and comments, followers, and anything that
  went wrong.

It uses only Meta's official Instagram API (no scraping, no password stored in the portal),
so it doesn't put the account at risk. There's no AI in it yet; it's built so that can be
added later.

![Dashboard](docs/images/dashboard.png)

| Replying, with what people shared | Editing a photo before posting |
|---|---|
| ![Conversation](docs/images/conversation.png) | ![Photo editor](docs/images/editor.png) |

| Likes & comments, with replies | A photo that needs a crop first |
|---|---|
| ![Likes and comments](docs/images/engagement.png) | ![New post](docs/images/new-post.png) |

## How it works

```
                    your home network                         the internet
 ┌────────────────────────────────────────────┐
 │ browser ──► social-portal container (LXC)  │──► graph.facebook.com     (inbox checks, replies,
 │             · web portal · background jobs │    or graph.instagram.com   publishing, likes, comments)
 │             · SQLite     · media checks    │──► Instagram's CDN        (copies of shared items)
 │             · photo editor (in browser)    │──► your mail account      (emails to you, and
 │                                            │                            your replies via IMAP)
 └────────────────────────────────────────────┘──► S3/R2 bucket           (temporary copies of
                                                    ▲                       media while posting)
                                 Instagram downloads│each file from a link
                                 that expires, then the portal deletes it
```

Everything goes **out** from your network; nothing on the internet connects in. The one
twist is publishing: Instagram's API doesn't accept uploads, it downloads each image and
video from a public URL. So at posting time the portal copies the file to a bucket, hands
Instagram a link that expires after an hour, and deletes the file once the post is up.

## What you need

| | |
|---|---|
| Instagram | A **Business or Creator** account (free switch in the app; these accounts are public) |
| Meta | A free business portfolio with your Instagram account in it, and a developer app with "API setup with Unified login" (new apps) or "with Instagram login" (older apps) – no App Review needed for your own account. [docs/meta-setup.md](docs/meta-setup.md) |
| Email | Any account with SMTP (Fastmail, Proton, iCloud, Gmail…). [docs/email-setup.md](docs/email-setup.md) |
| Storage | An S3-compatible bucket; Cloudflare R2's free tier is plenty. [docs/storage-setup.md](docs/storage-setup.md) |
| Proxmox | Any host; the container uses 1 core, 1 GB RAM, 16 GB disk |

## Install

1. **Put this project in your GitHub repo** (public). Then edit one line in
   `deploy/proxmox/social-portal-lxc.sh` so it points at your repo and commit:
   ```bash
   REPO_URL="${REPO_URL:-https://github.com/<you>/social-portal.git}"
   ```
2. **On the Proxmox host** (as root), download and run the script:
   ```bash
   curl -fsSLO https://raw.githubusercontent.com/<you>/social-portal/main/deploy/proxmox/social-portal-lxc.sh
   bash social-portal-lxc.sh
   ```
   It creates a Debian 13 container, clones the repo, installs everything and prints the
   portal address and a **setup code**. If you ran `homelab-certs.sh` on the host, the portal
   gets an HTTPS certificate from your homelab CA automatically.
3. **Open the portal**, enter the setup code and choose the portal password.
4. In **Settings**: paste the Instagram access token, fill in email (send a test), fill in
   storage (run the test). The dashboard shows what's still missing.

The first inbox check imports your recent conversations without emailing you; from then on
every new message is emailed.

Update to the newest code any time (data and settings are kept):
```bash
bash social-portal-lxc.sh --reprovision <container id>
```
`bash social-portal-lxc.sh --help` lists every option (storage, static IP, port, HTTPS…).

## Handing over the Instagram password

The portal works from an access token, not your password, so you can lock the password
away once everything works. Before you do:

- [ ] The dashboard shows Instagram connected, and a test DM to yourself arrived by email.
- [ ] A test post published (a story is the least visible: it disappears after 24 hours).
- [ ] Email and storage tests pass; failure alerts are on (Settings > Notifications).
- [ ] Two-factor authentication is on, and its **backup codes** are stored with the password.
- [ ] Your recovery email/phone on the account still reach you.

What still needs the password (keep it sealed, not destroyed):

- **A new token.** The Unified login token (new apps) doesn't expire; an Instagram login token
  (older apps) is renewed by the portal every week. Either way, if Meta revokes it (a password
  change, a security check, the app removed from your portfolio) the portal emails you and
  you'll need to log in to the Meta App Dashboard once to generate a new one.
- **Anything the API can't do** (below), and account problems Instagram only shows in its app
  (security checkpoints, restrictions, appeals).

## What the Instagram API can't do

The portal can only do what Meta's API allows:

- **Messages:** you can only reply, never start a conversation, and only within **24 hours** of
  the person's last message (7 days with the Human Agent tag, which needs Meta's approval).
  Details of only the **20 newest** messages per conversation are available, message requests
  untouched for 30 days aren't returned, and what people share comes as links that expire (the
  portal keeps a copy). Some shares – multi-photo posts, some reels, shared profiles – aren't
  passed on at all, and the link to the original post on instagram.com is only known for your
  own posts.
- **Posts:** no music from Instagram's library (reels keep their own audio), no Instagram
  stickers or filters (the portal's filters and text are drawn into the photo itself), no
  product or branded-content tags, max 10 items per carousel, no reels inside carousels, and
  posts **can't be deleted or edited** through the API after publishing. Videos can't be edited
  in the portal.
- **Likes and comments:** only the number of likes – never who liked. Reading and answering
  comments needs one extra permission (see
  [docs/meta-setup.md](docs/meta-setup.md#likes-and-comments-added-in-040)). Replies always go
  under the top-level comment (as in the app), hidden comments can't be answered, and comments
  can't be liked.
- Up to 50 published posts per 24 hours (the portal checks the quota and waits if it's used up).

## Using it

- **Inbox:** conversations needing a reply show the time left. Long replies are split into
  1000-byte messages automatically. "Check now" checks immediately. **Seen** (on the dashboard or
  in a conversation) hides a conversation from "waiting for a reply" until that person writes
  again.
- **Answer by email:** reply to a new-message email and the portal sends your text to Instagram,
  or reply `#seen`; write `#end` above your signature and nothing below it is sent. It reads the
  replies from its own mailbox over IMAP, so nothing on your network is opened. See [docs/email-setup.md](docs/email-setup.md#answering-by-email).
- **New post:** pick the type, choose the files, and click **Edit** on a photo to crop it
  (square, 4:5 portrait, 1.91:1 landscape, or 9:16 for stories and reel covers), zoom, rotate,
  straighten, flip, pick a filter, adjust brightness, contrast, saturation, warmth, fade and
  vignette, and add text (five fonts, colours, plain/shadow/outline/box styles; drag it into
  place, emoji work). Carousel photos can be reordered, and the editor suggests the first
  photo's shape for the rest. Then write the caption, optional alt text, collaborators (up to
  3), the AI-generated label, and schedule, post now or save a draft. **The portal never crops
  for you.** A photo Instagram would reject or cut off – outside 4:5 to 1.91:1 in the feed, not
  9:16 for a story or reel cover, or a carousel photo in a different shape from the first one –
  is marked "Choose crop", and pressing Save opens the editor on each such photo in turn, showing
  exactly what will be posted; nothing uploads until they all fit. iPhone HEIC photos are
  converted on the fly so any browser can show and crop them. Images are turned upright,
  converted to sRGB JPEG and scaled to 1440 px. Videos are checked (H.264/HEVC + AAC, length,
  size) but never re-encoded.
- **Likes & comments:** every half hour the portal reads the likes and comments of your 25
  newest posts. New comments appear in the activity log one by one (a burst becomes one line),
  new likes are added up at most every three hours, and the summary email lists the totals,
  the posts that got the most, and the latest comments. **Reply** under any comment (on the
  overview or the post's page; replying to a reply adds it to that thread with the @name filled
  in, as in the app), **add a comment** to your post, or **hide** a comment (only its writer
  still sees it; Unhide brings it back). Activity entries and the summary email link straight to
  the comment. Turn following off in Settings > Notifications.
- **Failures** are retried (5 and 15 minutes later) when they look temporary; otherwise the
  post is marked failed and you get an email.
- Published posts' files are deleted from the portal after 14 days (configurable).

## Operations

[docs/operations.md](docs/operations.md): backups, logs, password reset, troubleshooting.

```bash
pct exec <id> -- social-portal status          # connection, last check, email, storage, posts
pct exec <id> -- journalctl -u social-portal -f
pct exec <id> -- social-portal reset-password  # prints a new setup code
```

Note for the AI containers on the same host: their scripts leave RAM for always-on guests
like this one. Re-run them with `--reprovision` once so they account for its 1 GB.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest            # needs ffmpeg for the video tests
PORTAL_DATA_DIR=/tmp/portal PORTAL_PORT=8080 .venv/bin/python -m social_portal serve
```

The tests use a fake Instagram API, a fake bucket and a fake mail server, so they run
offline.

```
social_portal/
  instagram.py   Graph API client (conversations, send, publishing, comments, token refresh)
  dm.py          inbox checks, replies, new-message and reminder emails
  dm_media.py    copies of what people share in DMs      cdn.py  safe downloads from Instagram's CDN
  engagement.py  likes and comments on your posts
  posts.py       creating posts from uploads, publishing, retries
  media.py       image conversion and video checks
  digest.py      summary schedule and contents
  storage.py     temporary links in the S3/R2 bucket
  workers.py     background jobs        web/   pages and forms
  static/editor.js  the photo editor (runs in the browser, no libraries)
deploy/
  install.sh                   installs/updates inside a Debian container
  proxmox/social-portal-lxc.sh creates the container on Proxmox
```
