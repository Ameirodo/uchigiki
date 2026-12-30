"""The recogniser: Haas-ja v1.5 in 4 bits. Importing this file loads, downloads and opens nothing."""
# load_small is adapted from packing.py, and Decoded follows haas.py. Both are from "Haas-ja v1.5 Ternary & 4bit",
# Copyright 2026 Studio Yebisu, Apache License 2.0. Changed for Uchigiki, see NOTICE.
import hashlib
import json
import math
import os
import re
import struct
import sys
from contextlib import nullcontext
from types import ModuleType
from functools import lru_cache

# Both are read when numpy and torch are loaded, which is later.
# The threads of the model wait 5 ms for more work, not 200 ms: they kept 7 cores busy with waiting.
os.environ.setdefault("KMP_BLOCKTIME", "5")
# numpy only resamples here. For 20 threads they would reserve 1.2 GB.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

MODEL = "haas-ja-q4.safetensors"
MODEL_SHA = "559901173f1b651fea2d6c776d3eef2b1b69a857b7a31cb7043a38c05c62443f"
# The files of the recogniser as they were published. They are not changed.
SOURCES = {"haas": "dbb4a06104f0c1789639f15254cb89ee5fb2dd3f3021500aef6e5d13754ad3c2",
           "packing": "858b44c081057354615eeabc9e32fe0e5f3bd1425d0da3924c1bca89ab233f44"}


class Damaged(Exception):
    """A file is not the one that was published."""


def checked_model(path):
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != MODEL_SHA:
            raise Damaged(path.name)
    return path


class Packed:
    """A matrix of the encoder that stays in 8 bits. The pinned code hands it on to linear() below."""
    def __init__(self, weight):
        import torch
        self.scale = weight.abs().amax(1).clamp_min(1e-9) / 127
        self.zero = torch.zeros(len(self.scale), dtype=torch.int64)
        self.matrix = torch.ops.onednn.qlinear_prepack((weight / self.scale[:, None]).round_().to(torch.int8), None)

    def flatten(self, _):
        return self

    def times(self, x):
        import torch
        # Every moment of the speech has a scale of its own, and goes in twice: rounded to 8 bits,
        # and what the rounding left over. With 8 bits alone a few more words are misheard.
        size = x.abs().amax(-1, keepdim=True).clamp_min(1e-9)
        fine = x / size * 127
        coarse = fine.round()
        both = torch.cat((coarse, ((fine - coarse) * 254).round_())).add_(128).to(torch.uint8)
        high, low = torch.ops.onednn.qlinear_pointwise(
            both, 1 / 127, 128, self.matrix, self.scale, self.zero, None,
            1.0, 0, torch.float32, "none", [], "").chunk(2)
        return high.add_(low, alpha=1 / 254).mul_(size)


class Functional:
    """torch.nn.functional for the pinned code, which can multiply with a Packed matrix as well."""
    def __init__(self, real):
        self.real = real

    def __getattr__(self, name):
        return getattr(self.real, name)

    def linear(self, x, weight, bias=None):
        if not isinstance(weight, Packed):
            return self.real.linear(x, weight, bias)
        if bias is not None:
            raise ValueError("The large matrices of Haas 1.5 have no bias.")
        return weight.times(x)


def load_small(haas, packing, path):
    """Haas 1.5 with the 264 large matrices in 8 bits: a quarter of the memory of 32 bits, and faster."""
    import torch
    from safetensors import safe_open
    haas.F = Functional(haas.F)
    major, state, packed = set(packing.MAJOR), {}, {}
    with safe_open(str(path), framework="pt", device="cpu") as f:
        meta = f.metadata()
        if meta.get("format") != packing.FORMAT:
            raise Damaged(path.name)
        specs = json.loads(meta["spec"])
        vocab = f.get_tensor("vocab").numpy().tobytes()
        for key in f.keys():
            if key.endswith("_scale") or key == "vocab":
                continue
            item = f.get_tensor(key)
            if key in specs:
                kind, width, shape = specs[key]
                scale = f.get_tensor(key + "_scale").float()
                code = packing.expand(item, kind, scale.numel() * width)
                item = (code.reshape(-1, width) * scale[:, None]).reshape(shape)
            if key in major:
                packed[key] = Packed(item.flatten(1))
            else:
                # A copy: a part of the file would keep all of it in memory.
                state[key] = item.float().clone()
    if len(packed) != len(major):
        raise Damaged(path.name)
    model = haas.Haas(state, vocab)
    for i, block in enumerate(model.blocks):
        prefix = f"encoder.layers.{i}."
        block.update({k[len(prefix):]: v for k, v in packed.items() if k.startswith(prefix)})
    return model


def fields(data):
    """The numbered fields of a protocol buffer: numbers, or bytes"""
    at = 0

    def number():
        nonlocal at
        value = shift = 0
        while True:
            byte = data[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value
    while at < len(data):
        key = number()
        size = {0: None, 1: 8, 5: 4}[key & 7] if key & 7 != 2 else number()
        if size is None:
            yield key >> 3, number()
        else:
            yield key >> 3, data[at:at+size]
            at += size


class Letters:
    """The tokens of the recogniser as text, and text as tokens. It does what the library sentencepiece does with the
    table of this model (BPE, single bytes for what is not in it). That library is not needed otherwise, and on some
    computers Windows does not let it in."""
    BLANK, UNKNOWN = "▁", " ⁇ "

    def __init__(self, model_proto):
        self.pieces, self.score, self.kind, self.charsmap = [], {}, [], b""
        for field, value in fields(model_proto):
            if field == 1:
                piece = dict(fields(value))
                self.pieces.append(piece[1].decode("utf-8"))
                self.kind.append(piece.get(3, 1))           # 1: text, 2: unknown, 3: control, 6: a byte
                if self.kind[-1] == 1:
                    self.score[self.pieces[-1]] = struct.unpack("<f", piece[2])[0] if 2 in piece else 0.0
            elif field == 2:
                made = dict(fields(value))
                if made.get(3) != 2 or not made.get(35) or made.get(24):
                    raise ValueError("another kind of table")
            elif field == 3:
                rules = dict(fields(value))
                if rules.get(3, 1) != 1 or rules.get(4, 1) != 0 or rules.get(5, 1) != 1:
                    raise ValueError("another kind of table")
                self.charsmap = rules.get(2, b"")
        if set(self.kind) - {1, 2, 3, 6}:
            raise ValueError("another kind of table")
        self.number = {piece: i for i, piece in enumerate(self.pieces)}

    def get_piece_size(self):
        return len(self.pieces)

    def id_to_piece(self, number):
        return self.pieces[number]

    def decode_pieces(self, pieces):
        out, run, begins = [], bytearray(), True

        def bytes_end():
            at = 0
            while at < len(run):
                for size in (1, 2, 3, 4):
                    try:
                        out.append(run[at:at+size].decode("utf-8"))
                        break
                    except UnicodeDecodeError:
                        pass
                else:
                    out.append("\ufffd")
                    size = 1
                at += size
            run.clear()
        for piece in pieces:
            kind = self.kind[self.number[piece]]
            if kind == 6:
                run.append(int(piece[3:5], 16))
                begins = False
                continue
            bytes_end()
            if kind == 3:
                continue
            if begins and piece.startswith(self.BLANK):
                piece = piece[1:]
            begins = False
            out.append(self.UNKNOWN if kind == 2 else piece.replace(self.BLANK, " "))
        bytes_end()
        return "".join(out)

    def plain(self, text):
        """Every letter in the form that the table knows: ａ -> a, ｶﾞ -> ガ. The rules are a double array and the texts behind it."""
        data, rules = text.encode("utf-8"), self.charsmap
        if not rules:
            return text
        size = struct.unpack_from("<I", rules)[0]
        units, texts = memoryview(rules)[4:4+size].cast("I"), rules[4+size:]
        out, at = bytearray(), 0
        while at < len(data):
            node, unit, found = 0, units[0], None
            node ^= (unit >> 10) << ((unit & 512) >> 6)
            for end in range(at, len(data)):
                node ^= data[end]
                if node >= len(units):
                    break
                unit = units[node]
                if unit & 0x800000ff != data[end]:
                    break
                node ^= (unit >> 10) << ((unit & 512) >> 6)
                if unit & 256:
                    found = end+1, units[node] & 0x7fffffff
            if found:
                out += texts[found[1]:texts.index(0, found[1])]
                at = found[0]
            else:
                size = 1 if data[at] < 128 else 2 if data[at] < 0xe0 else 3 if data[at] < 0xf0 else 4
                out += data[at:at+size]
                at += size
        return out.decode("utf-8")

    def encode(self, text):
        parts = list(self.BLANK+self.plain(text).replace(" ", self.BLANK)) if text else []
        while True:
            # The pair that is the best word of the table, the first one of several
            best = max(((self.score[a+b], -i) for i, (a, b) in enumerate(zip(parts, parts[1:])) if a+b in self.score), default=None)
            if best is None:
                break
            parts[-best[1]:2-best[1]] = ["".join(parts[-best[1]:2-best[1]])]
        return [i for part in parts for i in ([self.number[part]] if part in self.score else [self.number[f"<0x{b:02X}>"] for b in part.encode("utf-8")])]


def load_engine(folder, path):
    """folder: with the files of the recogniser. path: the model"""
    # Load only pinned source bytes, without adding an engine directory to sys.path
    # or accepting a pre-existing packing module / stale bytecode.
    checked_model(path)
    sources = {}
    for name, digest in SOURCES.items():
        src = folder / (name + ".py")
        data = src.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise Damaged(src.name)
        sources[name] = compile(data, str(src), "exec")
    import torch
    torch.set_num_threads(min(os.cpu_count() or 4, 6))
    # For this thread, which does all the work: numbers next to nothing count as 0. The results are the same,
    # and it takes less time to tell whose voice it is.
    torch.set_flush_denormal(True)
    if any(name in sys.modules for name in (*sources, "fetch_data")):
        raise RuntimeError("another recogniser is loaded")
    before = {name: sys.modules.get(name) for name in ("soundfile", "sentencepiece")}
    try:
        # packing.py takes two names out of the program that downloads the training data, only for making a model.
        # That program is not part of this one.
        unused = sys.modules["fetch_data"] = ModuleType("fetch_data")
        unused.MODEL_REPO = unused.MODEL_REV = ""
        # haas.py reads files with this library. Here the sound comes from the microphone, and it is not installed.
        sys.modules["soundfile"] = ModuleType("soundfile")
        sys.modules["sentencepiece"] = ModuleType("sentencepiece")
        sys.modules["sentencepiece"].SentencePieceProcessor = Letters
        for name, code in sources.items():
            module = sys.modules[name] = ModuleType(name)
            module.__file__ = str(folder / (name + ".py"))
            exec(code, module.__dict__)
        haas = sys.modules["haas"]
        if torch.backends.mkldnn.is_available():
            model = load_small(haas, sys.modules["packing"], path)
        else:
            model = haas.Haas.load(str(path), device="cpu", dtype=haas.inference_dtype("cpu"))
        return model, haas.segments
    finally:
        for name in (*sources, "fetch_data", *before):
            sys.modules.pop(name, None)
        sys.modules.update({name: module for name, module in before.items() if module is not None})

# ---- registered words in the sound ----
# The recogniser writes what is likely: 枚 for 舞, ルース for ルイス. For every place of a sentence
# this tells how much less likely a registered word would have been there. What is done with that is
# decided in uchigiki.py, with the text around the place.

BLANK = 3072            # as in haas.py of 1.5. Behind it come the scores of the 5 steps: 0 to 4 frames.
WIDTH = 64              # frames of 80 ms that one word can take
FLOOR = -12.0           # less likely than this is not told
PAUSE = 5               # a word may begin so many frames before the token that was written there
MARGIN = 14.0           # a beginning that is less likely than this is not followed
ROWS = 48               # beginnings that are followed at once. Each needs 0.2 MB
LETTERS = dict(zip("abcdefghijklmnopqrstuvwxyz", (
    "エー ビー シー ディー イー エフ ジー エイチ アイ ジェー ケー エル エム エヌ オー ピー キュー アール エス "
    "ティー ユー ブイ ダブリュー エックス ワイ ゼット").split()))
_SAID = {said: letter for letter, said in LETTERS.items()}
_SPELLED = "(?:" + "|".join(sorted(_SAID, key=len, reverse=True)) + ")"


def katakana(text):
    return "".join(chr(ord(c)+96) if "ぁ" <= c <= "ゖ" else c for c in text)


def hiragana(text):
    return "".join(chr(ord(c)-96) if "ァ" <= c <= "ヶ" else c for c in text)


def abbreviated(kana):
    """チャットジーピーティー: チャットgpt. Two or more names of letters, a single one may be a word."""
    return re.sub(_SPELLED+"{2,}", lambda m: "".join(_SAID[x] for x in re.findall(_SPELLED, m[0])), kana)


FRAME = 0.08        # seconds, one step of the recogniser


class Heard(str):
    """A text with what was found in its sound: hits = [(gain, number of the word, begin, end), ...]
    span: the seconds where its first word begins and its last one ends. None: there is no word in it
    sure: False when one voice is to be heard, and this was too short to compare
    only_ok: it is not of that voice. Only an OK is looked at once more"""
    def __new__(cls, text, hits=(), failed=False, span=None, sure=True, only_ok=False):
        value = super().__new__(cls, text)
        value.hits = list(hits)
        value.failed = failed
        value.span = span
        value.sure, value.only_ok = sure, only_ok
        return value


class Tree:
    """The ways to write the registered words, as tokens of the recogniser. Equal beginnings are one branch."""
    def __init__(self, model, words):
        self.next, self.ends = [{}, {}], [[], []]
        number = {piece: i for i, piece in enumerate(model.pieces)}
        for word, spellings in enumerate(words):
            for spelling in dict.fromkeys(spellings):
                if len(spelling) > 100:             # a whole letter that a word stands for. Nobody says it in 5 seconds.
                    continue
                ids = list(model.tokenizer.encode(spelling))
                if not ids or any(model.pieces[i].startswith("<0x") for i in ids):
                    continue
                # Branch 1 is for the beginning of a text, where a token carries the mark of a blank.
                self.add(1, ids, word)
                first = model.pieces[ids[0]]
                if first == "▁":
                    ids = ids[1:]
                elif first.startswith("▁"):
                    if first[1:] not in number:
                        continue
                    ids[0] = number[first[1:]]
                if ids:
                    self.add(0, ids, word)

    def add(self, node, ids, word):
        for i in ids:
            if i not in self.next[node]:
                self.next.append({})
                self.ends.append([])
                self.next[node][i] = len(self.next)-1
            node = self.next[node][i]
        if word not in self.ends[node]:
            self.ends[node].append(word)


@lru_cache(maxsize=1)
def tree_of(model, words):
    return Tree(model, words)


class Decoded:
    """The same tokens as Haas.decode, with the likelihood of every step."""
    def __init__(self, model, sound):
        import torch
        size = len(sound)
        guess, memory = model.predict(torch.tensor([BLANK]))
        t = count = 0
        total = 0.0
        self.ids, self.at, self.step, self.score = [], [], [], []   # of every token: number, frame, step, likelihood
        self.frames, self.totals = [], []       # of every step: the frame, the likelihood up to it
        self.guesses, self.memories, self.begin = [guess], [memory], [0]    # what follows the first n tokens
        while t < size:
            scores = model.joint(sound[t][None], guess)[0]
            token, move = int(scores[:BLANK+1].argmax()), int(scores[BLANK+1:].argmax())
            spoken = token != BLANK
            count += spoken
            if not (spoken and count < 10):
                move = max(move, 1)
            likely = float(scores[:BLANK+1].log_softmax(-1)[token])
            self.frames.append(t)
            self.totals.append(total)
            if spoken:
                self.ids.append(token)
                self.at.append(t)
                self.step.append(len(self.frames)-1)
                self.score.append(likely)
                self.after = t+move             # the frame where the last token is over
                guess, memory = model.predict(torch.tensor([token]), memory)
                self.guesses.append(guess)
                self.memories.append(memory)
                self.begin.append(len(self.frames))
            if move:
                count = 0
            total += likely + float(scores[BLANK+1:].log_softmax(-1)[move])
            t += move
        self.frames.append(t)
        self.totals.append(total)


def spot(model, sound, heard, tree):
    """[(gain, word, first token, token behind)]: how much likelier the word is than what was written there.

    The words are followed from every token of the text, token by token down the tree. paths holds the
    best likelihood to be at a frame, counted from the frame where that token of the text began.
    """
    import numpy as np
    import torch
    size, count = len(sound), len(heard.ids)
    if not count:
        return []
    frames, totals = np.array(heard.frames), np.array(heard.totals)
    # What the written text had reached at a frame.
    reached = totals[np.minimum(np.searchsorted(frames, np.arange(size+WIDTH)), len(frames)-1)]
    # After a pause the search begins shortly before the written token, not where the token before it was over.
    begin = np.array([max(first, step-int((frames[first:step] >= at-PAUSE).sum()))
                      for first, step, at in zip(heard.begin, heard.step, heard.at)])
    base, before = frames[begin], totals[begin]
    found, steps = {}, np.arange(WIDTH)
    # The last one first, so that what a longer beginning needs is soon free again.
    work = [(range(a, min(a+ROWS, count)), None, None, None, None) for a in range(0, count, ROWS)]
    while work:
        start, node, paths, tokens, source = work.pop()
        if node is None:
            guess = torch.cat([heard.guesses[i] for i in start])
            memory = [tuple(torch.cat([heard.memories[i][layer][part] for i in start]) for part in (0, 1)) for layer in (0, 1)]
            start = np.array(start)
            node = (start == 0).astype(int)
            paths = np.full((len(start), WIDTH+8), -np.inf)
            paths[:, 0] = 0.0
            wait = PAUSE+2
        else:
            rows, memory = source
            guess, memory = model.predict(tokens, [(a[rows], b[rows]) for a, b in memory])
            source = rows = None
            wait = 5
        alive = np.isfinite(paths[:, :WIDTH])
        low = alive.argmax(1)
        high = np.minimum(np.minimum(WIDTH-1-alive[:, ::-1].argmax(1)+wait, WIDTH-1), size-1-base[start])
        row, x = np.nonzero((steps >= low[:, None]) & (steps <= high[:, None]))
        if not len(row):
            continue
        scores = model.joint(sound[torch.from_numpy(base[start[row]]+x)], guess[torch.from_numpy(row)])
        token, move = scores[:, :BLANK+1].log_softmax(-1).numpy(), scores[:, BLANK+1:].log_softmax(-1).numpy()
        cell = np.full((len(start), WIDTH), -1)
        cell[row, x] = np.arange(len(row))
        span = range(int(low.min()), int(high.max())+1)
        for i in span:                          # nothing is said for some frames
            r = np.flatnonzero((cell[:, i] >= 0) & np.isfinite(paths[:, i]))
            k = cell[r, i]
            for d in range(1, move.shape[1]):
                paths[r, i+d] = np.maximum(paths[r, i+d], paths[r, i]+token[k, BLANK]+move[k, d])
        gain = np.full((len(start), WIDTH), -np.inf)
        gain[row, x] = paths[row, x]-(reached[base[start[row]]+x]-before[start[row]])
        for r in np.flatnonzero([bool(tree.ends[n]) for n in node]):        # a word ends here
            first, best = start[r], (-np.inf, 0)
            for j in range(first+1, count):     # and the text goes on as it was written
                i = heard.at[j]-base[first]
                if i > high[r]:
                    break
                if i >= low[r] and np.isfinite(paths[r, i]):
                    value = paths[r, i]+token[cell[r, i], heard.ids[j]]-(totals[heard.step[j]]-before[first]+heard.score[j])
                    best = max(best, (value, j))
            last = heard.after-base[first]
            if last <= high[r]:                 # or is over
                rest = gain[r, max(last, low[r]):high[r]+1]
                if len(rest):
                    best = max(best, (rest.max(), count))
            if best[0] > FLOOR:
                for word in tree.ends[node[r]]:
                    if best[0] > found.get((word, first), (-np.inf, 0))[0]:
                        found[word, first] = best
        branches = [(r, t, n) for r in range(len(start)) for t, n in tree.next[node[r]].items()]
        if not branches:
            continue
        r, t, n = map(np.array, zip(*branches))
        longer = np.full((len(r), WIDTH+8), -np.inf)
        for i in span:                          # the next token is said at this frame
            k = cell[r, i]
            use = np.flatnonzero((k >= 0) & np.isfinite(paths[r, i]) & (gain[r, i] > -MARGIN))
            if len(use):
                value = paths[r[use], i]+token[k[use], t[use]]
                for d in range(move.shape[1]):
                    longer[use, i+d] = np.maximum(longer[use, i+d], value+move[k[use], d])
        behind = longer[:, :WIDTH]-(reached[np.minimum(base[start[r]][:, None]+steps, size+WIDTH-1)]-before[start[r]][:, None])
        longer[:, WIDTH:] = -np.inf
        longer[:, :WIDTH][behind <= -MARGIN] = -np.inf
        keep = np.flatnonzero(behind.max(1) > -MARGIN)
        for a in range(0, len(keep), ROWS):
            k = keep[a:a+ROWS]
            work.append((start[r[k]], n[k], longer[k], torch.from_numpy(t[k]), (torch.from_numpy(r[k]), memory)))
    return sorted(((float(g), word, int(i), j) for (word, i), (g, j) in found.items()), reverse=True)


def heard_with(model, wave, words=(), speaker=None):
    """As transcribe, with the time of the words. The registered ones are looked for in the sound."""
    sound, lengths = model.frontend([wave])
    sound = model.encode(sound, lengths, speaker=speaker)[0][0, :int(lengths[0])]
    heard = Decoded(model, sound)
    text = model.detokenize(heard.ids)
    # A full stop may come long after the last word.
    said = [frame for token, frame in zip(heard.ids, heard.at) if model.pieces[token].strip("▁、。，．,.!?！？…")]
    span = (said[0]*FRAME, (said[-1]+1)*FRAME) if said else None
    if not words:
        return Heard(text, span=span)
    # Where the tokens begin in the text. A token may be a part of one character: None.
    parts = [model.detokenize(heard.ids[:i]) for i in range(len(heard.ids)+1)]
    at = [len(part) if text.startswith(part) else None for part in parts]
    hits = spot(model, sound, heard, tree_of(model, words))
    return Heard(text, [(gain, word, at[a], at[b]) for gain, word, a, b in hits if None not in (at[a], at[b])], span=span)


def to_16000(audio, rate):
    """The samples of the microphone at the rate of the recogniser. A low-pass filter with a Kaiser window, the one of
    scipy.signal.resample_poly: that library is large, and nothing else of it would be needed."""
    import numpy as np
    g = math.gcd(rate, 16000)
    up, down = 16000 // g, rate // g
    half = 10 * max(up, down)
    taps = np.sinc(np.arange(-half, half + 1) / max(up, down)) * np.kaiser(2 * half + 1, 5.0)
    taps *= up / taps.sum()
    count, width = -(-len(audio) * up // down), 2 * half // up + 1
    out = np.empty(count, np.float32)
    seen = np.lib.stride_tricks.sliding_window_view(np.pad(audio.astype(np.float32, copy=False), width + down), width)
    # Every up-th sample of the result uses the same taps, and lies down samples further on.
    for i in range(min(up, count)):
        first = -((half - i * down) // up)
        at = i * down - first * up + half - up * np.arange(width)
        row = np.where(at >= 0, taps[at], 0).astype(np.float32)
        n = -(-(count - i) // up)
        out[i::up] = seen[first + width + down::down][:n] @ row
    return out


def recognize(engine, clip, rate, words=(), voice=None):
    """words: for every registered word a tuple of the ways to write it. With them the answer is a Heard.
    voice: the one to listen to, from make_profile in uchigiki_voice.py"""
    import numpy as np
    import torch
    model, segments = engine
    if not clip or rate <= 0:
        raise ValueError("音声区間が不正です。")
    audio = np.concatenate(clip).reshape(-1)
    if not np.isfinite(audio).all():
        raise ValueError("音声が欠損しています。")
    if len(audio) < rate / 5 or float(np.sqrt(np.mean(audio * audio))) < 0.0007:
        return ""
    if rate != 16000:
        audio = to_16000(audio, rate)
    scope, speaker, same = nullcontext(), None, True
    if voice is not None:
        from uchigiki_voice import voice_heard, voice_scope
        # A draft has found the voice in it already: another look could only miss a short word beside a video.
        same = getattr(clip, "sure", False) or voice_heard(audio, voice, near=getattr(clip, "near", None), search=getattr(clip, "search", False), pause=getattr(clip, "paused", False))
        if same is False:
            return ""
        scope, speaker = voice_scope(voice[0]), voice[1]
    # The silence of the room before the first sound was for the comparison only.
    lead = getattr(clip, "lead", 0) * 16000 // 20
    audio = audio[lead:]
    text, hits, failed, spans, at = "", [], False, [], lead / 16000
    sure = same is True
    with scope, torch.inference_mode():
        for chunk in segments(torch.from_numpy(audio)):
            length = len(chunk)/16000
            try:
                part = heard_with(model, chunk, words, speaker)
                hits += [(gain, word, a+len(text), b+len(text)) for gain, word, a, b in part.hits]
                span = part.span
            except Exception:       # the words and the times are an addition: what was said is not lost for them
                part, failed, span = model.transcribe([chunk], mode="verbatim", speaker=speaker)[0], bool(words), (0.0, length)
            if span:
                spans.append((at+span[0], at+span[1]))
            text += part
            at += length
    return Heard(text, hits, failed, (spans[0][0], spans[-1][1]) if spans else None, sure, same == "OK")
