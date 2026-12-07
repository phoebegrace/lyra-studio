"""Pro sync: word-level lyric timing for karaoke, run on the server.

Pipeline (the same method used to hand-time the MELOSCOOP videos):
  1. Decode the vocal (vocals-only stem works best), mono 16 kHz, loudness-normalised.
  2. CTC forced alignment of the supplied lyrics with NeMo conformer-large CTC
     (works for English and phonetically spelled languages such as Tagalog).
     Acoustic log-probs are computed in overlapping chunks to bound memory.
  3. Low-confidence lines are re-aligned on their own, inside the gap between
     their confidently placed neighbours.
  4. Optional cross-check with Parakeet TDT 0.6b (English): a low-confidence word
     takes Parakeet's onset when Parakeet heard the same word nearby and word
     order stays intact.
  5. Word ends come from the vocal's loudness (where the voice actually stops),
     capped by the next word; line end = when the last word stops.
  6. Lines that are still uncertain are flagged for review.

Models are downloaded on first use from the sherpa-onnx GitHub releases.
"""
from __future__ import annotations

import os
import re
import tarfile
import tempfile
import threading
import urllib.request
from pathlib import Path

import numpy as np

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
CTC_NAME = "sherpa-onnx-nemo-ctc-en-conformer-large"
PARAKEET_NAME = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
FRAME = 0.04            # CTC output frame (4x subsampling of 10 ms features)
SR = 16000
OVERLAP_FRAMES = 400    # 4 s overlap between chunks (trimmed to 2 s each side)
LOW_CONF = 0.15         # word confidence below this is "uncertain"
REVIEW_CONF = 0.08      # line mean confidence below this is flagged for review
ANCHOR_PENALTY = 400.0  # log-prob cost per frame for singing a pinned word outside its window (near-hard pin)
SILENCE_DB = -42.0      # vocal quieter than this (after normalisation) counts as silence
SILENCE_PENALTY = 6.0   # log-prob cost per frame for "singing" a letter during silence

_model_lock = threading.Lock()
_ctc = None
_parakeet = None


def model_dir() -> Path:
    base = Path(os.getenv("PROSYNC_MODEL_DIR") or os.getenv("LYRA_MODEL_DIR") or "models_cache")
    path = base / "prosync"
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_model(name: str, progress=None) -> Path:
    """Download and unpack a sherpa-onnx model release once."""
    target = model_dir() / name
    if (target / "tokens.txt").is_file():
        return target
    if progress:
        progress(f"Downloading the {name} model (first run only)…")
    with tempfile.TemporaryDirectory(dir=model_dir()) as tmp:
        archive = Path(tmp) / (name + ".tar.bz2")
        urllib.request.urlretrieve(RELEASES + name + ".tar.bz2", archive)
        with tarfile.open(archive, "r:bz2") as tar:
            members = [m for m in tar.getmembers()
                       if m.name.startswith(name + "/") and ".." not in Path(m.name).parts and (m.isfile() or m.isdir())]
            try:
                tar.extractall(tmp, members=members, filter="data")
            except TypeError:                          # Python < 3.11.4 has no filter argument
                tar.extractall(tmp, members=members)
        os.replace(Path(tmp) / name, target)
    return target


def memory_limit_bytes():
    for candidate in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(candidate).read_text().strip()
            if raw != "max":
                value = int(raw)
                if 0 < value < 2 ** 60:
                    return value
        except (ValueError, OSError):
            continue
    return None


def profile() -> dict:
    """Quality profile. 'full' (needs ~2.5 GB RAM): fp32 model, 30 s chunks, Parakeet
    cross-check. 'lite' (~0.6 GB): int8 model, 15 s chunks, no cross-check.
    PROSYNC_PROFILE=full|lite overrides the automatic choice."""
    name = os.getenv("PROSYNC_PROFILE", "auto").lower()
    if name not in ("full", "lite"):
        limit = memory_limit_bytes()
        name = "full" if limit is None or limit >= 3 * 1024 ** 3 else "lite"
    full = name == "full"
    return {"name": name, "int8": not full, "crosscheck": full, "chunk_frames": 3000 if full else 1500}


def crosscheck_enabled() -> bool:
    return profile()["crosscheck"]


# ---------------------------------------------------------------- audio
def load_audio(path: str | Path) -> np.ndarray:
    """Decode any common audio file to mono float32 at 16 kHz, RMS-normalised."""
    try:
        import soundfile as sf
        data, rate = sf.read(str(path), dtype="float32", always_2d=True)
        mono = data.mean(axis=1)
    except Exception:
        import torchaudio  # available on the server; handles m4a via ffmpeg
        wav, rate = torchaudio.load(str(path))
        mono = wav.mean(dim=0).numpy().astype(np.float32)
    if rate != SR:
        from math import gcd
        from scipy.signal import resample_poly
        g = gcd(int(rate), SR)
        mono = resample_poly(mono, SR // g, int(rate) // g).astype(np.float32)
    voiced = mono[np.abs(mono) > 1e-4]
    rms = float(np.sqrt(np.mean(voiced ** 2))) if voiced.size else 0.0
    if rms > 0:
        mono = mono * (0.1 / rms)                      # ≈ -20 dBFS average
        peak = float(np.abs(mono).max())
        if peak > 0.99:
            mono = mono * (0.99 / peak)
    return mono


def loudness_db(audio: np.ndarray, hop: int = SR // 100) -> np.ndarray:
    n = len(audio) // hop
    frames = audio[: n * hop].reshape(n, hop)
    return 20 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-9)


# ---------------------------------------------------------------- CTC model
class CTCModel:
    def __init__(self, folder: Path):
        import onnxruntime as ort
        self.vocab: dict[str, int] = {}
        for line in open(folder / "tokens.txt", encoding="utf-8"):
            sym, idx = line.rstrip("\n").rsplit(" ", 1)
            self.vocab[sym] = int(idx)
        self.blank = self.vocab["<blk>"]
        prof = profile()
        self.chunk_frames = prof["chunk_frames"]
        name = "model.int8.onnx" if prof["int8"] else "model.onnx"
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = int(os.getenv("PROSYNC_THREADS", "2"))
        opts.enable_cpu_mem_arena = False       # keep peak memory low on small servers
        opts.enable_mem_pattern = False
        self.session = ort.InferenceSession(str(folder / name), sess_options=opts)

    def tokenize(self, word: str) -> list[int]:
        s, out = "▁" + word, []
        while s:
            for size in range(len(s), 0, -1):
                if s[:size] in self.vocab:
                    out.append(self.vocab[s[:size]])
                    s = s[size:]
                    break
            else:
                s = s[1:]                              # unknown character: skip it
        return out

    def logprobs(self, audio: np.ndarray, progress=None) -> np.ndarray:
        import kaldi_native_fbank as knf
        opts = knf.FbankOptions()
        opts.frame_opts.dither = 0
        opts.frame_opts.snip_edges = False
        opts.frame_opts.samp_freq = SR
        opts.mel_opts.num_bins = 80
        fb = knf.OnlineFbank(opts)
        # An inaudible noise floor (-80 dBFS): stems often contain stretches of
        # pure digital silence, and log-mel features of exact zeros make the
        # acoustic model hallucinate letters there.
        floor = np.random.default_rng(0).normal(0, 1e-4, len(audio)).astype(np.float32)
        fb.accept_waveform(SR, ((audio + floor) * 32768).astype(np.float32))
        fb.input_finished()
        feats = np.stack([fb.get_frame(i) for i in range(fb.num_frames_ready)])
        feats = (feats - feats.mean(0, keepdims=True)) / (feats.std(0, keepdims=True) + 1e-5)
        total = feats.shape[0]
        out_frames = (total + 3) // 4
        result = None
        step = self.chunk_frames - OVERLAP_FRAMES
        start = 0
        while True:
            end = min(total, start + self.chunk_frames)
            x = feats[start:end].T[None].astype(np.float32)
            lp = self.session.run(None, {"audio_signal": x, "length": np.array([x.shape[2]], dtype=np.int64)})[0][0]
            if result is None:
                result = np.full((out_frames, lp.shape[1]), np.nan, dtype=np.float32)
            o0 = start // 4
            keep_from = 0 if start == 0 else OVERLAP_FRAMES // 8          # drop first 2 s of overlap
            keep_to = lp.shape[0] if end == total else lp.shape[0] - OVERLAP_FRAMES // 8
            seg = lp[keep_from:keep_to]
            result[o0 + keep_from:o0 + keep_from + len(seg)] = seg[: max(0, out_frames - o0 - keep_from)]
            if progress:
                progress(f"Listening to the vocal… {int(100 * end / total)}%", 5 + 45 * end / total)
            if end == total:
                break
            start += step
        # Fill any rounding gaps with the neighbouring frame.
        for i in range(out_frames):
            if np.isnan(result[i, 0]):
                result[i] = result[i - 1] if i else result[min(i + 1, out_frames - 1)]
        return result


def norm_word(word: str) -> str:
    return re.sub(r"[^a-z']", "", word.lower().replace("’", "'"))


def ctc_align(model: CTCModel, lp: np.ndarray, offset: float, lines: list[str], anchors: dict | None = None,
              optional: set | None = None):
    """Viterbi forced alignment. Returns (words, score); each word has line/i/text/start/spike_end/conf.

    anchors maps a global word index to a (lo, hi) time window in seconds: the
    word's first token may only be sung inside that window. Anchors come from a
    second recogniser and stop the alignment wandering through long passages.

    optional is a set of global word indices (ad-libs). Each contiguous run of
    optional words may be skipped as a whole, for when it is sung over the lead
    instead of after it; skipped words come back with "skipped": True."""
    words, ids, owner = [], [], []
    for li, line in enumerate(lines):
        for wi, disp in enumerate(line.split()):
            toks = model.tokenize(norm_word(disp))
            words.append((li, wi, disp, bool(toks)))
            for tid in toks:
                ids.append(tid)
                owner.append(len(words) - 1)
    if not ids:
        return [], float("-inf")
    T, K = lp.shape[0], len(ids)
    S = 2 * K + 1
    NEG = -1e30
    blank = model.blank
    # Skip arcs over optional segments: (source states, target states).
    skips = []
    if optional:
        tok_first, tok_last = {}, {}
        for k, w in enumerate(owner):
            tok_first.setdefault(w, k)
            tok_last[w] = k
        run_words = []
        for w in range(len(words) + 1):
            if w < len(words) and w in optional and w in tok_first:
                run_words.append(w)
                continue
            if run_words:
                ka, kb = tok_first[run_words[0]], tok_last[run_words[-1]]
                src = [x for x in (2 * ka - 1, 2 * ka) if x >= 0]          # last token before / blank before
                dst = [x for x in (2 * kb + 2, 2 * kb + 3) if x < S]       # blank after / first token after
                skips.append((src, dst, ka == 0, kb == K - 1))
                run_words = []
    lab = np.array([blank if s % 2 == 0 else ids[s // 2] for s in range(S)])
    skip = np.array([s % 2 == 1 and s >= 3 and ids[s // 2] != ids[s // 2 - 1] for s in range(S)])
    dp = np.full(S, NEG)
    dp[0] = lp[0, blank]
    dp[1] = lp[0, ids[0]]
    for src, dst, at_start, _ in skips:                 # a song may open with a skippable ad-lib
        if at_start:
            for d in dst:
                dp[d] = max(dp[d], lp[0, blank if d % 2 == 0 else ids[d // 2]])
    back = np.zeros((T, S), dtype=np.int32)
    neg1, neg2 = np.array([NEG]), np.array([NEG, NEG])
    a_states, a_lo, a_hi = [], [], []
    if anchors:
        first_state = {}
        for k, w in enumerate(owner):
            first_state.setdefault(w, 2 * k + 1)
        for w, (lo, hi) in anchors.items():
            if w in first_state:
                a_states.append(first_state[w])
                a_lo.append(int((lo - offset) / FRAME))
                a_hi.append(int((hi - offset) / FRAME))
    a_states, a_lo, a_hi = np.array(a_states, dtype=np.int64), np.array(a_lo), np.array(a_hi)
    if a_states.size:
        outside0 = (0 < a_lo) | (0 > a_hi)
        dp[a_states[outside0]] -= ANCHOR_PENALTY
    for t in range(1, T):
        cand = np.stack([dp, np.concatenate([neg1, dp[:-1]]), np.where(skip, np.concatenate([neg2, dp[:-2]]), NEG)])
        back[t] = cand.argmax(0)
        best = cand.max(0)
        for src, dst, _, _ in skips:
            sbest = max(src, key=lambda x: dp[x]) if src else None
            if sbest is None:
                continue
            for d in dst:
                if dp[sbest] > best[d]:
                    best[d] = dp[sbest]
                    back[t, d] = d - sbest
        dp = best + lp[t, lab]
        if a_states.size:
            dp[a_states[(t < a_lo) | (t > a_hi)]] -= ANCHOR_PENALTY
    finals = [S - 1, S - 2]
    for src, _, _, at_end in skips:                    # may end on a skippable trailing ad-lib
        if at_end:
            finals += src
    s = max(finals, key=lambda x: dp[x])
    score = float(dp[s])
    path = np.zeros(T, dtype=np.int64)
    for t in range(T - 1, -1, -1):
        path[t] = s
        s = int(s) - int(back[t, s])
    first, last, conf = {}, {}, {}
    for t, s in enumerate(path):
        if s % 2 == 1:
            w = owner[s // 2]
            first.setdefault(w, t)
            last[w] = t
            conf.setdefault(w, []).append(float(np.exp(lp[t, ids[s // 2]])))
    out = []
    prev_t = 0
    for k, (li, wi, disp, has) in enumerate(words):
        skipped = bool(optional) and k in optional and k not in first and has
        if k in first:
            st, en, c = first[k], last[k] + 1, float(np.mean(conf[k]))
        else:                                          # skipped ad-lib, or a token with no letters ("—")
            st, en, c = prev_t, prev_t + 1, 0.0
        if not skipped:
            prev_t = st
        item = {"line": li, "i": wi, "text": disp, "start": round(offset + st * FRAME, 3),
                "spike_end": round(offset + en * FRAME, 3), "conf": round(c, 3)}
        if skipped:
            item["skipped"] = True
        out.append(item)
    return out, score


# ---------------------------------------------------------------- cross-check
def parakeet_words(audio: np.ndarray, progress=None) -> list[dict]:
    global _parakeet
    import sherpa_onnx
    with _model_lock:
        if _parakeet is None:
            d = ensure_model(PARAKEET_NAME, progress)
            _parakeet = sherpa_onnx.OfflineRecognizer.from_transducer(
                encoder=str(d / "encoder.int8.onnx"), decoder=str(d / "decoder.int8.onnx"),
                joiner=str(d / "joiner.int8.onnx"), tokens=str(d / "tokens.txt"),
                model_type="nemo_transducer", num_threads=int(os.getenv("PROSYNC_THREADS", "2")))
    rec = _parakeet
    words: list[dict] = []
    dur = len(audio) / SR
    win, step = 16.0, 15.0
    s = 0.0
    while s < dur:
        e = min(dur, s + win)
        st = rec.create_stream()
        st.accept_waveform(SR, audio[int(s * SR):int(e * SR)])
        rec.decode_stream(st)
        r = st.result
        cur = None
        for tok, ts in zip(r.tokens, r.timestamps):
            t = s + ts
            if tok.startswith(" ") or cur is None:
                if t >= s + step and e < dur:
                    break                                # leave the overlap to the next window
                cur = {"w": tok.strip(), "t": round(t, 3)}
                words.append(cur)
            else:
                cur["w"] += tok
        if progress:
            progress(f"Double-checking words… {int(100 * e / dur)}%", 52 + 33 * e / dur)
        s += step
    return words


def find_anchors(lines: list[str], heard: list[dict], window: float = 0.4) -> dict:
    """Pin lyric words that the second recogniser heard in runs of 2+ matching words."""
    from difflib import SequenceMatcher
    lyric = [norm_word(w) for line in lines for w in line.split()]
    said = [norm_word(h["w"]) for h in heard]
    anchors = {}
    for block in SequenceMatcher(None, lyric, said, autojunk=False).get_matching_blocks():
        if block.size < 2:
            continue
        for k in range(block.size):
            t = heard[block.b + k]["t"]
            anchors[block.a + k] = (t - window, t + window)
    return anchors


def split_adlibs(line: str):
    """Return (lead_indices, adlib_indices) for the words of a lyric line.
    Words inside (parentheses) are ad-libs / background vocals, often sung over
    the lead, so they are timed separately. A line that is only an ad-lib is
    treated as a lead line (nothing is sung over it)."""
    lead, side, depth = [], [], 0
    for i, token in enumerate(line.split()):
        opens, closes = token.count("("), token.count(")")
        (side if depth > 0 or opens > 0 else lead).append(i)
        depth = max(0, depth + opens - closes)
    if not lead:
        return side, []
    return lead, side


# ---------------------------------------------------------------- pipeline
def parse_lyrics(text: str) -> list[str]:
    out = []
    for row in str(text).replace("\r", "").split("\n"):
        row = re.sub(r"^\s*(\[\d{1,3}:\d{2}(?:\.\d{1,3})?\]\s*)+", "", row).strip()
        if row and re.search(r"[A-Za-z0-9À-ÿ]", row):
            out.append(re.sub(r"\s+", " ", row))
    return out


def run(audio_path: str | Path, lyrics_text: str, progress=None) -> dict:
    global _ctc
    lines = parse_lyrics(lyrics_text)
    if not lines:
        raise ValueError("No lyric lines found. Paste one sung phrase per line.")
    if progress:
        progress("Decoding the vocal…", 2)
    audio = load_audio(audio_path)
    duration = len(audio) / SR
    if duration > 600:
        raise ValueError("Songs over 10 minutes are not supported.")
    with _model_lock:
        if _ctc is None:
            _ctc = CTCModel(ensure_model(CTC_NAME, progress))
    model = _ctc
    lp = model.logprobs(audio, progress)
    split = [split_adlibs(line) for line in lines]
    lead_lines = [" ".join(line.split()[i] for i in lead) for line, (lead, _) in zip(lines, split)]
    heard: list[dict] = []
    anchors: dict = {}
    adlib_anchors: dict = {}
    if crosscheck_enabled():
        try:
            heard = parakeet_words(audio, progress)
            anchors = find_anchors(lines, heard)      # full lyrics, in singing order
        except Exception:
            heard, anchors, adlib_anchors = [], {}, {}
    if progress:
        progress("Aligning every word to the singing…", 86)
    # Discourage placing letters where the vocal is silent (quiet intros/outros).
    db40 = loudness_db(audio, hop=int(SR * FRAME))
    lp_guided = lp.copy()
    silent = np.zeros(lp.shape[0], dtype=bool)
    silent[: min(len(db40), lp.shape[0])] = db40[: lp.shape[0]] < SILENCE_DB
    letters = np.ones(lp.shape[1], dtype=bool)
    letters[model.blank] = False
    lp_guided[np.ix_(silent, letters)] -= SILENCE_PENALTY
    quiet = np.zeros(lp.shape[0], dtype=bool)
    quiet[: min(len(db40), lp.shape[0])] = db40[: lp.shape[0]] < -50     # near silence: very unlikely sung
    lp_guided[np.ix_(quiet, letters)] -= 400.0            # >30 dB below the singing: not sung
    dead = np.zeros(lp.shape[0], dtype=bool)
    dead[: min(len(db40), lp.shape[0])] = db40[: lp.shape[0]] < -70     # digital silence: never sung
    lp_guided[np.ix_(dead, letters)] -= 40.0
    flat = [(li, wi) for li, line in enumerate(lines) for wi in range(len(line.split()))]
    optional = {k for k, (li, wi) in enumerate(flat) if wi in split[li][1]}
    words, _ = ctc_align(model, lp_guided, 0.0, lines, anchors, optional)
    adlib_anchors: dict = {}
    for k, window in anchors.items():                 # pins on ad-libs guide their own re-timing
        li, wi = flat[k]
        if wi in split[li][1]:
            adlib_anchors.setdefault(li, {})[split[li][1].index(wi)] = window

    by_line: dict[int, list[dict]] = {}
    for w in words:
        if w["i"] in split[w["line"]][1]:
            w["adlib"] = True
        by_line.setdefault(w["line"], []).append(w)

    # Re-align weak lines on their own, between confident neighbours.
    def mean_conf(li):
        ws = [w for w in by_line.get(li, []) if not w.get("adlib")]
        return float(np.mean([w["conf"] for w in ws])) if ws else 0.0
    for li in range(len(lines)):
        if mean_conf(li) >= REVIEW_CONF:
            continue
        prev_lead = [w for w in by_line.get(li - 1, []) if not w.get("adlib")]
        next_lead = [w for w in by_line.get(li + 1, []) if not w.get("adlib")]
        lo = prev_lead[-1]["spike_end"] if prev_lead else 0.0
        hi = next_lead[0]["start"] if next_lead else duration
        if hi - lo < 0.4:
            continue
        a, b = int(lo / FRAME), int(hi / FRAME)
        local, _ = ctc_align(model, lp[a:b], a * FRAME, [lead_lines[li]])
        if local and np.mean([w["conf"] for w in local]) > mean_conf(li):
            for w in local:
                w["line"] = li
                w["i"] = split[li][0][w["i"]]
            by_line[li] = local + [w for w in by_line[li] if w.get("adlib")]

    # Cross-check low-confidence words with a second model.
    corrected = 0
    if heard:
        for li, ws_all in by_line.items():
            ws = sorted([w for w in ws_all if not w.get("adlib")], key=lambda w: w["i"])
            for j, w in enumerate(ws):
                if w["conf"] >= LOW_CONF:
                    continue
                key = norm_word(w["text"])
                cands = [p for p in heard if norm_word(p["w"]) == key and abs(p["t"] - w["start"]) < 0.6]
                if not cands:
                    continue
                t = min(cands, key=lambda p: abs(p["t"] - w["start"]))["t"]
                lo = ws[j - 1]["start"] if j else -1.0
                hi = ws[j + 1]["start"] if j + 1 < len(ws) else 1e9
                if lo < t < hi:
                    w["start"] = round(t, 3)
                    w["conf"] = max(w["conf"], LOW_CONF)
                    corrected += 1

    # Ad-libs the aligner skipped were sung over the lead: time them on their own,
    # inside the window from the line's first lead word to just after the next line starts.
    for li, (lead, side) in enumerate(split):
        skipped = [w for w in by_line[li] if w.get("adlib") and w.get("skipped")]
        if not skipped:
            continue
        lead_ws = [w for w in by_line[li] if not w.get("adlib")]
        next_lead = [w for w in by_line.get(li + 1, []) if not w.get("adlib")]
        lo = lead_ws[0]["start"] if lead_ws else 0.0
        hi = next_lead[0]["start"] + 1.5 if next_lead else min(duration, lo + 12)
        a, b = int(lo / FRAME), max(int(lo / FRAME) + 2, int(hi / FRAME))
        text = " ".join(lines[li].split()[i] for i in side)
        local, _ = ctc_align(model, lp_guided[a:b], a * FRAME, [text], adlib_anchors.get(li))
        for w in local:
            w["line"], w["i"], w["adlib"] = li, side[w["i"]], True
        by_line[li] = lead_ws + local

    if progress:
        progress("Measuring where each word ends…", 90)
    db = loudness_db(audio)
    def voice_off(t0: float, limit: float) -> float:
        i, stop = int(t0 * 100), int(limit * 100)
        while i < stop:
            if db[i:i + 12].max() < -34:
                return i / 100
            i += 1
        return limit

    out_lines, review = [], []
    for li in range(len(lines)):
        display = lines[li].split()
        nxt_line = (min(w["start"] for w in by_line[li + 1] if not w.get("adlib"))
                    if li + 1 < len(lines) else duration)
        timed = {}
        for group in (False, True):                     # lead words, then ad-libs
            ws = sorted([w for w in by_line[li] if bool(w.get("adlib")) == group], key=lambda w: w["i"])
            if not ws:
                continue
            for a, b in zip(ws, ws[1:]):                # keep word order strictly increasing
                if b["start"] <= a["start"]:
                    b["start"] = round(a["start"] + 0.05, 3)
            nxt = nxt_line if not group else max(nxt_line, ws[-1]["start"] + 0.3) + 1.5
            nxt = min(nxt, ws[-1]["start"] + 6.0)
            for j, w in enumerate(ws):
                limit = ws[j + 1]["start"] if j + 1 < len(ws) else nxt - 0.05
                end = max(w["start"] + 0.12, voice_off(w["start"] + 0.15, max(limit, w["start"] + 0.2)))
                if j + 1 < len(ws):
                    end = min(end, ws[j + 1]["start"])
                timed[w["i"]] = {"text": display[w["i"]], "start": round(w["start"], 2),
                                 "end": round(end, 2), "conf": round(w["conf"], 2)}
        items = [timed[i] for i in range(len(display))]
        ws = sorted([w for w in by_line[li] if not w.get("adlib")], key=lambda w: w["i"])
        # A long silence inside one line usually means a word was parked in the
        # wrong phrase: flag it for review.
        gap_split = any(b["start"] - a["start"] > 1.0 and voice_off(a["start"] + 0.15, b["start"]) < b["start"] - 0.6
                    for a, b in zip(ws, ws[1:]))
        flagged = float(np.mean([w["conf"] for w in ws])) < REVIEW_CONF or gap_split
        if flagged:
            review.append(li)
        out_lines.append({"t": min(w["start"] for w in items), "end": max(w["end"] for w in items),
                          "text": lines[li], "words": items, "review": flagged})
    for a, b in zip(out_lines, out_lines[1:]):           # lines strictly in order
        if b["t"] <= a["t"]:
            b["t"] = round(a["t"] + 0.05, 2)
            first = min(b["words"], key=lambda w: w["start"])
            first["start"] = max(first["start"], b["t"])
    if progress:
        progress("Done", 100)
    return {"lines": out_lines, "review": review, "uncertain": len(review),
            "anchored_words": len(anchors), "crosschecked_words": corrected, "duration": round(duration, 2),
            "profile": profile()["name"]}
