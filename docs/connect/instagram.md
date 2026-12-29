# Connect Instagram

Pantheon posts your approved clips as Instagram Reels at the planned time. Your computer (Mac, Windows or Linux) must be on,
awake and online then.

**Time:** ~30 min, once · **You need:** an Instagram account you can switch to Creator (or Business) and keep
public, a Facebook account (to sign in to Meta's developer site), and a phone or email that Meta can verify.

You create your **own** small "app" on Meta's developer site. It is free, it is only for you, and it does not need
Meta's App Review, because it only posts to your own account. Pantheon never sees your Instagram or Facebook password:
you sign in on Meta's pages, and Pantheon only receives a token that you paste in.

Meta renames buttons now and then. If a label differs slightly, pick the closest match.

## Steps

**A. Make your Instagram account a Creator account** (on your phone)

1. In the Instagram app, open your profile → **☰ menu** → **Account type and tools** → **Switch to professional
   account** → choose **Creator**. Skip this if it already says Creator or Business.
2. Make sure the account is **public**: **☰ menu** → **Account privacy** → **Private account** must be off.

**B. Create a free business portfolio** (on your computer, in your browser)

3. Go to **business.facebook.com** and sign in with Facebook.
4. Click **Create a business portfolio** (sometimes just **Create account**). Business name: anything, e.g. your
   artist name. Then add your name and email → **Create**. Confirm the email Meta sends you.
   This is just a container that Meta requires. No company, paperwork or Facebook Page is needed.

**C. Create your Meta app**

5. Go to **developers.facebook.com** → **My Apps** (top right). The first time, Meta asks you to register as a
   developer: follow its steps (accept the terms, verify your phone or email).
6. Click **Create app**. App name: anything, e.g. `Pantheon`. Click **Next**.
7. **Use cases:** tick **"Manage messaging & content on Instagram"**. If you don't see it, click the **Content
   management** filter on the left. Click **Next**.
8. **Business:** choose the business portfolio you made in step 4. Click **Next**, then **Go to dashboard**.
   If you already created the app without a portfolio: **App settings → Basic** → **Business portfolio** → pick it
   → **Save changes**.

**D. Set up Instagram login for the app**

9. In the app's left menu: **Use cases** → **Customize** next to "Manage messaging & content on Instagram".
10. Open **API setup with Unified login**. You may only see "Unified login" and "Facebook login", with no
    "Instagram login". That's expected: use **Unified login**.
11. If it asks you to **create a configuration** first:
    - Make sure **instagram_basic**, **instagram_content_publish** and **instagram_manage_insights** are included.
    - If it asks how long tokens should last, pick **Never expires**.
    - If it insists on a **Redirect URL**, enter `https://localhost/`. Pantheon doesn't use it.
    - Click **Save**.
12. Click **Add account** and invite your Instagram account as an **Instagram Tester**.
13. Accept the invite. This is the step most people miss, and it only works on the **Instagram website**, not in
    the phone app. On your computer, go to **instagram.com**, signed in as the account you invited → **Settings** →
    **Website permissions** → **Apps and websites** → **Tester invites** → **Accept**.
14. Back on Meta's page (reload it), click **Generate token** next to your account. Then click **Copy**.
    Meta shows the token **only once**, so go straight to step 15.

**E. Paste it into Pantheon**

15. In Pantheon's welcome page, on the **Instagram** card:
    - **Access token**: paste the token (Cmd+V on a Mac, Ctrl+V on Windows or Linux). It stays hidden.
    - **Instagram username**: leave empty, unless your app has more than one Instagram account. Then type the one
      to post as, without @.
16. Click **Connect**. Pantheon checks the token with Meta once and stores it in the **Keychain** (Mac), **Credential Manager**
    (Windows) or **keyring** (Linux), never in a file. The card then shows **✓ @yourname**.

Prefer Terminal? `pantheon connect instagram` asks for the same token.

## If something goes wrong

- **"Meta didn't accept this token"**: the token was cut off, or it's an old one. Click **Generate token** again,
  use the **Copy** button (don't select the text by hand), and paste the new one.
- **"The token works, but no Instagram account is added to your Meta app yet"**: the tester invite wasn't accepted
  (step 13), or it was accepted for a different Instagram account. Accept it on instagram.com, then generate a new
  token.
- **It connected the wrong account** (e.g. your personal one instead of your music one): the token belongs to
  whichever account you added in step 12. Add the right account, accept its invite (log in to instagram.com **as
  that account**), generate a token next to **that** account, and connect again. Or type the right username in
  **Instagram username**.
- **"…is a personal account"**: do step 1 (switch to Creator), then generate a new token.
- **"missing a permission"**: in step 11, add the content publishing and insights permissions to the configuration,
  save, and generate a new token.
- **No "API setup with Unified login" tab**: the app isn't connected to a business portfolio yet. Do step 8.
- **Can't find the tester invite**: make sure you're on **instagram.com** in a browser (not the app), logged in as the
  invited account. Invites can take a minute to appear.
- **"Couldn't reach Meta"**: check your internet and try again.

## What Pantheon can and can't do here

- Posts **public Reels** (shown in your feed and the Reels tab) with your caption and hashtags. Up to 100 posts per
  24 h, which Meta reports for each account.
- Instagram's API has **no scheduling**, so Pantheon's own scheduler posts at the planned time. Your computer has
  to be on and awake.
- The cover is the **video frame** at the moment Pantheon picked. Meta only accepts a separate cover image from a
  public web address.
- It **can't add Instagram library music**; your clip's own audio is used.
- Views, reach, likes, saves and watch time show up in Pantheon after a while: Meta's numbers can lag up to 48 h.
  The token lasts as set in step 11. If it ever stops working, Pantheon says "connect again" and posts nothing twice.
