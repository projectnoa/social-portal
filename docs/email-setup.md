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
| Brevo (free tier) | `smtp-relay.brevo.com` | 587 STARTTLS | your SMTP login (`…@smtp-brevo.com`) and an SMTP key - **From must be at your own domain, authenticated in Brevo** (below) |
| Fastmail | `smtp.fastmail.com` | 465 SSL/TLS (or 587 STARTTLS) | an app password with SMTP access (Settings > Privacy & Security) |
| Proton Mail | `smtp.protonmail.ch` | 587 STARTTLS | an SMTP token (paid plans, for custom-domain addresses) |
| Proton Mail Bridge | the computer running Bridge, e.g. `10.0.0.20` | the port Bridge shows, STARTTLS | the password Bridge shows. Only works while that computer is on |
| iCloud Mail | `smtp.mail.me.com` | 587 STARTTLS | an app-specific password from your Apple Account |
| Gmail | `smtp.gmail.com` | 587 STARTTLS | an app password (needs 2-step verification) |
| Your own relay | your relay | 25, Security "None" | only for a relay on your network |

## The From address matters

Gmail, Yahoo, Outlook, iCloud and other free providers only accept mail "from" their addresses
when it leaves through their own servers. So:

- **Sending through your mailbox's own SMTP** (Gmail via `smtp.gmail.com`, iCloud via
  `smtp.mail.me.com`...): use that address as From. This is the simplest setup when the alerts go
  to yourself.
- **Sending through a service** (Brevo, Mailgun, SES...): use an address at **your own domain**
  and authenticate the domain with the service (Brevo: Settings > Senders, Domains, IPs >
  Domains, then add the DNS records it shows). With a `@gmail.com`-style From, Brevo swaps the
  address and the mail is often rejected or lands in spam - Brevo's log still says "sent".

The portal warns when it sees that combination. If a test email doesn't arrive, check spam
first, then your provider's log (Brevo: Transactional > Logs) for delivered / blocked / bounced.

## Tips

- Send to an address that notifies you on your phone, or make the portal's From address a
  VIP/priority sender so new-message emails stand out.
- **What the email shows** (Settings > Notifications): the start of the message (default),
  the whole message, or only who wrote. Choose "only who wrote" if you'd rather keep message
  text out of your mailbox.
- **Shared photos, posts, reels and stories** appear in the email as small pictures (embedded
  in the email, so they show even away from home), with a link to the original: "Open on
  Instagram" for your own posts, otherwise Instagram's own link, which works without logging in
  until it expires. "Only who wrote" leaves the pictures out too.
- Links in the emails point to the portal's address (Settings > General), so they open when
  you're at home or connected to your home network (e.g. through a VPN).
- If sending fails the portal waits 10 minutes before trying again and nothing is lost:
  messages stay queued until an email goes out. The error shows on the dashboard and in
  Settings > Email.

## Answering by email

With **Settings > Answer by email** on, you can answer a DM from anywhere by replying to its
email. The portal reads its own mailbox over IMAP every couple of minutes - an outgoing
connection, like sending mail - so nothing on your network is opened.

**Set up** (with a dedicated Gmail account for the portal, as recommended above): tick "Send my
replies to the portal's emails to Instagram", leave the server, username and password empty (they
default to `imap.gmail.com` and your SMTP login - Gmail's IMAP is always on and the same app
password works), then **Save and test the mailbox**. Other providers: their IMAP server, usually
port 993 SSL. Sending-only services like Brevo have no mailbox to read, so use your mail
provider's own IMAP account for this.

**Using it:**
- Each conversation gets its own email thread ("Instagram DM from @someone"). Hit Reply, write
  your answer above the quoted text, send. You get a confirmation in the same thread (or a note
  saying why it wasn't sent - for example after Instagram's 24-hour window).
- Reply **`#seen`** to mark the conversation as seen instead of answering.
- Write **`#end`** after your answer - on its own line or at the end of the last line - and
  nothing from there down is sent, so your email signature never reaches Instagram. Tip: add
  `#end` as the first line of your signature itself (or of a signature you use for the
  portal's emails) and you never have to type it. `#endless` or `#ending` don't count.
- Only the text is sent; quoted text, signatures like "Sent from my iPhone" and attachments are
  dropped. Up to 5 Instagram messages (about 5,000 characters) per email.
- Replies to the summary email aren't matched - reply to a conversation's own email.

**What keeps strangers out.** A reply is sent to Instagram only if all of these hold:
1. it answers one of the portal's emails (each conversation has a secret code in the email
   headers and the "ref:" line),
2. it comes from an address in "Send to",
3. the mailbox's server verified that sender (DMARC or DKIM - "Only accept verified replies"),
4. it isn't an automatic message (out-of-office, bounce, the portal's own mail).

Anything else is left untouched in the mailbox. If a reply from you is refused because it couldn't
be verified, you get an email saying so: your provider doesn't sign its mail (set up DKIM with your
domain's mail host) - turning verification off works too, but then anyone who can fake your
address and has seen one of the emails could write to your contacts as you.
