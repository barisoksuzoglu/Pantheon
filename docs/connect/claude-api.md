# Connect Claude

ORION uses Claude to find the best moments in your recording, and MERLIN uses it to write captions and hashtags. Without Claude, Pantheon still works: it picks clips by simple rules and writes template captions.

**Time:** ~3 min · **You need:** an email address and a payment card. The Claude API is billed separately from a Claude.ai subscription.

1. Go to **console.anthropic.com** and sign up or sign in. This is Anthropic's developer console, not the Claude chat app.
2. Open **Settings → Billing** and add a payment method. Buy a small amount of credit to start with.
3. Optional but wise: in **Settings → Limits**, set a monthly spend limit so the bill can never surprise you.
4. Open **Settings → API keys** and click **Create key**. Name it **Pantheon** and click **Create**.
5. Click **Copy**. The key starts with `sk-ant-`, and the console shows it only once.
6. In Pantheon, paste it into **Claude API key** and click **Connect**. Pantheon checks the key with Anthropic before saving it.

## If something goes wrong

- **"Anthropic didn't accept this key"**: the key was revoked, or part of it was cut off when copying. Create a new key and copy it again.
- **"Couldn't reach Anthropic"**: check your internet connection and try again.
- **Captions are still templates after connecting**: captions are written when MERLIN runs. On a recording made before you connected, use **Agents** → **Apply & run** with MERLIN on to write them again.
- **Lost the key?** That's fine. Delete it in the console, create a new one and connect again.

## What Pantheon can and can't do here

- Use Claude only to pick clips and write captions. Your video files are never uploaded to Anthropic.
- What is sent: timing and sound measurements of the candidate moments, a few still frames from each, each clip's cover picture, and your artist profile (name, style, gear) from the settings.
- You pay Anthropic directly for what Pantheon uses. A spend limit in the console caps it.
- **Disconnect** removes the key from your Mac. To be fully safe, also delete it in the console.
