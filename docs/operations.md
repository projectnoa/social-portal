# Running social-portal

All commands run on the Proxmox host; `<id>` is the container ID.

## Status and logs

```bash
pct exec <id> -- social-portal status            # Instagram, last inbox check, email, storage, posts
pct exec <id> -- journalctl -u social-portal -f  # live log
pct exec <id> -- systemctl restart social-portal
```

The portal's **Activity** page shows the same events (messages, replies, posts, emails,
token renewals, errors) with filters.

## Updating

```bash
bash social-portal-lxc.sh --reprovision <id>
```

It pulls the newest code from your repo (`REPO_REF`, default `main`), installs pinned
dependencies and restarts the service. Database changes are applied automatically at start.
To pin a release: `REPO_REF=v0.2.0 bash social-portal-lxc.sh --reprovision <id>`.

By hand, inside the container: `cd /opt/social-portal && git pull && bash deploy/install.sh`.

## Backups

Everything lives in `/var/lib/social-portal` inside the container:

| Path | What |
|---|---|
| `portal.db` | settings, messages, posts, activity (SQLite) |
| `keys/` | the key that decrypts the stored token and passwords, and the session key |
| `uploads/` | files of drafts, scheduled posts and recently published ones |

Back up the whole container with Proxmox (Datacenter > Backup, or
`vzdump <id> --mode snapshot --storage <storage>`). If you copy files instead, keep `keys/`
together with `portal.db`; without it the saved token and passwords can't be read and must
be entered again.

## Forgot the portal password

```bash
pct exec <id> -- social-portal reset-password
```

prints a new setup code; open the portal and choose a new password. Nothing else changes.

## HTTPS

If `homelab-certs.sh` is set up on the host, the Proxmox script issues the portal a
certificate from your homelab CA (devices that already trust the CA trust it too). It covers
the container's IP and `<hostname>.home.arpa`, is valid for 800 days, and `--reprovision`
issues a new one when less than 60 days are left or the IP changed. So give the container a
fixed address (DHCP reservation, or `IP_CONFIG=10.0.0.50/24 GATEWAY=10.0.0.1`).

Switch HTTPS off: `TLS=0 bash social-portal-lxc.sh --reprovision <id>`.
Another port: `PORTAL_PORT=8443 bash social-portal-lxc.sh --reprovision <id>`.

## Troubleshooting

| Symptom | What to do |
|---|---|
| "Instagram rejected the access token" | Generate a new token (docs/meta-setup.md, step 6) and paste it in Settings > Instagram. |
| Inbox stays empty, or checks fail with a permission error | Check "Allow access to messages" (meta-setup.md, step 1) and that the configuration has `instagram_manage_messages` (older apps: `instagram_business_manage_messages`). |
| Someone's message is missing | The API skips message requests untouched for 30 days and group chats, and shows only the 20 newest messages of a conversation. |
| A post fails with a download/fetch error | Run Settings > Storage > Save and test. Make sure the link lifetime is at least 600 s and the lifecycle rule isn't shorter than 1 day. |
| A reel fails or stays "processing" | Export a smaller H.264/AAC MP4 (1080x1920, under 100 MB) and try again. |
| Emails don't arrive | Settings > Email > send a test; the error shows there. Usually the app password, or the port/security pair (465 = SSL, 587 = STARTTLS). Check spam. |
| An email reply wasn't sent | Activity shows why. Common: it came from an address not in "Send to" (reply from the address the portal emails), or it couldn't be verified (see email-setup.md, Answering by email). |
| Email replies aren't picked up at all | Settings > Answer by email > Save and test the mailbox. Gmail: the same app password works for IMAP. |
| Times look wrong | Settings > General > Time zone. |
| The portal doesn't load | `pct exec <id> -- systemctl status social-portal`; has the container's IP changed? |

## Removing it

`pct stop <id> && pct destroy <id> --purge`, then delete the Meta app
(developers.facebook.com > My Apps), the bucket and the API token in Cloudflare, and the
app password at your mail provider.
