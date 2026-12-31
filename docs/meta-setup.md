# Connecting Instagram (Meta app and access token)

The portal talks to Instagram through Meta's official **Instagram API with Instagram login**.
For your own account you don't need App Review, business verification, a Facebook Page or
webhooks: an app in Development mode and a token from the App Dashboard are enough.

You need the Instagram password for this, so do it **before** you lock the password away.

## 1. Make the account a professional account

In the Instagram app: your profile > menu > **Account type and tools** > **Switch to
professional account**, then pick **Creator** or **Business** (either works). Professional
accounts are always public.

## 2. Let tools read your messages

In the Instagram app: **Settings > Messages and story replies > Message controls >
Connected tools** > turn on **Allow access to messages**. Without it the portal can't see
or answer your DMs.

## 3. Create a Meta developer account and app

1. Go to <https://developers.facebook.com>, log in and register as a developer if asked.
2. **My Apps > Create app**. Name it e.g. `social-portal`.
3. Use case: **Manage messaging & content on Instagram**. Skip connecting a business
   portfolio if offered. Create the app.
4. Open the use case and choose **API setup with Instagram login**.
5. Under permissions, `instagram_business_basic` and `instagram_business_manage_messages`
   are added by default. **Add `instagram_business_content_publish`** too (needed to post).

The app stays in **Development** mode. That's fine: it only ever serves your own account.

## 4. Generate the access token

1. In **API setup with Instagram login > Generate access tokens**, click **Add account**
   and log in to your Instagram account in the popup.
2. If the dashboard says the account has to accept an invitation first, open Instagram **on
   the web** > Settings > Website permissions > Apps and websites > **Tester invites** and
   accept it, then come back.
3. Click **Generate token** next to the account, log in again if asked, and **copy the token**
   (it starts with `IGAA…`). Tokens from the dashboard last 60 days.

## 5. Paste it into the portal

Portal > **Settings > Instagram** > paste > **Save and check**. It shows your username and
starts the first inbox check, which imports recent conversations without emailing you.

From then on the portal renews the token every week, so it doesn't expire as long as the
portal is running. It emails you if Instagram ever rejects it.

## When would you need the password again?

- The container was off for more than 60 days, or Instagram revoked the token (for example
  after a password change or a security check). Repeat step 4 and paste the new token.
- You want replies later than 24 hours after a message: that needs Meta's **Human Agent**
  feature, which requires App Review. Then turn on "Use the human agent tag" in
  Settings > Notifications.

## Good to know

- No webhooks: the portal asks Instagram for new messages every couple of minutes (well
  under Meta's limit of 2 requests a second), so nothing on the internet needs to reach
  your network.
- Don't use the token anywhere else, and don't share screenshots of it. Anyone with it can
  read and send your DMs and post for you until you remove the app's access in Instagram
  (Settings > Website permissions > Apps and websites).
