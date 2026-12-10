#!/usr/bin/env python3
"""
Beat-synced car edit generator.

Analyses a song (kick/808 bass hits, snares, hi-hats/treble, beat grid,
build-ups, drops and calm sections) and turns car photos into a vertical
music video where every cut, zoom punch, shake, flash, RGB split, glitch,
glow and colour change is driven by the music.

    python3 make_edit.py song.mp3 input/*.jpg -o out/edit.mp4
        --length 30        length of the clip in seconds (default 30, built around the biggest drop)
        --full             use the whole song instead
        --start 42.0       force the clip start (seconds)
        --scale 0.5        render smaller for a quick preview
        --shots shots.json hand-picked camera moves per photo
"""
import argparse
import json
import math
import os
import subprocess
import sys
import tempfile

import cv2
import librosa
import numpy as np
from scipy.ndimage import uniform_filter1d

cv2.setNumThreads(4)

# --------------------------------------------------------------------------
# audio analysis
# --------------------------------------------------------------------------

def _norm(x, lo=5, hi=97):
    a, b = np.percentile(x, lo), np.percentile(x, hi)
    return np.clip((x - a) / max(b - a, 1e-9), 0, 1)


def _smooth(x, seconds, hop_t):
    n = max(1, int(round(seconds / hop_t)))
    return uniform_filter1d(x, n, mode="nearest")


def _hits(env, sr, hop, delta, wait_s, times):
    env = env / max(np.percentile(env, 99.5), 1e-9)
    f = lambda s: max(1, int(round(s * sr / hop)))
    pk = librosa.util.peak_pick(env, pre_max=f(0.03), post_max=f(0.03), pre_avg=f(0.12),
                                post_avg=f(0.06), delta=delta, wait=f(wait_s))
    if len(pk) == 0:
        return np.zeros(0), np.zeros(0)
    s = env[pk]
    s = np.clip(s / max(np.percentile(s, 90), 1e-9), 0, 1)
    return times[pk], s


def analyze(path):
    with tempfile.TemporaryDirectory() as td:
        wav = os.path.join(td, "a.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-ac", "1", "-ar", "22050", wav], check=True)
        y, sr = librosa.load(wav, sr=22050, mono=True)
    hop = 256
    hop_t = hop / sr
    dur = len(y) / sr
    S = np.abs(librosa.stft(y, n_fft=2048, hop_length=hop))
    freqs = librosa.fft_frequencies(sr=sr, n_fft=2048)
    times = librosa.frames_to_time(np.arange(S.shape[1]), sr=sr, hop_length=hop)

    def band(lo, hi):
        return S[(freqs >= lo) & (freqs < hi)]

    def band_onset(B):
        return librosa.onset.onset_strength(S=librosa.power_to_db(B ** 2, ref=np.max), sr=sr, hop_length=hop)

    def level(pw, sm, floor_db=40):
        # average power over `sm` seconds, in dB with a floor so silence vs.
        # quiet doesn't look like a huge jump
        db = 10 * np.log10(np.maximum(_smooth(pw.astype(np.float64), sm, hop_t), 0) + 1e-12)
        db = np.maximum(db, np.percentile(db, 99) - floor_db)
        return _norm(db, 2, 99)

    Bb, Bm, Bh = band(25, 160), band(1500, 5000), band(6000, 11000)
    on_b, on_m, on_h = band_onset(Bb), band_onset(Bm), band_onset(Bh)
    on_all = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)

    bass_t, bass_s = _hits(on_b, sr, hop, 0.10, 0.11, times)
    snare_t, snare_s = _hits(on_m, sr, hop, 0.12, 0.10, times)
    hat_t, hat_s = _hits(on_h, sr, hop, 0.08, 0.05, times)

    pow_b, pow_h, pow_all = (Bb ** 2).sum(0), (Bh ** 2).sum(0), (S ** 2).sum(0)
    bass_lvl = level(pow_b, 0.20)       # fast, for per-frame visuals
    treb_lvl = level(pow_h, 0.15)
    bass_sm = level(pow_b, 1.6)         # slow, for song structure
    intensity = level(pow_all, 1.6)
    imp = np.zeros_like(times)
    np.add.at(imp, np.clip(np.searchsorted(times, bass_t), 0, len(times) - 1), bass_s)
    dens = _smooth(imp, 2.0, hop_t)
    dens = np.clip(dens / max(np.percentile(dens, 97), 1e-9), 0, 1)
    combo = 0.5 * bass_sm + 0.3 * dens + 0.2 * intensity

    # beat grid -----------------------------------------------------------
    tempo, bfr = librosa.beat.beat_track(onset_envelope=on_all, sr=sr, hop_length=hop)
    tempo = float(np.atleast_1d(tempo)[0])
    beats = librosa.frames_to_time(bfr, sr=sr, hop_length=hop)
    if len(beats) < 8:
        period = 60.0 / (tempo if tempo > 0 else 120.0)
        beats = np.arange(0, dur, period)
    period = float(np.median(np.diff(beats)))
    # fill holes and extend the grid to cover the whole song
    filled = [beats[0]]
    for b in beats[1:]:
        while b - filled[-1] > 1.6 * period:
            filled.append(filled[-1] + period)
        filled.append(b)
    while filled[0] - period > 0:
        filled.insert(0, filled[0] - period)
    while filled[-1] + period < dur:
        filled.append(filled[-1] + period)
    beats = np.array(filled)
    # downbeat phase = the beat phase where bass hits land most
    on_b_n = on_b / max(on_b.max(), 1e-9)
    at = lambda ts: np.interp(ts, times, on_b_n)
    phase = int(np.argmax([at(beats[p::4]).sum() for p in range(4)]))
    downbeats = beats[phase::4]

    # drops / breaks ------------------------------------------------------
    cand = []
    for t in beats:
        if t < 3 or t > dur - 3:
            continue
        m_before = (times >= t - 3) & (times < t - 0.1)
        m_after = (times >= t + 0.05) & (times < t + 3)
        before, after = combo[m_before].mean(), combo[m_after].mean()
        cand.append((t, after - before, after, before))
    drops, breaks = [], []
    for t, sc, after, before in sorted(cand, key=lambda c: -c[1]):
        if sc > 0.22 and after > 0.5 and all(abs(t - d[0]) > 8 for d in drops):
            drops.append((float(t), float(sc)))
    # bass entries: the 808 comes in fully while the rest stays similar
    bass_1s = level(pow_b, 1.0)
    bcand = []
    for t in beats:
        if 2 < t < dur - 3:
            a = bass_1s[(times >= t) & (times < t + 2)].mean()
            z = bass_1s[(times >= t - 2) & (times < t)].mean()
            bcand.append((t, a - z, a))
    for t, jump, after in sorted(bcand, key=lambda c: -c[1]):
        if jump > 0.3 and after > 0.75 and all(abs(t - d[0]) > 4 for d in drops):
            drops.append((float(t), float(jump) * 0.6))
    for t, sc, after, before in sorted(cand, key=lambda c: c[1]):
        if (sc < -0.25 and after < 0.45 and all(abs(t - d[0]) > 8 for d in breaks)
                and all(abs(t - d[0]) > 3 for d in drops)):
            breaks.append((float(t), float(sc)))
    # the slow curves blur the moment backwards.  A drop is the first big
    # bass hit after a stretch with little bass; a break is the beat after
    # which the bass disappears.
    def snap(x):
        j = int(np.argmin(np.abs(beats - x)))
        return float(beats[j]) if abs(beats[j] - x) < 0.09 else float(x)

    def refine_drop(t):
        best, bt = 0.0, t
        m = (bass_t >= t - 3 * period) & (bass_t <= t + 5 * period)
        for h, s in zip(bass_t[m], bass_s[m]):
            pre = bass_lvl[(times >= h - 1.2) & (times < h - 0.08)].mean()
            sc = s * (1 - pre)
            if sc > best + 0.05:
                best, bt = sc, h
        return snap(bt)

    def refine_break(t):
        best, bt = -9, t
        for b in beats[(beats >= t - 3 * period) & (beats <= t + 5 * period)]:
            a = bass_lvl[(times >= b + 0.05) & (times < b + 1.0)].mean()
            z = bass_lvl[(times >= b - 1.0) & (times < b - 0.05)].mean()
            if z - a > best:
                best, bt = z - a, float(b)
        return bt

    drops = sorted((refine_drop(t), sc) for t, sc in drops)
    breaks = sorted((refine_break(t), sc) for t, sc in breaks)

    # sections ------------------------------------------------------------
    mfcc = librosa.feature.mfcc(y=y, sr=sr, hop_length=hop, n_mfcc=13)
    feat = np.vstack([mfcc, bass_lvl[None] * 30, intensity[None] * 30])
    bf = np.clip(librosa.time_to_frames(beats, sr=sr, hop_length=hop), 0, feat.shape[1] - 1)
    sync = librosa.util.sync(feat, bf, aggregate=np.mean)
    sync = (sync - sync.mean(1, keepdims=True)) / (sync.std(1, keepdims=True) + 1e-9)
    k = int(np.clip(round(dur / 11), 3, 18))
    k = min(k, sync.shape[1] - 1)
    bidx = librosa.segment.agglomerative(sync, k)
    bounds = [float(beats[min(i, len(beats) - 1)]) for i in bidx if i > 0]
    bounds = [float(downbeats[np.argmin(np.abs(downbeats - b))]) for b in bounds]
    bounds += [d for d, _ in drops] + [b for b, _ in breaks]
    bounds = sorted(set(round(b, 3) for b in bounds if 1.0 < b < dur - 1.0))
    merged = []
    for b in bounds:
        is_key = any(abs(b - d) < 0.05 for d, _ in drops + breaks)
        if merged and b - merged[-1] < 8 * period:
            if is_key:
                merged[-1] = b
            continue
        merged.append(b)
    edges = [0.0] + merged + [dur]

    sections = []
    for a, b in zip(edges[:-1], edges[1:]):
        m = (times >= a) & (times < b)
        e = float(combo[m].mean()) if m.any() else 0.0
        is_drop = any(abs(a - d) < 0.05 for d, _ in drops)
        sections.append(dict(start=a, end=b, energy=round(e, 3), drop=is_drop))
    emax = max(s["energy"] for s in sections)
    for s in sections:
        e = s["energy"]
        # calm is relative to the loudest part of the song
        s["style"] = "hype" if (e > 0.6 or s["drop"]) else ("calm" if (e < 0.33 or e < 0.6 * emax) else "mid")
    # build-ups: the last bars of the section right before each drop
    # (at most 16 beats, and never the whole section)
    for d, _ in drops:
        for s in sections:
            if abs(s["end"] - d) < 0.05 and s["style"] != "hype":
                bf = max(s["start"] + 0.4 * (s["end"] - s["start"]), d - 16 * period)
                s["build_from"] = float(beats[np.argmin(np.abs(beats - bf))])
                s["build_to"] = d

    return dict(duration=dur, tempo=tempo, period=period, beats=beats, downbeats=downbeats,
                times=times, bass_lvl=bass_lvl, treb_lvl=treb_lvl, intensity=intensity, combo=combo,
                bass=(bass_t, bass_s), snare=(snare_t, snare_s), hat=(hat_t, hat_s),
                drops=drops, breaks=breaks, sections=sections)


def choose_window(an, length, full, start):
    dur = an["duration"]
    if full:
        return 0.0, dur
    length = min(length, dur)
    db = an["downbeats"]
    if start is not None:
        t0 = float(start)
    elif an["drops"]:
        main = max(an["drops"], key=lambda d: d[1])[0]
        ideal = main - 0.3 * length
        ok = db[(db >= 0) & (db <= max(0.0, dur - length))]
        t0 = float(ok[np.argmin(np.abs(ok - ideal))]) if len(ok) else 0.0
    else:
        best, t0 = -1, 0.0
        for c in db[db <= dur - length]:
            m = (an["times"] >= c) & (an["times"] < c + length)
            v = an["combo"][m].mean()
            if v > best:
                best, t0 = v, float(c)
    t0 = max(0.0, t0)
    t1 = t0 + length
    # end on a natural boundary (a section change that is not a drop), and
    # never just after a drop
    drops = [d for d, _ in an["drops"]]
    ends = [s["start"] for s in an["sections"] if not s["drop"]] + [b for b, _ in an["breaks"]]
    ends = [e for e in ends if t1 - 6 <= e <= min(dur, t1 + 4)]
    if ends:
        t1 = min(ends, key=lambda e: abs(e - t1))
    else:
        late = [d for d in drops if t1 - 5 < d < t1]
        if late:
            p = an["period"]
            after = late[0] + 16 * p          # 4 bars after the drop
            t1 = after if (after - (t0 + length) <= 7 and after <= dur) else late[0] - 0.02
        else:
            near = db[(db > t1 - 2.5) & (db < min(dur, t1 + 2.5))]
            if len(near):
                t1 = float(near[np.argmin(np.abs(near - t1))])
    return t0, min(t1, dur)


# --------------------------------------------------------------------------
# photos: grading + extended canvases
# --------------------------------------------------------------------------

def grade(img, mode):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    blue = np.exp(-((h - 122) / 20) ** 2) * np.clip((s - 50) / 70, 0, 1)
    if mode == "normal":
        s *= 1.12 + 0.35 * blue
        v *= 1.0 + 0.10 * blue
        hsv[..., 1], hsv[..., 2] = np.clip(s, 0, 255), np.clip(v, 0, 255)
        out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
        x = np.arange(256) / 255.0
        curve = np.clip(0.5 + (x - 0.5) * 1.12, 0, 1) ** 1.06
        lut = np.stack([np.clip(curve * 255 + 10 * (1 - x) ** 3, 0, 255),       # B: cool shadows
                        curve * 255,
                        np.clip(curve * 255 - 6 * (1 - x) ** 3, 0, 255)], 1).astype(np.uint8)
        return cv2.LUT(out, lut[None, :, :].reshape(1, 256, 3))
    # "bluepop": everything monochrome except the blue LEDs
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    col = img.astype(np.float32) * 1.15
    w = np.clip(blue * 1.6, 0, 1)[..., None]
    out = gray[..., None] * 0.82 * (1 - w) + col * w
    x = np.arange(256) / 255.0
    lut = (np.clip(0.5 + (x - 0.5) * 1.18, 0, 1) ** 1.12 * 255).astype(np.uint8)
    return cv2.LUT(np.clip(out, 0, 255).astype(np.uint8), lut)


class Photo:
    """Graded photo pasted into a big blurred canvas so the virtual camera can
    move/zoom out (fit mode) without ever showing empty borders."""

    PAD_X, PAD_Y = 0.25, 0.75

    def __init__(self, path, shots):
        img = cv2.imread(path, cv2.IMREAD_COLOR)
        if img is None:
            sys.exit(f"cannot read {path}")
        self.name = os.path.basename(path)
        self.h, self.w = img.shape[:2]
        self.px, self.py = int(self.w * self.PAD_X), int(self.h * self.PAD_Y)
        self.shots = shots
        self.canvas = {}
        for mode in ("normal", "bluepop"):
            g = grade(img, mode)
            full = self._extend(g)
            half = cv2.resize(full, (full.shape[1] // 2, full.shape[0] // 2), interpolation=cv2.INTER_AREA)
            self.canvas[mode] = (full, half)

    def _extend(self, g):
        cw, ch = self.w + 2 * self.px, self.h + 2 * self.py
        sc = max(cw / self.w, ch / self.h)
        small = cv2.resize(g, (max(8, int(self.w * sc / 10)), max(8, int(self.h * sc / 10))), interpolation=cv2.INTER_AREA)
        small = cv2.GaussianBlur(small, (0, 0), 6)
        bg = cv2.resize(small, (int(self.w * sc), int(self.h * sc)), interpolation=cv2.INTER_LINEAR)
        y0, x0 = (bg.shape[0] - ch) // 2, (bg.shape[1] - cw) // 2
        bg = (bg[y0:y0 + ch, x0:x0 + cw].astype(np.float32) * 0.42)
        f = 40.0
        yy = np.minimum(np.arange(self.h), self.h - 1 - np.arange(self.h)) / f
        xx = np.minimum(np.arange(self.w), self.w - 1 - np.arange(self.w)) / f
        a = np.clip(np.minimum(yy[:, None], xx[None, :]), 0, 1)[..., None]
        roi = bg[self.py:self.py + self.h, self.px:self.px + self.w]
        bg[self.py:self.py + self.h, self.px:self.px + self.w] = roi * (1 - a) + g.astype(np.float32) * a
        return np.clip(bg, 0, 255).astype(np.uint8)


def default_shots():
    return [
        dict(name="fit", tag="fit", a=[0.5, 0.5, 2.2], b=[0.5, 0.5, 1.95]),
        dict(name="pan", tag="wide", a=[0.32, 0.5, 1.0], b=[0.68, 0.5, 1.0]),
        dict(name="center", tag="close", a=[0.5, 0.55, 0.55], b=[0.5, 0.5, 0.75]),
        dict(name="left", tag="close", a=[0.3, 0.55, 0.6], b=[0.36, 0.55, 0.7]),
        dict(name="right", tag="close", a=[0.7, 0.55, 0.6], b=[0.64, 0.55, 0.7]),
    ]


# --------------------------------------------------------------------------
# edit plan
# --------------------------------------------------------------------------

STYLE = {
    #          zoom punch, shake px, rot deg, rgb px, glow, flash, vignette, grade, hat jitter
    "calm":  dict(zoom=0.035, shake=4,  rot=0.0, rgb=2,  glow=0.22, flash=0.00, vig=0.60, grade="bluepop", hj=0),
    "mid":   dict(zoom=0.070, shake=10, rot=0.4, rgb=5,  glow=0.28, flash=0.12, vig=0.45, grade="normal",  hj=2),
    "build": dict(zoom=0.060, shake=8,  rot=0.3, rgb=6,  glow=0.30, flash=0.10, vig=0.50, grade="normal",  hj=3),
    "hype":  dict(zoom=0.130, shake=22, rot=1.2, rgb=10, glow=0.32, flash=0.28, vig=0.38, grade="normal",  hj=4),
}
TAG_PREF = {
    "calm": {"fit": 3, "wide": 3, "close": 1, "detail": 0.3},
    "mid": {"fit": 1, "wide": 2, "close": 2, "detail": 1},
    "build": {"fit": 0.5, "wide": 1, "close": 2, "detail": 2},
    "hype": {"fit": 0.6, "wide": 1.5, "close": 2.5, "detail": 2},
}


class Plan:
    def __init__(self, an, t0, t1, photos, seed=7):
        self.an, self.t0, self.t1, self.photos = an, t0, t1, photos
        self.rng = np.random.default_rng(seed)
        self.period = an["period"]
        self.beats = an["beats"]
        self.drops = [d for d, _ in an["drops"] if t0 - 0.01 <= d < t1]
        self.secs = an["sections"]
        self.build_cuts()
        self.assign()

    # style lookups -------------------------------------------------------
    def section_at(self, t):
        for s in self.secs:
            if s["start"] <= t < s["end"]:
                return s
        return self.secs[-1]

    def style_at(self, t):
        s = self.section_at(t)
        if "build_from" in s and s["build_from"] <= t < s["build_to"]:
            return "build"
        return s["style"]

    def beat_pos(self, t):
        b = self.beats
        idx = np.arange(len(b), dtype=float)
        if t < b[0]:
            return (t - b[0]) / self.period
        if t > b[-1]:
            return idx[-1] + (t - b[-1]) / self.period
        return float(np.interp(t, b, idx))

    def beat_time(self, p):
        b = self.beats
        if p <= 0:
            return b[0] + p * self.period
        if p >= len(b) - 1:
            return b[-1] + (p - len(b) + 1) * self.period
        i = int(p)
        return b[i] + (p - i) * (b[i + 1] - b[i])

    def pow2(self, seconds):
        n = seconds / self.period
        return float(2 ** int(round(math.log2(max(n, 0.5)))))

    def next_drop(self, t):
        nd = [d for d in self.drops if d > t + 1e-3]
        return nd[0] if nd else None

    # cuts ----------------------------------------------------------------
    def shot_beats(self, t):
        style = self.style_at(t + 1e-3)
        if style == "calm":
            return self.pow2(3.2)
        if style == "mid":
            return self.pow2(1.7)
        if style == "build":
            d = self.next_drop(t)
            left = (d - t) / self.period if d else 99
            if left > 8:
                return self.pow2(1.6)
            if left > 4:
                return max(1.0, self.pow2(0.8))
            if left > 2:
                return 1.0
            return 0.5
        # hype: every 4th bar ends with a half-beat stutter
        p = self.beat_pos(t)
        n = self.pow2(0.85)
        bar_pos = (round(p) - self.phase_beat) % 16
        if bar_pos >= 14:
            return 0.5
        return n

    def build_cuts(self):
        an = self.an
        self.phase_beat = int(round(self.beat_pos(an["downbeats"][0]))) if len(an["downbeats"]) else 0
        keys = [s["start"] for s in self.secs] + [s["build_from"] for s in self.secs if "build_from" in s]
        hard = sorted(set([h for h in keys if self.t0 + 0.2 < h < self.t1 - 0.2] + self.drops))
        cuts = [self.t0]
        t = self.t0
        while True:
            nb = self.shot_beats(t)
            p = self.beat_pos(t)
            if nb >= 1:
                target = round(p) + nb
                if self.beat_time(target) - t < 0.5 * nb * self.period:
                    target += nb
            else:
                target = round(p * 2) / 2 + 0.5
            tn = self.beat_time(target)
            hb = [h for h in hard if t + 0.05 < h < tn + 0.12]   # also snaps a cut onto a drop just after it
            if hb:
                tn = hb[0]
            if tn >= self.t1 - 0.4 * self.period:
                break
            cuts.append(float(tn))
            t = tn
        self.cuts = cuts

    # shots + transitions -------------------------------------------------
    def assign(self):
        rng = self.rng
        n_ph = len(self.photos)
        last_used_photo = {i: -99 for i in range(n_ph)}
        last_used_shot = {}
        uses = {i: 0 for i in range(n_ph)}
        shots = []
        prev_photo = -1
        for k, start in enumerate(self.cuts):
            end = self.cuts[k + 1] if k + 1 < len(self.cuts) else self.t1
            style = self.style_at(start + 1e-3)
            # photo: least recently used, never the same twice in a row
            order = sorted(range(n_ph), key=lambda i: (last_used_photo[i], rng.random()))
            pi = next((i for i in order if i != prev_photo), order[0])
            last_used_photo[pi] = k
            prev_photo = pi
            ph = self.photos[pi]
            pref = TAG_PREF[style]
            cands = []
            uses[pi] += 1
            for si, sh in enumerate(ph.shots):
                w = pref.get(sh["tag"], 1.0)
                age = uses[pi] - last_used_shot.get((pi, si), -99)   # in uses of this photo
                w *= 0.03 if age <= 1 else (0.35 if age == 2 else 1.0)
                cands.append(w)
            cands = np.array(cands) / np.sum(cands)
            si = int(rng.choice(len(cands), p=cands))
            last_used_shot[(pi, si)] = uses[pi]
            sh = ph.shots[si]
            a, b = list(sh["a"]), list(sh["b"])
            if rng.random() < 0.4:
                a, b = b, a
            # short shots travel only part of the move
            frac = min(1.0, (end - start) / 2.5)
            b = [a[j] + (b[j] - a[j]) * frac for j in range(3)]
            prev_len = start - self.cuts[k - 1] if k > 0 else 9.0
            last = shots[-1]["trans"]["type"] if shots else None
            tr = self.pick_transition(k, start, style, min(prev_len, end - start), last)
            shots.append(dict(start=start, end=end, photo=pi, shot=sh["name"], a=a, b=b, style=style, trans=tr))
        self.shots = shots

    def hit_at(self, kind, t, win=0.07):
        ht, hs = self.an[kind]
        m = np.abs(ht - t) < win
        return float(hs[m].max()) if m.any() else 0.0

    def pick_transition(self, k, t, style, room, last=None):
        rng = self.rng
        P = self.period
        if k == 0:
            return dict(type="fadein", d=min(0.6, 1.5 * P))
        if any(abs(t - d) < 0.05 for d in self.drops):
            return dict(type="drop", d=0.35)
        prev = self.style_at(t - 1e-3)
        if style == "calm" and prev != "calm":
            return dict(type="dip", d=min(0.5, 1.2 * P))
        if style == "calm":
            return dict(type="cross", d=min(0.6, 1.5 * P))
        if prev == "calm" and style != "calm":
            return dict(type="zoom", d=min(0.3, 0.75 * P))
        # what is happening in the music right at the cut decides the transition:
        # kick -> zoom punch, snare/clap -> whip, treble without bass -> glitch
        bass, snare = self.hit_at("bass", t), self.hit_at("snare", t)
        treb = float(np.interp(t, self.an["times"], self.an["treb_lvl"]))
        w = {"cut": 0.35, "whip": 0.15 + 0.6 * snare, "zoom": 0.08 + 0.6 * bass,
             "glitch": 0.06 + 0.45 * treb * (1 - bass)}
        if style == "build":
            w["cut"] += 0.5
            w["zoom"] *= 0.3
        if style == "mid":
            w["glitch"] *= 0.3
        if last in w and last != "cut":
            w[last] *= 0.25
        names = list(w)
        ps = np.array([w[n] for n in names])
        typ = names[int(rng.choice(len(names), p=ps / ps.sum()))]
        d = {"cut": 0, "whip": min(0.2, 0.5 * P), "zoom": min(0.22, 0.55 * P), "glitch": 4 / 30}[typ]
        if d * 1.6 > room:   # shot too short for this transition
            typ, d = ("glitch", 3 / 30) if (room > 0.2 and rng.random() < 0.35) else ("cut", 0)
        return dict(type=typ, d=d, dir=float(rng.choice([-1, 1])))


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def envelope(frame_t, hit_t, hit_s, decay):
    env = np.zeros(len(frame_t))
    fps_dt = frame_t[1] - frame_t[0] if len(frame_t) > 1 else 1 / 30
    for t, s in zip(hit_t, hit_s):
        i0 = int(np.searchsorted(frame_t, t - 0.5 * fps_dt))
        i1 = int(np.searchsorted(frame_t, t + 6 * decay))
        if i0 >= len(frame_t) or i1 <= 0:
            continue
        dt = np.maximum(frame_t[i0:i1] - t, 0)
        env[i0:i1] = np.maximum(env[i0:i1], s * np.exp(-dt / decay))
    return env


def ease(p, style):
    p = min(max(p, 0.0), 1.0)
    if style == "calm":
        return p * p * (3 - 2 * p)
    return 1 - (1 - p) ** 1.6


class Renderer:
    def __init__(self, plan, W, H, fps):
        self.plan, self.W, self.H, self.fps = plan, W, H, fps
        self.k = W / 1080.0
        self.vig_cache = {}
        rng = np.random.default_rng(3)
        g = rng.normal(0, 3.5, (H + 64, W + 64)).astype(np.float32)
        self.grain_pos = cv2.merge([np.clip(g, 0, 255).astype(np.uint8)] * 3)
        self.grain_neg = cv2.merge([np.clip(-g, 0, 255).astype(np.uint8)] * 3)
        self.rng = np.random.default_rng(11)
        an = plan.an
        n = int(round((plan.t1 - plan.t0) * fps))
        self.n = n
        # sample each frame late in its display interval: hits then land on the
        # frame nearest to them, and the onset detector's ~15 ms lag is absorbed
        ft = plan.t0 + (np.arange(n) + 0.75) / fps
        self.ft = ft
        self.bass = envelope(ft, *an["bass"], 0.16)
        self.snare = envelope(ft, *an["snare"], 0.10)
        self.hat = envelope(ft, *an["hat"], 0.06)
        self.bass_lvl = np.interp(ft, an["times"], an["bass_lvl"])
        self.treb_lvl = np.interp(ft, an["times"], an["treb_lvl"])
        ph = np.random.default_rng(5).random((3, 3)) * 2 * np.pi
        self.noise = np.stack([sum(np.sin(2 * np.pi * f * ft + ph[c, j]) for j, f in enumerate((5.3, 9.7, 15.1))) / 2.2
                               for c in range(3)])

    # helpers -------------------------------------------------------------
    def vignette(self, v):
        key = round(v, 2)
        if key not in self.vig_cache:
            y, x = np.mgrid[0:self.H, 0:self.W].astype(np.float32)
            r = np.sqrt(((x - self.W / 2) / (self.W / 2)) ** 2 + ((y - self.H / 2) / (self.H / 2)) ** 2) / math.sqrt(2)
            m = np.clip(1 - v * r ** 2.2 * 1.6, 0, 1)
            self.vig_cache[key] = cv2.merge([(m * 255).astype(np.uint8)] * 3)
        return self.vig_cache[key]

    def warp(self, photo, grade, cx, cy, h, rot_deg):
        s = h / self.H
        full, half = photo.canvas[grade]
        src, f = (half, 0.5) if s > 1.4 else (full, 1.0)
        cx, cy, s = cx * f, cy * f, s * f
        th = math.radians(rot_deg)
        c, sn = math.cos(th), math.sin(th)
        A = np.array([[s * c, -s * sn], [s * sn, s * c]])
        b = np.array([cx, cy]) - A @ np.array([self.W / 2, self.H / 2])
        M = np.hstack([A, b[:, None]]).astype(np.float32)
        return cv2.warpAffine(src, M, (self.W, self.H), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                              borderMode=cv2.BORDER_REFLECT)

    def zoom_blur(self, img, amount, n=6):
        if amount < 0.03:
            return img
        out = img
        for j in range(1, n + 1):
            z = 1 + amount * 0.25 * j / n
            cw, ch = int(self.W / z), int(self.H / z)
            x0, y0 = (self.W - cw) // 2, (self.H - ch) // 2
            sc = cv2.resize(img[y0:y0 + ch, x0:x0 + cw], (self.W, self.H), interpolation=cv2.INTER_LINEAR)
            out = cv2.addWeighted(out, j / (j + 1), sc, 1 / (j + 1), 0)
        return out

    def glitch(self, img, strength, other=None):
        out = img.copy()
        H, W = self.H, self.W
        for _ in range(int(5 + 8 * strength)):
            y0 = int(self.rng.integers(0, H - 10))
            hh = int(self.rng.integers(int(8 * self.k), int(140 * self.k)))
            y1 = min(H, y0 + hh)
            sh = int(self.rng.normal(0, 90 * strength * self.k))
            srcimg = other if (other is not None and self.rng.random() < 0.5) else img
            band = np.roll(srcimg[y0:y1], sh, axis=1)
            if self.rng.random() < 0.3:
                band = band[..., [2, 1, 0]] if self.rng.random() < 0.5 else 255 - band
            out[y0:y1] = band
        return out

    def rgb_split(self, img, d):
        d = int(round(d))
        if d < 1:
            return img
        out = img.copy()
        out[:, d:, 2] = img[:, :-d, 2]
        out[:, :-d, 0] = img[:, d:, 0]
        return out

    # one shot rendered at time t ----------------------------------------
    def layer(self, sh, t, i, dx=0.0, hmul=1.0, mblur=0, zblur=0.0):
        plan = self.plan
        ph = plan.photos[sh["photo"]]
        st = STYLE[sh["style"]]
        p = ease((t - sh["start"]) / max(sh["end"] - sh["start"], 1e-3), sh["style"])
        a, b = sh["a"], sh["b"]
        cxn, cyn, hn = [a[j] + (b[j] - a[j]) * p for j in range(3)]
        h = hn * ph.h
        # build-up: slow push-in towards the drop
        sec = plan.section_at(t)
        bz = 1.0
        if "build_from" in sec and sec["build_from"] <= t < sec["build_to"]:
            bz = 1 + 0.18 * (t - sec["build_from"]) / (sec["build_to"] - sec["build_from"])
        bass = self.bass[i]
        h = h * hmul / (bz * (1 + st["zoom"] * bass))
        s = h / self.H
        shake = st["shake"] * self.k * (bass + 0.25 * self.bass_lvl[i] * (sh["style"] == "hype"))
        shake += self.drop_shake(t) * 40 * self.k
        jx = st["hj"] * self.k * self.hat[i] * (1 if (i % 2) else -1)
        ox = self.noise[0, i] * shake + jx + dx
        oy = self.noise[1, i] * shake
        rot = st["rot"] * bass * self.noise[2, i] + self.drop_shake(t) * 2.0 * self.noise[2, i]
        cx = ph.px + cxn * ph.w + ox * s
        cy = ph.py + cyn * ph.h + oy * s
        img = self.warp(ph, st["grade"], cx, cy, h, rot)
        if mblur >= 3:
            img = cv2.blur(img, (int(mblur) | 1, 1))
        if zblur > 0:
            img = self.zoom_blur(img, zblur)
        return img

    def drop_shake(self, t):
        for d in self.plan.drops:
            if 0 <= t - d < 0.6:
                return math.exp(-(t - d) / 0.18)
        return 0.0

    # full frame ----------------------------------------------------------
    def frame(self, i):
        plan, t = self.plan, self.ft[i]
        shots = plan.shots
        k = max(j for j, s in enumerate(shots) if s["start"] <= t + 1e-6)
        cur = shots[k]
        nxt = shots[k + 1] if k + 1 < len(shots) else None
        tin = cur["trans"]
        tout = nxt["trans"] if nxt else None
        img = None
        white = 0.0
        fade = 1.0
        glitch_amt = 0.0
        # outgoing half of the next shot's transition
        if tout and tout["d"] > 0 and t >= nxt["start"] - tout["d"] / 2:
            q = (t - (nxt["start"] - tout["d"] / 2)) / (tout["d"] / 2)
            typ = tout["type"]
            if typ == "whip":
                img = self.layer(cur, t, i, dx=tout["dir"] * q * q * 0.9 * self.W, mblur=q * 140 * self.k)
            elif typ == "zoom":
                img = self.layer(cur, t, i, hmul=1 - 0.45 * q * q, zblur=q)
            elif typ == "glitch":
                img = self.glitch(self.layer(cur, t, i), 0.6 + q, self.layer(nxt, t, i))
            elif typ == "cross":
                img = cv2.addWeighted(self.layer(cur, t, i), 1 - 0.5 * q, self.layer(nxt, t, i), 0.5 * q, 0)
            elif typ == "dip":
                img = self.layer(cur, t, i)
                fade = 1 - q
        # incoming half of this shot's transition
        in_win = tin["d"] if tin["type"] == "drop" else tin["d"] / 2
        if img is None and tin["d"] > 0 and t < cur["start"] + in_win and tin["type"] != "fadein":
            q = 1 - (t - cur["start"]) / (tin["d"] / 2)
            prv = shots[k - 1] if k > 0 else None
            typ = tin["type"]
            if typ == "whip":
                img = self.layer(cur, t, i, dx=-tin["dir"] * q * q * 0.9 * self.W, mblur=q * 140 * self.k)
            elif typ == "zoom":
                img = self.layer(cur, t, i, hmul=1 - 0.45 * q * q, zblur=q)
            elif typ == "glitch":
                img = self.glitch(self.layer(cur, t, i), 0.6 + q, self.layer(prv, t, i) if prv else None)
            elif typ == "cross":
                img = cv2.addWeighted(self.layer(prv, t, i), 0.5 * q, self.layer(cur, t, i), 1 - 0.5 * q, 0)
            elif typ == "dip":
                img = self.layer(cur, t, i)
                fade = 1 - q
            elif typ == "drop":
                q2 = (t - cur["start"]) / tin["d"]
                img = self.layer(cur, t, i, hmul=0.62 + 0.38 * (1 - (1 - q2) ** 3), zblur=(1 - q2) * 1.2)
                white = (1 - q2) ** 1.5
        if img is None:
            img = self.layer(cur, t, i)
        if tin["type"] == "fadein":
            fade = min(fade, (t - cur["start"]) / tin["d"])

        st = STYLE[cur["style"]]
        # random glitch hits on strong snares in hype
        if cur["style"] == "hype" and self.snare[i] > 0.85 and self.rng.random() < 0.3:
            glitch_amt = 0.5
        if glitch_amt:
            img = self.glitch(img, glitch_amt)
        # treble -> glow / bloom
        glow = st["glow"] * (0.4 + 0.6 * self.treb_lvl[i]) + 0.35 * self.hat[i]
        sw, shh = self.W // 4, self.H // 4
        small = cv2.resize(img, (sw, shh), interpolation=cv2.INTER_AREA)
        bright = cv2.GaussianBlur(cv2.subtract(small, (140, 140, 140, 0)), (0, 0), 5 * self.k + 1)
        img = cv2.addWeighted(img, 1.0, cv2.resize(bright, (self.W, self.H)), glow * 2.2, 0)
        # snares / bass -> chromatic aberration
        d = st["rgb"] * self.k * max(self.snare[i], 0.6 * self.bass[i]) + 3 * self.k * self.hat[i] * (cur["style"] != "calm")
        img = self.rgb_split(img, d)
        # bass -> brightness pump / flash
        a = st["flash"] * max(0.0, (self.bass[i] - 0.45) / 0.55) ** 1.5
        # build: strobe on the last two beats before the drop
        strobe = 1.0
        nd = plan.next_drop(t - 1e-3)
        if nd is not None and 0 < nd - t <= 2 * plan.period and cur["style"] == "build":
            hb = int((t - (nd - 2 * plan.period)) / (plan.period / 2))
            strobe = 1.3 if hb % 2 == 0 else 0.55
        alpha = (1 + 0.6 * a) * strobe
        if abs(alpha - 1) > 1e-3 or a > 0:
            img = cv2.convertScaleAbs(img, alpha=alpha, beta=a * 60)
        if white > 0:
            img = cv2.addWeighted(img, 1 - white, np.full_like(img, 255), white, 0)
        img = cv2.multiply(img, self.vignette(st["vig"]), scale=1 / 255)
        ox, oy = int(self.rng.integers(0, 64)), int(self.rng.integers(0, 64))
        img = cv2.add(img, np.ascontiguousarray(self.grain_pos[oy:oy + self.H, ox:ox + self.W]))
        img = cv2.subtract(img, np.ascontiguousarray(self.grain_neg[oy:oy + self.H, ox:ox + self.W]))
        # end fade
        tail = plan.t1 - t
        fade = min(fade, tail / 1.2) if tail < 1.2 else fade
        if fade < 1:
            img = cv2.convertScaleAbs(img, alpha=max(fade, 0.0))
        return img


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("song")
    ap.add_argument("photos", nargs="+")
    ap.add_argument("-o", "--out", default="out/edit.mp4")
    ap.add_argument("--length", type=float, default=30.0)
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--start", type=float)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--landscape", action="store_true", help="16:9 instead of 9:16")
    ap.add_argument("--shots", help="json with hand-picked camera moves per photo file name")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--frames", help="only dump these frame numbers as jpg (comma list) for checking")
    args = ap.parse_args()

    print("analysing audio ...", flush=True)
    an = analyze(args.song)
    t0, t1 = choose_window(an, args.length, args.full, args.start)
    print(f"  tempo {an['tempo']:.1f} BPM, {len(an['bass'][0])} bass hits, {len(an['snare'][0])} snares, "
          f"{len(an['hat'][0])} hi-hats")
    print("  drops:", [round(d, 2) for d, _ in an["drops"]], " breaks:", [round(b, 2) for b, _ in an["breaks"]])
    for s in an["sections"]:
        extra = f" (build-up from {s['build_from']:.1f})" if "build_from" in s else ""
        print(f"  {s['start']:7.2f}-{s['end']:7.2f}  {s['style']:5s} energy {s['energy']:.2f}{extra}")
    print(f"  clip: {t0:.2f}s -> {t1:.2f}s ({t1 - t0:.1f}s)")

    shot_map = json.load(open(args.shots)) if args.shots else {}
    photos = []
    for p in args.photos:
        key = os.path.basename(p)
        photos.append(Photo(p, shot_map.get(key, default_shots())))
    plan = Plan(an, t0, t1, photos, seed=args.seed)
    print(f"  {len(plan.shots)} shots, drops in clip: {[round(d - t0, 2) for d in plan.drops]}")

    W, H = (1920, 1080) if args.landscape else (1080, 1920)
    W, H = int(W * args.scale) // 2 * 2, int(H * args.scale) // 2 * 2
    R = Renderer(plan, W, H, args.fps)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    timeline = dict(clip=[t0, t1], tempo=an["tempo"], drops=an["drops"], breaks=an["breaks"],
                    sections=an["sections"],
                    shots=[{k: v for k, v in s.items()} | {"photo": photos[s["photo"]].name,
                                                           "start": round(s["start"] - t0, 3),
                                                           "end": round(s["end"] - t0, 3)} for s in plan.shots])
    with open(os.path.splitext(args.out)[0] + ".timeline.json", "w") as f:
        json.dump(timeline, f, indent=1, default=float)

    if args.frames:
        base = os.path.splitext(args.out)[0]
        for fi in [int(x) for x in args.frames.split(",")]:
            cv2.imwrite(f"{base}_f{fi:05d}.jpg", R.frame(min(fi, R.n - 1)), [cv2.IMWRITE_JPEG_QUALITY, 90])
        return

    L = t1 - t0
    fade_out = min(1.5, L / 4)
    cmd = ["ffmpeg", "-v", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", str(args.fps), "-i", "-",
           "-ss", f"{t0:.3f}", "-t", f"{L:.3f}", "-i", args.song,
           "-map", "0:v", "-map", "1:a",
           "-af", f"afade=t=in:st=0:d=0.03,afade=t=out:st={L - fade_out:.3f}:d={fade_out:.3f}",
           "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-maxrate", "10M", "-bufsize", "20M", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", args.out]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    step = max(1, R.n // 20)
    for i in range(R.n):
        proc.stdin.write(R.frame(i).tobytes())
        if i % step == 0:
            print(f"  rendering {100 * i // R.n:3d}%", flush=True)
    proc.stdin.close()
    if proc.wait() != 0:
        sys.exit("ffmpeg failed")
    print("done ->", args.out)


if __name__ == "__main__":
    main()
