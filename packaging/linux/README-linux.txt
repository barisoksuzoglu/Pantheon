PANTHEON FOR LINUX
==================

You need: 64-bit Linux on Intel or AMD (Ubuntu 20.04 or newer, Debian 10+, Fedora, Mint and similar), a desktop
with a keyring (GNOME Keyring or KWallet: standard on GNOME, KDE, Cinnamon, Xfce), and about 1.5 GB free space plus
room for your videos. Pantheon opens best in Chrome, Chromium, Edge, Brave or Vivaldi; without one of those it opens
as a tab in your default browser.

INSTALL
1. Extract Pantheon-Linux.tar.gz somewhere you'll keep it, for example your home folder:
       tar -xzf Pantheon-Linux.tar.gz
   (or right-click it in your file manager -> Extract Here). Keep the whole "Pantheon" folder together.
2. Open the Pantheon folder and run "pantheon" (double-click it and choose Run, or in a terminal: ./Pantheon/pantheon).
3. Pantheon opens in its own window on the welcome page. The first start takes up to a minute.
   It also adds Pantheon to your applications menu, so next time open it from there.

AFTER THAT
- Connect the accounts you want to post to; the guide for each one opens next to its form.
- Your recordings, calendar and settings live in ~/.local/share/Pantheon.
- Sign-ins are saved in your desktop's keyring on this computer only, never in files.
- Closing the window is fine: if a video is still processing, Pantheon finishes it in the background, then stops.
- To post at the planned times, turn on the scheduler in the Calendar (a systemd user timer, or cron where there's
  no systemd). It runs while your computer is on and you're logged in.

UNINSTALL
1. In the Calendar, turn the scheduler off.
2. Delete the Pantheon folder and ~/.local/share/applications/pantheon.desktop.
3. Optional: delete ~/.local/share/Pantheon (your recordings and calendar).

If something goes wrong, the log is ~/.local/share/Pantheon/logs/app.log.

LICENCES
Pantheon includes Python (python.org, python-build-standalone build), open-source Python packages and FFmpeg
(ffmpeg.org, BtbN build), each under its own licence. The FFmpeg build is GPL-licensed; see bin/FFMPEG-LICENSE.txt.
Source: ffmpeg.org.
