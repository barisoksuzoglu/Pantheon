"""Generate a synthetic "guitar performance" with known ground truth, for testing ORION.

Sections (seconds):
   0-18  slow quiet arpeggios (dull)          -> should be rejected
  18-20  ring-out
  20-38  riff A, medium density               -> maybe
  38-62  SOLO 1: fast high-register run, bends, vibrato, climax  -> should be selected
  62-75  sparse sustained chords (dull)        -> should be rejected
  75-91  riff A again (duplicate of 20-38)     -> must not be selected alongside the first riff
  91-108 SOLO 2: wide-interval fast arpeggios + final bend & vibrato hold -> should be selected
 108-112 silence
Usage: python tools/make_test_video.py samples/test_performance.mp4
"""
import subprocess
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

SR = 44100
rng = np.random.default_rng(7)


def midi_hz(m):
    return 440.0 * 2 ** ((m - 69) / 12)


def note(m, dur, amp=0.3, bend=0.0, bend_at=0.3, vib=0.0, ring=1.0):
    """Plucked-string-ish tone with optional bend (semitones) and vibrato depth (semitones)."""
    n = int(SR * dur * ring)
    t = np.arange(n) / SR
    pitch = np.full(n, float(m))
    if bend:
        b0 = int(SR * dur * bend_at)
        ramp = int(SR * 0.15)
        pitch[b0:b0 + ramp] += np.linspace(0, bend, len(pitch[b0:b0 + ramp]))
        pitch[b0 + ramp:] += bend
    if vib:
        start = int(SR * 0.2)
        env = np.clip((t - 0.2) / 0.15, 0, 1)
        pitch[start:] += (vib / 2) * np.sin(2 * np.pi * 5.5 * t[start:]) * env[start:]
    f = midi_hz(pitch)
    phase = 2 * np.pi * np.cumsum(f) / SR
    y = np.zeros(n)
    for k in range(1, 9):
        y += (1 / k ** 1.2) * np.sin(k * phase) * np.exp(-t * (1.2 + 0.7 * k))
    att = np.clip(t / 0.003, 0, 1)
    y *= att
    y[: int(0.004 * SR)] += rng.normal(0, 0.3, int(0.004 * SR))
    return amp * y / (np.abs(y).max() + 1e-9)


def place(buf, start, y, legato=False):
    i = int(start * SR)
    j = min(len(buf), i + len(y))
    if legato:  # monophonic line: damp whatever is still ringing
        tail = min(len(buf) - i, int(4 * SR))
        fade = min(int(0.01 * SR), tail)
        w = np.zeros(tail)
        w[:fade] = np.linspace(1, 0, fade)
        buf[i:i + tail] *= w
    buf[i:j] += y[: j - i]


def main(out: Path):
    total = 112.0
    buf = np.zeros(int(SR * total))
    # 0-18: slow arpeggios, quiet
    chords = [[40, 47, 52, 55], [45, 52, 57, 60], [43, 50, 55, 59], [38, 45, 50, 54]]
    t = 0.5
    while t < 17.5:
        for m in chords[int(t / 4) % 4]:
            place(buf, t, note(m, 0.7, amp=0.08, ring=2.5))
            t += 0.7
    # 20-38: riff A (repeating 2-bar figure)
    riff = [52, 52, 55, 57, 52, 60, 59, 57]
    def play_riff(t0, t1):
        t = t0
        while t < t1:
            for m in riff:
                place(buf, t, note(m, 0.25, amp=0.22, ring=1.2), legato=True)
                t += 0.25
    play_riff(20.0, 38.0)
    # 38-62: solo 1
    scale = [64, 66, 67, 69, 71, 72, 74, 76, 78, 79, 81, 83, 84]
    t = 38.0
    k = 0
    while t < 61.0:
        phase = (t - 38) / 23
        speed = 0.11 - 0.03 * phase           # accelerates (climax)
        amp = 0.25 + 0.15 * phase
        if abs(t - 46) < 0.06 or abs(t - 53) < 0.06 or abs(t - 58.5) < 0.06:
            place(buf, t, note(76 + int(phase * 5), 1.4, amp=amp, bend=2, bend_at=0.15, vib=0.5), legato=True)
            t += 1.4
            continue
        if abs(t - 50) < 0.06:
            place(buf, t, note(81, 1.2, amp=amp, vib=0.6), legato=True)
            t += 1.2
            continue
        idx = int(6 + 6 * np.sin(k * 0.45))
        place(buf, t, note(scale[idx % len(scale)], speed * 1.5, amp=amp, ring=1.0), legato=True)
        t += speed
        k += 1
    place(buf, 61.0, note(84, 1.0, amp=0.4, vib=0.7), legato=True)
    # 62-75: sparse chords
    for i, tt in enumerate(np.arange(63.0, 74.0, 2.5)):
        for m in chords[i % 4]:
            place(buf, tt, note(m, 2.0, amp=0.06, ring=1.0))
    # 75-91: riff A again
    play_riff(75.0, 91.0)
    # 91-108: solo 2, wide intervals (tapping-like)
    pattern = [57, 64, 69, 76, 81, 76, 69, 64]
    t = 91.0
    k = 0
    while t < 105.0:
        shift = [0, 3, 5, 7][int((t - 91) / 3.5) % 4]
        place(buf, t, note(pattern[k % 8] + shift, 0.12, amp=0.3, ring=1.0), legato=True)
        t += 0.083
        k += 1
    place(buf, 105.0, note(79, 2.8, amp=0.4, bend=2, bend_at=0.1, vib=0.6), legato=True)

    buf = buf / (np.abs(buf).max() + 1e-9) * 0.8
    buf += rng.normal(0, 0.0008, len(buf))   # room noise
    out.parent.mkdir(parents=True, exist_ok=True)
    wav = out.with_suffix(".wav")
    sf.write(wav, np.stack([buf, buf], axis=1), SR)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30:duration={total}",
                    "-i", str(wav), "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-shortest", str(out)], check=True)
    wav.unlink()
    print(f"wrote {out}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "samples/test_performance.mp4"))
