# Connecting Instagram (Meta app and access token)

The portal talks to Instagram through Meta's official API. For your own account you don't
need App Review, business verification, a Facebook Page or webhooks: an app in Development
mode and a token generated in the App Dashboard are enough.

Meta changed the setup in late October 2026: **new apps only offer "API setup with Unified
login"**, which needs a (free) business portfolio and gives a *system-user* token that doesn't
expire. Apps created before that may still show "API setup with Instagram login". The portal
accepts both kinds of token and works out which one you pasted.

You need your Instagram (or linked Facebook) login for this, so do it **before** you lock the
password away.

## 1. Prepare the Instagram account

- It must be a **public Business or Creator** account. In the Instagram app: your profile >
  menu > **Account type and tools > Switch to professional account**.
- Let tools read your messages: **Settings > Messages and story replies > Message controls >
  Connected tools > Allow access to messages**. Without it the portal can't see or answer DMs.

## 2. Business portfolio with your Instagram account

1. Go to <https://business.facebook.com> and log in with your Facebook account.
2. Create a business portfolio if you don't have one. Use a plain name (no special
   characters; Meta rejects some generic words).
3. With the portfolio selected (switcher at the top left), open **Settings > Business
   settings > Accounts > Instagram accounts > + Add** and log in to Instagram.

An Instagram account can belong to only one portfolio. A Facebook Page is not needed.

## 3. Create the app

1. At <https://developers.facebook.com/apps> (register as a developer if asked), click
   **Create app**, enter a name (e.g. `social-portal`) and your email.
2. **Use cases:** filter by *Content management*, tick **Manage messaging & content on
   Instagram**.
3. **Business:** choose your portfolio. Click through the remaining steps and **Create app**.
4. In the app: **Use cases** > **Customize** next to the Instagram use case > **API setup with
   Unified login** in the left menu.
   - No such entry? The app isn't owned by your portfolio: connect it (app settings) or create
     the app again and pick the portfolio in step 3.
   - Only "API setup with Instagram login" there? You have an older app - see the end of this page.

The app stays in **Development** mode. That's fine: it only serves your own account.

## 4. Create the login configuration

1. Under **1. Configure your app**, click **Create new configuration**.
2. Keep the defaults in "Confirm login configuration details": access token type
   **System-user access token**, expiration **Never**.
3. Check the permissions include **`instagram_basic`**, **`instagram_content_publish`**,
   **`instagram_manage_messages`** and **`instagram_manage_comments`** (edit the configuration if
   one is missing). The last one lets the portal read comments; without it you only see how
   many there are.
4. **Create from template**.

## 5. Add your account as a tester

1. Under **2. Generate access tokens**, click **Add account > Continue**.
2. Choose the **Instagram Tester** role, search for your username, **Add**.
3. Accept the invitation on **instagram.com in a browser** (the phone app doesn't show it):
   **Settings > Website permissions > Apps and websites > Tester invites**.

## 6. Generate the token

1. Refresh the App Dashboard page and click **Generate token** next to your account.
2. Choose **Continue with Facebook** or **Continue with Instagram**.
3. Select your portfolio and Instagram account. Skip anything about ad accounts.
4. **Copy the token immediately** - Meta shows it only once. It starts with `EAA…`.

## 7. Paste it into the portal

Portal > **Settings > Instagram** > paste the token > **Save and check**. The portal finds the
Instagram account through the token and shows its username. (If the token covers several
accounts it lists them; put the ID of the right one in "Instagram account ID".) The first inbox
check then imports recent conversations without emailing you.

## If something goes wrong

| Problem | Fix |
|---|---|
| "Instagram Pro account required", or no accounts to choose | The account isn't in the portfolio yet - step 2. |
| Your account isn't in the token table | The tester invitation isn't accepted - step 5.3. |
| Blank page after adding the account, then "Invalid code" on reload | Reported since November 2026. Try a private browser window, or "Continue with Facebook" instead of Instagram. |
| The portal says "no Instagram account" | The configuration has no Instagram account as an asset: edit it, then generate a new token. |
| The portal says "Cannot parse access token" | Paste the whole token, with nothing around it. |

## When would you need your login again?

The system-user token doesn't expire. It stops working only if you remove the app from the
portfolio, move the Instagram account to another portfolio, or Meta revokes it. The portal
emails you if that happens; then repeat step 6 and paste the new token.

Replies later than 24 hours after a message need Meta's **Human Agent** feature, which
requires App Review. Then turn on "Use the human agent tag" in Settings > Notifications.

## Likes and comments (added in 0.4.0)

The portal follows the likes and comments on your newest posts. Like counts work with the
token you already have. To read the **comments themselves** (text and who wrote them), and to
**reply**, comment and hide comments from the portal, the token needs one more permission - if
you set up the portal before 0.4.0, add it like this:

1. App Dashboard > **Use cases** > **Customize** next to the Instagram use case > **API setup
   with Unified login**.
2. Under **1. Configure your app**, edit your configuration and add **`instagram_manage_comments`**.
3. Under **2. Generate access tokens**, click **Generate token** again (step 6 above) and copy
   the new token.
4. Portal > **Settings > Instagram** > paste it > **Save and check**. The next check (or
   **Likes & comments > Check now**) reads the comments.

Older apps with "API setup with Instagram login": add `instagram_business_manage_comments`
instead, then generate and paste a new token the same way.

This needs your Instagram or Facebook login, so do it before you lock the password away.
Instagram never shares *who* liked a post through the API - only how many.

## Older apps: API setup with Instagram login

If your app still shows **API setup with Instagram login**: add the permissions
`instagram_business_content_publish` and `instagram_business_manage_comments`
(`instagram_business_basic` and `instagram_business_manage_messages` are there by default), then under **Generate access tokens**
click **Add account**, accept the tester invitation as in step 5.3, click **Generate token** and
copy it (starts with `IGAA…`, valid 60 days). The portal renews this kind every week, so it
doesn't expire while the portal runs.

## Good to know

- No webhooks: the portal asks Instagram for new messages every couple of minutes (well under
  Meta's limit of 2 requests a second), so nothing on the internet needs to reach your network.
- Treat the token like a password. Anyone with it can read and send your DMs and post for you.
  To cut it off, remove the app from your portfolio (Business settings) or from Instagram
  (Settings > Website permissions > Apps and websites).
