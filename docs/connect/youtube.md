# Connect YouTube

Pantheon uploads your clips as YouTube Shorts with your cover as the thumbnail. Scheduled Shorts go public at the planned time even if your computer is off.

**Time:** ~15 min · **You need:** the Google account that owns your YouTube channel, a web browser on this computer, and (for custom thumbnails) a phone that can receive a text message.

Pantheon doesn't come with a shared Google app. You make your own small one in Google Cloud. It's free, and only you can use it. That sounds technical, but it's mostly clicking through the steps below.

## Steps

1. **Sign in to the right Google account.** In your browser, open youtube.com and check the avatar at the top right. It must be the account (or Brand Account) that owns the channel you want to post to. Do all of the steps below with that account.

2. **Make your own Google app in Personal mode.** On Pantheon's welcome page, click the link **Google Cloud: set up Personal mode**. It opens console.cloud.google.com/auth/overview/personal.
   - Accept Google Cloud's terms if it asks. It's free, and no credit card is needed.
   - Give it a name you'll recognise, such as *Pantheon*. Google creates a project for you.
   - When it asks for the **Application type**, choose **Desktop app**. Don't pick *Web application*.
   - Click **Create**. A window then shows your new client. Click **Download JSON** right away. You get a file named like `client_secret_….json` in your Downloads folder. Google shows this download only once, so don't close that window before you have the file.

   *Why Personal mode:* only your own Google account can use the app. You skip Google's "unverified app" warning, and your sign-in doesn't expire after 7 days. Testing mode has both of those problems.

3. **Turn on the two YouTube APIs.** On the welcome page, click **Turn on YouTube Data API v3**. Check that the project at the top of the Google Cloud page is the one you just made, then click **Enable**. Do the same with **Turn on YouTube Analytics API**. If a button says **Manage** instead of Enable, that API is already on.

4. **Give the file to Pantheon.** Back on Pantheon's welcome page, under YouTube, click **Google client file (client_secret_….json)** and choose the file from Downloads. Then click **Connect**.

5. **Sign in with Google.** A browser tab opens with Google's sign-in.
   - Pick the account from step 1.
   - If your channel is a **Brand Account**, Google shows *Choose an account or brand account*. Pick the **channel**, not your personal name.
   - On the permission page, tick **every box** (or **Select all**), then click **Continue**. Pantheon needs to upload, manage the videos it uploaded (to move or cancel a scheduled post), and read your stats.
   - The tab then says *Signed in to Google*. Close it and go back to Pantheon.

6. **Check the result.** The welcome page should show YouTube as connected with your channel's handle, for example *@yourchannel*. If it shows a yellow note, read it. Usually it means step 7 or a missing tick in step 5.

7. **Verify your channel by phone (for custom thumbnails).** Click **Verify your channel by phone (custom thumbnails)**, which opens youtube.com/verify, and follow YouTube's steps. Without it, your Shorts still post, but YouTube picks a frame as the thumbnail instead of your cover.

8. **Tidy up.** Your client file is now stored safely by Pantheon (in the Keychain on a Mac, in Credential Manager on Windows, in your keyring on Linux). Delete `client_secret_….json` from Downloads and empty the Trash (Recycle Bin on Windows).

## If something goes wrong

- **"Access blocked" or "access_denied" when signing in.** You chose a different Google account from the one that made the app. A Personal-mode app works only for the account that created it. Sign in with that account, or redo step 2 while signed in as the channel's account.
- **"Google hasn't verified this app".** Your app isn't in Personal mode: it was made under *Audience → External/Testing*. Redo step 2 from the Personal mode link. (If you keep a Testing app, click **Advanced → Go to … (unsafe)**. It's your own app, but the sign-in will stop working after 7 days.)
- **"That client is a 'Web application'".** You picked the wrong application type. In Google Cloud, go to **Google Auth Platform → Clients → Create client**, choose **Desktop app**, and download its JSON.
- **"That client file has no client secret" or "Google doesn't accept this app's client file".** The file is old, or the client was deleted or its secret was changed. Create a new **Desktop app** client and click **Download JSON** in the window that appears right after **Create**.
- **"The YouTube Data API v3 isn't turned on".** Do step 3, wait a minute, and click **Connect** again. Check the project name at the top of Google Cloud: it's easy to enable the API in a different project.
- **"That Google account has no YouTube channel".** You picked your personal account while the channel belongs to a Brand Account. Click **Connect** again and pick the channel on the *Choose an account or brand account* screen. If you really have no channel yet, create one on youtube.com first.
- **"Pantheon wasn't allowed to upload videos" or a yellow note about missing permissions.** A box was left unticked. Click **Connect** again and tick everything.
- **Nothing happens after clicking Connect.** Look for a new browser tab or window behind Pantheon. If the sign-in was left open for 10 minutes, it expires: click **Connect** again.
- **Stats stay empty.** Turn on the YouTube Analytics API (step 3). New Shorts also need 2–3 days before YouTube reports detailed stats.
- **Posts suddenly fail with "sign-in expired or was revoked".** Pantheon's access was removed (at myaccount.google.com/permissions, or by Google). Click **Connect** again. You don't need the file again unless you deleted the app.

## What Pantheon can and can't do here

- It posts **public** Shorts, either right away or scheduled. A scheduled Short sits as *private* in YouTube Studio until YouTube publishes it at the planned time. Your computer can be off.
- A Short must be vertical or square and up to 3 minutes long. Pantheon checks this before uploading.
- Your free Google quota allows about **100 uploads a day** per app, which is far more than you need. Moving or editing a scheduled post uses a little of a separate daily allowance. Both reset at midnight Pacific time.
- Your sign-in doesn't expire. It lasts until you disconnect on the welcome page or remove access at myaccount.google.com/permissions. Disconnecting revokes it at Google and removes it from your computer.
- Pantheon can't add YouTube music, effects or polls. It uses your clip's own sound.

*Prefer a terminal (Terminal on a Mac, PowerShell on Windows, any terminal on Linux)? `pantheon connect youtube` does the same as steps 4–5.*
