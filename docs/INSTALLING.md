# Installing Pantheon

Pantheon comes for **Mac** (Pantheon.dmg), **Windows** (Pantheon-Windows.zip; see [Windows](#windows)) and **Linux**
(Pantheon-Linux.tar.gz; see [Linux](#linux)).

## Mac

**You need:** a Mac with Apple Silicon (M1 or newer) running macOS 13 Ventura or later, and about 1 GB of free space plus room for your videos.

### Install

1. Open **Pantheon.dmg**.
2. Drag **Pantheon** onto the **Applications** folder in the window that opens.
3. Eject the Pantheon disk in Finder's sidebar.

### First launch (one time only)

Pantheon isn't signed by Apple yet, so macOS asks you to confirm it once:

1. Open **Pantheon** from Applications. macOS says it can't verify the app. Click **Done** (or **OK**).
2. Open **System Settings → Privacy & Security** and scroll down to **Security**.
3. Next to "Pantheon was blocked…", click **Open Anyway**, then confirm with your Mac password or Touch ID.
4. Click **Open**. From now on Pantheon opens normally.

### After that

- Pantheon opens on its **welcome page**. Connect the accounts you want to post to, following the guide next to each one.
- Your recordings, calendar and settings are kept in **~/Library/Application Support/Pantheon**. Use **Help → Show Data Folder** to open it.
- Account sign-ins are kept in your Mac's **Keychain**, never in files.
- Closing the window keeps Pantheon working in the background (a running video carries on). Click the Dock icon to bring it back, or press **Cmd+Q** to quit.
- To post at the planned times, turn on the **scheduler** in the Calendar. It works while your Mac is on and awake, even when Pantheon's window is closed.

### Uninstall

1. In the Calendar, turn the scheduler **off**.
2. Quit Pantheon and move it from Applications to the Trash.
3. Optional: delete **~/Library/Application Support/Pantheon**, which holds your recordings and calendar, and disconnect your accounts on the platforms' websites.

## Windows

The Windows version is new and hasn't been tried on a real PC yet. If something goes wrong, the log is in
`%LOCALAPPDATA%\Pantheon\logs\app.log`.

**You need:** Windows 10 or 11 (64-bit, Intel or AMD), Microsoft Edge (already on every Windows 10/11 PC), and about
1.5 GB of free space plus room for your videos.

### Install

1. Right-click **Pantheon-Windows.zip → Extract All…** and choose a place to keep it, for example Documents. Keep the
   whole **Pantheon** folder together.
2. Open the Pantheon folder and double-click **Start Pantheon**.
3. If Windows says "Windows protected your PC" (Pantheon isn't signed yet), click **More info → Run anyway**. Only once.
4. Pantheon opens in its own window. The first start can take up to a minute. It adds Pantheon to the Start menu and
   the desktop, so open it from there next time.

### After that

- Recordings, calendar and settings: **%LOCALAPPDATA%\Pantheon**.
- Sign-ins: **Windows Credential Manager** on this PC only, never in files.
- Closing the window is fine: a video that's still processing finishes in the background, then Pantheon stops.
- To post at the planned times, turn on the **scheduler** in the Calendar (a Windows scheduled task). It works while
  your PC is on and awake.

### Uninstall

1. In the Calendar, turn the scheduler **off**.
2. Delete the Pantheon folder and its Start menu and desktop shortcuts.
3. Optional: delete **%LOCALAPPDATA%\Pantheon**.

## Linux

The Linux version is new and hasn't been tried on a real Linux computer yet. If something goes wrong, the log is in
`~/.local/share/Pantheon/logs/app.log`.

**You need:** 64-bit Linux on Intel or AMD (Ubuntu 20.04 or newer, Debian 10+, Fedora, Mint and similar), a desktop
with a keyring (GNOME Keyring or KWallet), and about 1.5 GB of free space plus room for your videos. Pantheon opens
best in Chrome, Chromium, Edge, Brave or Vivaldi; otherwise it opens as a tab in your default browser.

### Install

1. Extract **Pantheon-Linux.tar.gz** where you'll keep it (file manager → Extract Here, or `tar -xzf Pantheon-Linux.tar.gz`).
2. Run **pantheon** inside the Pantheon folder (double-click → Run, or `./Pantheon/pantheon`).
3. Pantheon opens in its own window and adds itself to your applications menu.

### After that

- Recordings, calendar and settings: **~/.local/share/Pantheon**.
- Sign-ins: your desktop's **keyring**, on this computer only, never in files.
- Closing the window is fine: a video that's still processing finishes first, then Pantheon stops.
- To post at the planned times, turn on the **scheduler** in the Calendar (a systemd user timer, or cron). It works
  while your computer is on and you're logged in.

### Uninstall

1. In the Calendar, turn the scheduler **off**.
2. Delete the Pantheon folder and `~/.local/share/applications/pantheon.desktop`.
3. Optional: delete **~/.local/share/Pantheon**.

## Licences

Pantheon includes FFmpeg (ffmpeg.org) and Python (python.org) together with open-source Python packages, each under its own licence. The FFmpeg builds (Homebrew on Mac, gyan.dev on Windows, BtbN on Linux) include GPL-licensed parts; its source code is available from ffmpeg.org.
