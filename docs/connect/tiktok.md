# Connect TikTok

Pantheon sends each approved video to your TikTok **drafts** at its planned time; you add the caption and post it
in the TikTok app (about 30 seconds per post). This computer must be on and awake at the planned time.

**Time:** ~25 min (+10 min if TikTok insists on a website, see step 4) · **You need:** the TikTok account you post
with, the TikTok app on your phone, this computer (Mac, Windows or Linux).

TikTok makes everyone who uses its posting API create their own "developer app". It sounds technical, but you only
fill in forms. You will **not** submit anything for TikTok's review: Pantheon works in TikTok's **Sandbox** mode,
which needs no review.

## Steps

1. **Log in as a developer.** Go to **developers.tiktok.com** and click **Log in**. Use the TikTok account you post
   with. If TikTok asks you to register as a developer and accept its terms, do that.

2. **Create the app.** Click your profile picture at the top right → **Manage apps** → **Connect an app**
   (sometimes called "Create app"). If it asks who owns the app, choose yourself (individual).

3. **Fill in the basics.**
   - **App name:** anything, e.g. *Pantheon*. Only you see it, on the sign-in screen.
   - **Icon:** any square picture. **Category:** e.g. *Entertainment*.
   - **Description:** one line, e.g. *Uploads my own guitar videos to my TikTok drafts.*
   - **Platform:** tick **Desktop** only.

4. **Don't fight the "required" fields: switch to Sandbox.** The page also asks for a Terms of Service URL, a
   Privacy Policy URL, a Web/Desktop URL, URL verification and a demo video. Those are only for **Submit for review**,
   which you don't need. If **Save** refuses with *"Please correct all errors before you save changes, or submit
   changes for review"*, look at the **top of the app page** for the **Production / Sandbox** switch, choose
   **Sandbox** and create one (any name). Do every following step **inside the Sandbox**.
   - Only if even the Sandbox won't continue without website addresses: see *"TikTok insists on a website"* below.

5. **Add two products.** In the Sandbox, click **Add products** and add:
   - **Login Kit** (lets Pantheon sign in),
   - **Content Posting API** (sends videos to your drafts). If you see a **Direct Post** switch, leave it **off**.

   You can ignore **Share Kit**, **Webhooks** and **Data Portability API**. Older guides mention a "Display API":
   it no longer exists as a separate product.

6. **Check the permissions (Scopes).** In the Sandbox's **Scopes** list you need **`user.info.basic`** and
   **`video.upload`** (it appears once Content Posting API is added). `user.info.profile` may be listed too; that's
   fine. Pantheon doesn't ask for `video.list`, because Sandbox apps get a sign-in error with it.

7. **Set the redirect URI.** Open **Login Kit** → **Redirect URI** (Desktop) and add exactly:

   `http://127.0.0.1:8723/callback/`

   Use the digits `127.0.0.1` (not "localhost"), keep the slash at the end, no spaces. Save.

8. **Add yourself as a test user.** In the Sandbox settings find **Target users** (or "Sandbox accounts") →
   **Add account**, and sign in with the TikTok account you post with. Without this, signing in fails.

9. **Copy the keys.** Still in the **Sandbox** (its keys differ from Production!), find **Client key** and
   **Client secret**. Use the small **copy icon** next to each: selecting the text by hand easily grabs extra
   characters.

10. **Connect in Pantheon.** Open Pantheon's welcome page → **TikTok** and fill in:
    - **Client key**: paste the Client key (**Cmd+V** on a Mac, **Ctrl+V** on Windows and Linux).
    - **Client secret**: paste the Client secret.
    - **Your TikTok username**: your @name without the @ (Sandbox apps can't read it, and Pantheon needs it for
      links to your posts).

    Click **Connect**. TikTok opens in your browser: sign in if asked and click **Authorize**. When the browser says
    *"Signed in to TikTok. You can close this tab and go back to Pantheon"*, Pantheon shows TikTok as connected. You
    have 5 minutes to finish the browser part. The keys and the sign-in are stored only on this computer, in the
    **Keychain** (Mac), **Credential Manager** (Windows) or **keyring** (Linux), never in a file.

## If something goes wrong

- **TikTok says "correct the following: client_key".** The key is wrong: usually the Production key instead of the
  Sandbox key, or extra characters pasted along. Copy the Sandbox Client key with its copy icon and connect again.
  (Pantheon refuses keys that contain spaces or symbols before TikTok sees them.)
- **TikTok says "correct the following: scope".** A permission Pantheon asks for isn't enabled in the Sandbox.
  Check that **Content Posting API** is added *in the Sandbox* (step 5) and `video.upload` is listed (step 6).
- **"Redirect URI host should be {localhost}:{port} or {127.0.0.1}:{port}".** Type the address exactly as in step 7.
- **Save keeps failing with "Please correct all errors…".** You are still on the Production form: switch to
  Sandbox (step 4).
- **Signed in, but no video ever arrives.** Make sure your account is a **Target user** (step 8) and look in the
  TikTok app's **Inbox** for the notification.
- **"Too many videos are waiting in your TikTok drafts inbox".** TikTok allows at most 5 waiting drafts per 24 h.
  Post or delete some in the app; Pantheon retries later.
- **"Port 8723 is busy".** Another program uses it. Quit it, or change `tiktok.redirect_port` in
  `config.local.json` and register the matching redirect URI in step 7.
- **After ~6 months TikTok shows as not connected.** The sign-in lasts 180 days; click **Connect** again (the keys
  are remembered).

### TikTok insists on a website

Pantheon includes a ready-made mini website in `docs/tiktok-app-site/` (home, Terms of Service, Privacy Policy).

1. In the three `.html` files replace **`@YOUR_TIKTOK_USERNAME`** with your TikTok @name and **`CONTACT_EMAIL`**
   with an email you're happy to show publicly. Read them: they must stay true for you.
2. Create a free account at **github.com** → **+** → **New repository** → name `pantheon`, **Public**, tick
   **Add a README file** → **Create repository**.
3. **Add file** → **Upload files** → drag in the four files from `docs/tiktok-app-site/` → **Commit changes**.
4. In the repository (not your account!) open **Settings** (last tab) → **Pages** → **Deploy from a branch** →
   branch **main**, folder **/ (root)** → **Save**. If you only see "Add a domain", you're in your *account*
   settings. After a minute your site is at `https://YOUR-GITHUB-NAME.github.io/pantheon/`.
5. In TikTok use `…/pantheon/terms.html`, `…/pantheon/privacy.html` and `…/pantheon/` as the three URLs.
6. For **verification** choose **URL prefix** (a github.io address can't do domain verification), enter
   `https://YOUR-GITHUB-NAME.github.io/pantheon/`, download TikTok's small `.txt` file, upload it to the same
   repository, wait a minute and click **Verify**. Notion or Google Sites pages can't hold that file.

You still don't need the demo video, because you don't submit for review.

## What Pantheon can and can't do here

- **Drafts, not automatic posts.** Videos land in your TikTok inbox; nothing is public until you post it in the app.
  The dashboard has a **Copy caption** button, because TikTok's drafts upload can't carry the caption.
- **Status follows TikTok.** After you post, Pantheon shows "TikTok reviewing", then "Published" with the link. A
  draft you post for friends/followers only shows as "Published (not public)" without a link. A deleted draft
  can't be seen: dismiss it on the dashboard.
- **No view counts from TikTok** while the app is in Sandbox (TikTok refuses that permission).
- **Limits:** at most 5 waiting drafts per 24 h; TikTok has no scheduling of its own, so Pantheon uploads at the
  planned time from this computer.
- **Automatic public posting** would need TikTok's app audit, which TikTok doesn't grant to personal tools.
