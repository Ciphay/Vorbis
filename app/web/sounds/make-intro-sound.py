#!/usr/bin/python3
"""Intro sound "Aurora" (E103, start animation components/intro.js): pure synthesis, only the Python standard library
(math, random with a fixed seed, struct, wave), no foreign material. Belongs in the package (own synthesis).

  python3 -I make-intro-sound.py <output.wav>        (make-sounds.sh calls it for sounds/intro.wav)

Result: 3.9 s, 44.1 kHz, stereo, 16 bit, peak about −10 dBFS, about −22 LUFS (like the sound of E92).
Same input = same file (fixed random seed; tests/unit/test_intro_sound.py checks that).
Time axis like the animation (ms from the start of the sound):
     0  Air: filtered noise, the filter opens with the light seam and the curtain (until ~1.6 s)
   150  Pad sound Fmaj9 (F2 C3 A3 E4 G4), per voice two slightly detuned oscillators left/right,
        low-pass opens until 1.6 s and closes slowly again
  1050  Glass sound: a bell from the partials of a free bar (1 : 2.756 : 5.404 : 8.933), when the lettering lands
  1450  Shimmer: high partials with a slight upward glide, travels from left to right with the highlight
  1500  Foundation: soft F1/F2 under "LAUNCHER"
  then decay with reverb until 3.9 s
"""
import math
import random
import struct
import sys
import wave

SR = 44100
DUR = 3.9
N = int(SR * DUR)
TAU = 2 * math.pi
rng = random.Random(20261024)


def smooth(x):            # 0…1 weich (smoothstep)
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def env_ad(t, start, attack, decay):
    """Entry at start, rise attack (s), then exponential decay with time constant decay."""
    if t < start:
        return 0.0
    u = t - start
    a = smooth(u / attack) if attack > 0 else 1.0
    return a * math.exp(-max(0.0, u - attack) / decay)


L = [0.0] * N
R = [0.0] * N
sendL = [0.0] * N          # share for the reverb
sendR = [0.0] * N

# ------------------------------------------------------------------ 1. Luft (Rauschen durch wanderndes Bandpassfilter)
for ch, out in ((0, L), (1, R)):
    low = band = 0.0
    for n in range(N):
        t = n / SR
        if t > 2.2:
            break
        fc = 300 + 3200 * smooth(t / 1.5)                 # opens with the curtain
        f = 2 * math.sin(math.pi * fc / SR)
        q = 0.55
        x = rng.uniform(-1, 1)
        low += f * band
        high = x - low - q * band
        band += f * high
        g = 0.055 * smooth(t / 0.5) * (1 - smooth((t - 1.0) / 1.2))
        out[n] += band * g
        (sendL if ch == 0 else sendR)[n] += band * g * 0.4

# ------------------------------------------------------------------ 2. Pad sound Fmaj9 (additive, sawtooth-like, low-pass over the partials)
VOICES = [87.31, 130.81, 220.00, 329.63, 392.00]
LEVEL = [0.9, 0.75, 0.6, 0.45, 0.38]
BLOCK = 256


def cutoff(t):
    if t < 1.6:
        return 380 + 2000 * smooth((t - 0.15) / 1.45)
    return 2380 - 1100 * smooth((t - 1.6) / 2.3)


def pad_gain(t):
    a = smooth((t - 0.15) / 0.9)
    rel = math.exp(-max(0.0, t - 2.3) / 0.75)
    return a * rel


for vi, f0 in enumerate(VOICES):
    for side, cents in ((0, -4.0), (1, 4.0)):
        f = f0 * 2 ** (cents / 1200)
        parts = [k for k in range(1, 17) if k * f < 6000]
        # oscillator as a rotation (recursion): two states per partial
        st = []
        for k in parts:
            w = TAU * k * f / SR
            ph = rng.uniform(0, TAU)
            st.append([math.sin(ph), math.sin(ph - w), 2 * math.cos(w), k])
        out = L if side == 0 else R
        for b0 in range(0, N, BLOCK):
            t = b0 / SR
            fc = cutoff(t)
            g = pad_gain(t) * LEVEL[vi] * 0.036
            if g < 1e-5:
                for s in st:                                   # Zustand weiterdrehen, stumm
                    for _ in range(min(BLOCK, N - b0)):
                        s[0], s[1] = s[2] * s[0] - s[1], s[0]
                continue
            amps = [g / s[3] / math.sqrt(1 + (s[3] * f / fc) ** 4) for s in st]
            for n in range(b0, min(N, b0 + BLOCK)):
                acc = 0.0
                for s, a in zip(st, amps):
                    y = s[2] * s[0] - s[1]
                    s[1] = s[0]
                    s[0] = y
                    acc += a * y
                out[n] += acc
                (sendL if side == 0 else sendR)[n] += acc * 0.25

# ------------------------------------------------------------------ 3. Glass sound when the lettering lands (free bar, not harmonic)
BAR = [(1.0, 1.0, 1.7), (2.756, 0.42, 0.9), (5.404, 0.22, 0.45), (8.933, 0.10, 0.25)]


def bell(t0, f0, level, pan_l, pan_r):
    for ratio, amp, dec in BAR:
        f = f0 * ratio
        if f > 16000:
            continue
        w = TAU * f / SR
        for n in range(int(t0 * SR), N):
            u = n / SR - t0
            e = smooth(u / 0.004) * math.exp(-u / dec)
            if e < 1e-5 and u > 0.01:
                break
            v = level * amp * e * math.sin(w * (n - t0 * SR))
            L[n] += v * pan_l
            R[n] += v * pan_r
            sendL[n] += v * pan_l * 0.9
            sendR[n] += v * pan_r * 0.9


bell(1.05, 1318.51, 0.060, 0.9, 1.0)       # E6, Quinte zum Akkord
bell(1.12, 1975.53, 0.022, 1.0, 0.75)      # B6, quiet behind: acts like a sheen, not like a melody

# ------------------------------------------------------------------ 4. Shimmer with the highlight (left -> right)
for f0, amp, delay in ((2637.0, 0.020, 0.00), (3520.0, 0.014, 0.06), (4186.0, 0.010, 0.12), (5274.0, 0.007, 0.18)):
    ph = 0.0
    for n in range(int((1.45 + delay) * SR), int(2.9 * SR)):
        u = n / SR - 1.45 - delay
        f = f0 * (1 + 0.012 * smooth(u / 0.9))           # glides up a little
        ph += TAU * f / SR
        e = smooth(u / 0.25) * math.exp(-u / 0.45)
        trem = 0.75 + 0.25 * math.sin(TAU * 7.0 * u)        # leichtes Flirren
        pan = smooth(u / 0.9)                               # 0 links … 1 rechts
        v = amp * e * trem * math.sin(ph)
        L[n] += v * math.cos(pan * math.pi / 2)
        R[n] += v * math.sin(pan * math.pi / 2)
        sendL[n] += v * 0.8
        sendR[n] += v * 0.8

# ------------------------------------------------------------------ 5. Fundament unter „LAUNCHER“
for n in range(int(1.5 * SR), N):
    u = n / SR - 1.5
    e = smooth(u / 0.25) * math.exp(-u / 1.1)
    v = e * (0.050 * math.sin(TAU * 43.65 * u) + 0.030 * math.sin(TAU * 87.31 * u))
    L[n] += v
    R[n] += v

# ------------------------------------------------------------------ 6. Reverb (Freeverb-like: four comb filters, two all-passes per side)


def reverb(x, combs, aps, fb=0.80, damp=0.30):
    y = [0.0] * len(x)
    for d in combs:
        buf = [0.0] * d
        i = 0
        lp = 0.0
        for n in range(len(x)):
            o = buf[i]
            lp = o * (1 - damp) + lp * damp
            buf[i] = x[n] + lp * fb
            i = (i + 1) % d
            y[n] += o
    for d in aps:
        buf = [0.0] * d
        i = 0
        for n in range(len(y)):
            b = buf[i]
            o = -y[n] + b
            buf[i] = y[n] + b * 0.5
            i = (i + 1) % d
            y[n] = o
    return y


wetL = reverb(sendL, [1557, 1617, 1491, 1422], [556, 441])
wetR = reverb(sendR, [1580, 1640, 1514, 1445], [579, 464])

# ------------------------------------------------------------------ Summe, weiche Begrenzung, Ausblenden, 16 Bit
mix = []
for n in range(N):
    t = n / SR
    fade = 1.0 - smooth((t - (DUR - 0.45)) / 0.45)
    a = (L[n] + 0.22 * wetL[n]) * fade
    b = (R[n] + 0.22 * wetR[n]) * fade
    mix.append((a, b))
peak = max(max(abs(a), abs(b)) for a, b in mix) or 1.0
target = 10 ** (-12.5 / 20)                     # after limiting, peak about −10 dBFS, around −21 LUFS as before
k = target / peak
frames = bytearray()
for a, b in mix:
    for v in (a, b):
        v = math.tanh(v * k * 1.05) / math.tanh(1.05)   # spares peaks, hardly changes the sound
        v += (rng.random() - rng.random()) / 32768      # TPDF-Dither
        frames += struct.pack("<h", max(-32767, min(32767, int(round(v * 32767)))))
with wave.open(sys.argv[1], "wb") as w:
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(SR)
    w.writeframes(bytes(frames))
print(sys.argv[1], "%.2f s" % DUR)
