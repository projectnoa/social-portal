# Email (SMTP)

The portal sends three kinds of email: **new messages** (a minute after they arrive, grouped),
**reminders** before a reply window closes, and the **summary** on the schedule you choose.
Plus alerts when something breaks (a post fails, the token stops working).

Mail sent straight from a home connection is usually treated as spam, so the portal sends
through a mail account you already have. You fill in **Settings > Email**, then **Save and
send a test email**.

| Field | What to enter |
|---|---|
| SMTP server / Port / Security | from your provider (table below) |
| Username | usually your full email address |
| Password | an **app password** made for this, not your normal password |
| From | an address the account may send as, e.g. `Social portal <you@example.com>` |
| Send to | where you want the alerts (comma-separate several) |

## Common providers

These are the usual settings; if one doesn't work, check your provider's help page.

| Provider | Server | Port / security | Password |
|---|---|---|---|
| Fastmail | `smtp.fastmail.com` | 465 SSL/TLS (or 587 STARTTLS) | an app password with SMTP access (Settings > Privacy & Security) |
| Proton Mail | `smtp.protonmail.ch` | 587 STARTTLS | an SMTP token (paid plans, for custom-domain addresses) |
| Proton Mail Bridge | the computer running Bridge, e.g. `10.0.0.20` | the port Bridge shows, STARTTLS | the password Bridge shows. Only works while that computer is on |
| iCloud Mail | `smtp.mail.me.com` | 587 STARTTLS | an app-specific password from your Apple Account |
| Gmail | `smtp.gmail.com` | 587 STARTTLS | an app password (needs 2-step verification) |
| Your own relay | your relay | 25, Security "None" | only for a relay on your network |

## Tips

- Send to an address that notifies you on your phone, or make the portal's From address a
  VIP/priority sender so new-message emails stand out.
- **What the email shows** (Settings > Notifications): the start of the message (default),
  the whole message, or only who wrote. Choose "only who wrote" if you'd rather keep message
  text out of your mailbox.
- Links in the emails point to the portal's address (Settings > General), so they open when
  you're at home or connected to your home network (e.g. through a VPN).
- If sending fails the portal waits 10 minutes before trying again and nothing is lost:
  messages stay queued until an email goes out. The error shows on the dashboard and in
  Settings > Email.
