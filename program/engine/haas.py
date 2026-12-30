"""Offline and buffered-streaming inference for third-intelligence/Haas-ja-v1.5 and packed variants."""
import argparse
import io
import math
from pathlib import Path
import tarfile
import unicodedata

import numpy as np
import sentencepiece as spm
import soundfile as sf
import torch
from torch.nn import functional as F

BLANK = 3072
LAYERS = 24
SAMPLES_PER_FRAME = 1280
MODES = ("verbatim", "intended")
MATRICES = (
    "feed_forward1.linear1", "feed_forward1.linear2",
    "self_attn.linear_q", "self_attn.linear_k", "self_attn.linear_v",
    "self_attn.linear_out", "self_attn.linear_pos",
    "conv.pointwise_conv1", "conv.pointwise_conv2",
    "feed_forward2.linear1", "feed_forward2.linear2",
)


def read_nemo(path):
    from fetch_data import verify
    verify(path, "model")
    with tarfile.open(path) as archive:
        tok = next(p for p in archive.getnames() if p.endswith("_tokenizer.model"))
        vocab = archive.extractfile(tok).read()
        raw = io.BytesIO(archive.extractfile("./model_weights.ckpt").read())
    return torch.load(raw, map_location="cpu", weights_only=True), vocab


def load_audio(src):
    array, sr = sf.read(src, dtype="float32", always_2d=True)
    wave = array.mean(1)
    if not len(wave) or not np.isfinite(wave).all():
        raise ValueError("Input audio is empty or invalid")
    if sr != 16000:
        from scipy.signal import resample_poly
        g = math.gcd(sr, 16000)
        wave = resample_poly(wave, 16000 // g, sr // g).astype(np.float32, copy=False)
    return torch.from_numpy(wave)


def positions(n, device, dtype):
    p = torch.arange(n - 1, -n, -1, device=device, dtype=torch.float32)
    d = torch.arange(0, 1024, 2, device=device, dtype=torch.float32)
    a = p[:, None] * torch.exp(d * (-math.log(10000) / 1024))
    return torch.stack((a.sin(), a.cos()), -1).reshape(-1, 1024).to(dtype)


def norm(x, w, prefix):
    return F.layer_norm(x, (x.shape[-1],), w[prefix + ".weight"], w[prefix + ".bias"])


def streaming_masks(n_frames, left, chunk, right, offset, device):
    t = torch.arange(n_frames, device=device) - offset % chunk
    cs = torch.div(t, chunk, rounding_mode="floor") * chunk + offset % chunk
    start = (cs - left).clamp_min(0)
    end = cs + chunk - 1 + right
    j = torch.arange(n_frames, device=device)[None, :]
    attn_blocked = (j < start[:, None]) | (j > end[:, None])
    return attn_blocked, end


def encoder_block(x, w, pos, pad, attn_blocked=None, visible_end=None):
    batch, steps, _ = x.shape

    def dense(t, key):
        return F.linear(t, w[key + ".weight"].flatten(1))

    def ff(t, num):
        h = norm(t, w, "norm_feed_forward" + num)
        h = F.silu(dense(h, "feed_forward" + num + ".linear1"))
        return t + 0.5 * dense(h, "feed_forward" + num + ".linear2")

    def heads(t, letter):
        return dense(t, "self_attn.linear_" + letter).reshape(-1, t.shape[-2], 8, 128).transpose(1, 2)

    x = ff(x, "1")
    h = norm(x, w, "norm_self_att")
    q, k, v = (heads(h, l) for l in "qkv")
    u = q + w["self_attn.pos_bias_u"][:, None, :]
    r = q + w["self_attn.pos_bias_v"][:, None, :]
    bd = r @ heads(pos, "pos").transpose(-1, -2)
    bd = F.pad(bd, (1, 0)).reshape(batch, 8, 2 * steps, steps)
    bd = bd[:, :, 1:].reshape(batch, 8, steps, 2 * steps - 1)[..., :steps]
    scores = (u @ k.transpose(-1, -2) + bd) * (128 ** -0.5)
    if pad is not None:
        scores = scores.masked_fill(pad[:, None, None, :], float("-inf"))
    if attn_blocked is not None:
        scores = scores.masked_fill(attn_blocked[None, None, :, :], float("-inf"))
    h = (scores.softmax(-1) @ v).transpose(1, 2).reshape(batch, steps, 1024)
    x = x + dense(h, "self_attn.linear_out")

    h = F.glu(dense(norm(x, w, "norm_conv"), "conv.pointwise_conv1"), -1)
    if pad is not None:
        h = h.masked_fill(pad[..., None], 0)
    ht = h.transpose(1, 2)
    dw_w = w["conv.depthwise_conv.weight"]
    conv_out = F.conv1d(ht, dw_w, padding=4, groups=1024)
    if visible_end is not None:
        t_idx = torch.arange(steps, device=x.device)
        wf = dw_w[:, 0, :].float()
        corr = torch.zeros_like(conv_out, dtype=torch.float32)
        for o in range(1, 5):
            past = ((t_idx + o > visible_end) & (t_idx + o < steps)).float()
            shifted = F.pad(ht[..., o:], (0, min(o, steps))).float()
            corr = corr + wf[None, :, 4 + o, None] * shifted * past
        conv_out = (conv_out.float() - corr).to(conv_out.dtype)
    h = F.batch_norm(conv_out, w["conv.batch_norm.running_mean"], w["conv.batch_norm.running_var"],
                     w["conv.batch_norm.weight"], w["conv.batch_norm.bias"], training=False)
    x = x + dense(F.silu(h.transpose(1, 2)), "conv.pointwise_conv2")
    return norm(ff(x, "2"), w, "norm_out")


def subset(state, prefix):
    return {k[len(prefix):]: v for k, v in state.items() if k.startswith(prefix)}


class Haas:
    def __init__(self, state, vocab, device="cpu", dtype=torch.float32):
        self.device = torch.device(device)
        self.dtype = dtype
        self.vocab = vocab
        self.mode = "verbatim"
        self.speaker = None
        self.tokenizer = spm.SentencePieceProcessor(model_proto=vocab)
        self.pieces = [self.tokenizer.id_to_piece(i) for i in range(self.tokenizer.get_piece_size())]
        self.punctuation = {p for p in self.pieces if len(p) == 1 and unicodedata.category(p).startswith("P")}
        self.w = {
            k: v.to(self.device, dtype if k.startswith("encoder.") else torch.float32)
            for k, v in state.items()
            if not k.endswith(".num_batches_tracked") and not k.startswith("speaker_embedder.")
        }
        self.blocks = [subset(self.w, f"encoder.layers.{i}.") for i in range(LAYERS)]
        self.pred = subset(self.w, "decoder.prediction.dec_rnn.")
        self.kda = [subset(self.pred, f"layers.{i}.") for i in range(2)]
        for w in self.kda:
            w["qkv"] = torch.cat([w[l + "_proj.weight"] for l in "qkv"])
            w["conv"] = torch.cat([w[l + "_conv1d.weight"] for l in "qkv"]).squeeze(1)

    @classmethod
    def load(cls, path, device="cpu", dtype=torch.float32):
        if str(path).endswith(".nemo"):
            return cls(*read_nemo(path), device, dtype)
        from packing import unpack
        return cls(*unpack(path, dtype), device, dtype)

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError(f"Unsupported mode {mode!r}; expected one of {MODES}")
        if mode != "verbatim" and "mode_tags.prednet_term" not in self.w:
            raise ValueError("Model archive does not carry mode_tags.prednet_term")
        self.mode = mode

    def detokenize(self, ids):
        text = self.tokenizer.decode_pieces([self.pieces[i] for i in ids if i != BLANK])
        if not self.punctuation:
            return text.strip()
        kept = [
            c for i, c in enumerate(text)
            if not (c.isspace() and i + 1 < len(text) and text[i + 1] in self.punctuation)
        ]
        return "".join(kept).strip()

    def apply_film(self, x, speaker):
        if speaker is None:
            return x
        if "speaker_modulation.proj.0.weight" not in self.w:
            raise ValueError("Model archive does not carry speaker_modulation weights")
        from speaker import validate_voiceprint
        emb = torch.as_tensor(speaker, dtype=torch.float32)
        if emb.ndim == 1:
            emb = validate_voiceprint(emb).unsqueeze(0)
        elif emb.ndim == 2:
            emb = torch.stack([validate_voiceprint(row) for row in emb])
            if emb.shape[0] not in (1, x.shape[0]):
                raise ValueError(f"Batch mismatch: {emb.shape[0]} voiceprints for {x.shape[0]} clips")
        else:
            raise ValueError(f"Invalid voiceprint shape {tuple(emb.shape)}")
        emb = emb.to(x.device, torch.float32)
        gamma, beta = F.linear(
            emb,
            self.w["speaker_modulation.proj.0.weight"],
            self.w["speaker_modulation.proj.0.bias"],
        ).chunk(2, dim=-1)
        xf = x.float()
        return (xf + xf * gamma[:, None, :] + beta[:, None, :]).to(x.dtype)

    def frontend(self, waves, lengths=None):
        if lengths is None:
            lengths = torch.tensor([max(len(y), 480) for y in waves], device=self.device)
            wave = torch.nn.utils.rnn.pad_sequence(waves, batch_first=True).to(self.device)
        else:
            lengths = lengths.clamp_min(480)
            wave = waves
        w = self.w
        wave = F.pad(wave, (0, max(0, 480 - wave.shape[1])))
        wave = torch.cat((wave[:, :1], wave[:, 1:] - 0.97 * wave[:, :-1]), 1)
        wave.masked_fill_(torch.arange(wave.shape[1], device=self.device)[None, :] >= lengths[:, None], 0)
        spec = torch.stft(wave, 512, 160, 400, w["preprocessor.featurizer.window"],
                          pad_mode="constant", return_complex=True)
        mel = (w["preprocessor.featurizer.fb"] @ spec.abs().square() + 2**-24).log()
        lengths = lengths // 160
        mask = torch.arange(mel.shape[2], device=self.device)[None, None, :] >= lengths[:, None, None]
        avg = mel.masked_fill(mask, 0).sum(-1) / lengths[:, None]
        diff = (mel - avg[..., None]).masked_fill(mask, 0)
        std = (diff.square().sum(-1) / (lengths - 1).clamp_min(1)[:, None]).sqrt()
        x = (diff / (std[..., None] + 1e-5)).transpose(1, 2).unsqueeze(1)
        x = F.pad(x, (0, 0, 0, -x.shape[2] % 16)).to(self.dtype)
        for j in (0, 2, 3, 5, 6):
            p = f"encoder.pre_encode.conv.{j}"
            down = j in (0, 2, 5)
            x = F.conv2d(x, w[p + ".weight"], w[p + ".bias"], stride=2 if down else 1,
                         padding=int(down), groups=256 if j in (2, 5) else 1)
            if j in (0, 3, 6):
                x = F.relu(x)
        x = F.linear(x.transpose(1, 2).flatten(2), w["encoder.pre_encode.out.weight"],
                     w["encoder.pre_encode.out.bias"])
        return x * 32, (lengths + 7) // 8

    def encode(self, x, lengths, taps=(), speaker=None, window=None):
        spk = self.speaker if speaker is None else speaker
        if spk is not None:
            x = self.apply_film(x, spk)
        pos = positions(x.shape[1], x.device, x.dtype)
        pad = torch.arange(x.shape[1], device=x.device)[None, :] >= lengths[:, None]
        attn_blocked, vis_end = (streaming_masks(x.shape[1], *window, x.device)
                                 if window is not None else (None, None))
        states = []
        for i, block in enumerate(self.blocks, 1):
            x = encoder_block(x, block, pos, pad, attn_blocked, vis_end)
            if i in taps:
                states.append(x)
        final = F.linear(x.float(), self.w["joint.enc.weight"], self.w["joint.enc.bias"])
        return final, states

    def predict(self, labels, state=None, mode=None):
        active_mode = self.mode if mode is None else mode
        x = self.w["decoder.prediction.embed.weight"][labels]
        if active_mode == "intended":
            x = x + self.w["mode_tags.prednet_term"][0]
        elif active_mode != "verbatim":
            raise ValueError(f"Unsupported mode {active_mode!r}")
        new = []
        for i, w in enumerate(self.kda):
            h = norm(x, self.pred, f"norms.{i}")
            if state is None:
                hist = h.new_zeros((len(h), 960, 3))
                memory = h.new_zeros((len(h), 5, 64, 64))
            else:
                hist, memory = state[i]
            conv = torch.cat((hist, F.linear(h, w["qkv"])[..., None]), -1)
            q, k, v = F.silu((conv * w["conv"]).sum(-1)).reshape(-1, 3, 5, 64).unbind(1)
            q, k = (a * torch.rsqrt(a.square().sum(-1, keepdim=True) + 1e-6) for a in (q, k))
            f = F.linear(F.linear(h, w["f_proj.0.weight"]), w["f_proj.1.weight"])
            decay = -w["A_log"].exp()[:, None] * F.softplus(f + w["dt_bias"]).reshape(-1, 5, 64)
            beta = F.linear(h, w["b_proj.weight"]).sigmoid()
            memory = memory * decay.exp()[..., None]
            err = v - (memory * k[..., None]).sum(-2)
            memory = memory + (beta[..., None] * k)[..., None] * err[..., None, :]
            y = (memory * (q * 0.125)[..., None]).sum(-2)
            y = F.rms_norm(y, (64,), w["o_norm.weight"], eps=1e-5)
            gate = F.linear(F.linear(h, w["g_proj.0.weight"]), w["g_proj.1.weight"], w["g_proj.1.bias"])
            x = x + F.linear(y.flatten(1) * gate.sigmoid(), w["o_proj.weight"])
            new.append((conv[..., 1:], memory))
        x = norm(x, self.pred, "final_norm")
        return F.linear(x, self.w["joint.pred.weight"], self.w["joint.pred.bias"]), new

    def joint(self, audio, pred):
        return F.linear(F.relu(audio + pred), self.w["joint.joint_net.2.weight"], self.w["joint.joint_net.2.bias"])

    def decode(self, audio, lengths, align=False, mode=None):
        b, n, _ = audio.shape
        rows = torch.arange(b, device=audio.device)
        t = torch.zeros_like(rows)
        count = torch.zeros_like(rows)
        pred, state = self.predict(torch.full_like(t, BLANK), mode=mode)
        tokens, path = [], []
        while True:
            if align:
                path.append((t, pred))
            scores = self.joint(audio[rows, t.clamp_max(n - 1)], pred)
            ids = scores[:, :BLANK + 1].argmax(-1)
            ids = torch.where(t < lengths, ids, BLANK)
            emit = ids.ne(BLANK)
            tokens.append(ids)
            dt = scores[:, BLANK + 1:].argmax(-1)
            count = count + emit.long()
            dt = torch.where(emit & (count < 10), dt, dt.clamp_min(1))
            count = torch.where(dt > 0, 0, count)
            t = t + dt
            if not (t < lengths).any().item():
                break
            if b == 1:
                if emit.item():
                    pred, state = self.predict(ids, state, mode=mode)
                continue
            nxt, new = self.predict(ids, state, mode=mode)
            pred = torch.where(emit[:, None], nxt, pred)
            state = [(torch.where(emit[:, None, None], a, c), torch.where(emit[:, None, None, None], d, e))
                     for (a, d), (c, e) in zip(new, state)]
        ids = torch.stack(tokens, 1).tolist()
        text = [self.detokenize(seq) for seq in ids]
        return (text, path) if align else text

    @torch.inference_mode()
    def transcribe(self, waves, mode=None, speaker=None):
        x, lengths = self.frontend(waves)
        return self.decode(self.encode(x, lengths, speaker=speaker)[0], lengths, mode=mode)

    @torch.inference_mode()
    def stream_transcribe(self, waves, chunk=2, right=8, left=70, mode=None, speaker=None):
        if chunk not in (1, 2) or not (0 <= right <= 13) or left < 0:
            raise ValueError(f"Unsupported streaming window left={left}, chunk={chunk}, right={right}")
        if not waves:
            return []
        b = len(waves)
        chunk_s = chunk * SAMPLES_PER_FRAME
        right_s = right * SAMPLES_PER_FRAME
        left_s = left * SAMPLES_PER_FRAME
        orig_lens = torch.tensor([len(y) for y in waves], device=self.device)
        max_orig = int(orig_lens.max().item())
        padded = torch.nn.utils.rnn.pad_sequence(waves, batch_first=True).to(self.device)
        padded = F.pad(padded, (0, chunk_s))
        total = padded.shape[1]

        rows = torch.arange(b, device=self.device)
        carry_t = torch.zeros(b, dtype=torch.long, device=self.device)
        pred, state = self.predict(torch.full((b,), BLANK, dtype=torch.long, device=self.device), mode=mode)
        tokens = []

        decoded = 0
        while decoded < max_orig:
            stop = min(total, decoded + chunk_s + right_s)
            start = max(0, decoded - left_s)
            left_frames = (decoded - start) // SAMPLES_PER_FRAME
            last_batch = (stop - decoded) >= (orig_lens - decoded)
            ended = orig_lens <= decoded
            valid = torch.where(ended, stop - start, (orig_lens - start).clamp(0, stop - start))
            x, enc_len = self.frontend(padded[:, start:stop], valid)
            proj, _ = self.encode(x, enc_len, speaker=speaker, window=(left, chunk, right, left_frames))
            chunk_proj = proj[:, left_frames:]
            to_decode = torch.where(last_batch, enc_len - left_frames, torch.full_like(enc_len, chunk))
            to_decode = torch.where(ended, 0, to_decode).clamp_min(0)
            n = chunk_proj.shape[1]
            if n > 0 and bool((to_decode > 0).any().item()):
                t = carry_t.clone()
                count = torch.zeros_like(rows)
                while bool((t < to_decode).any().item()):
                    active = t < to_decode
                    scores = self.joint(chunk_proj[rows, t.clamp_max(n - 1)], pred)
                    ids = torch.where(active, scores[:, :BLANK + 1].argmax(-1), BLANK)
                    emit = ids.ne(BLANK)
                    tokens.append(ids)
                    if bool(emit.any().item()):
                        nxt, new = self.predict(ids, state, mode=mode)
                        pred = torch.where(emit[:, None], nxt, pred)
                        state = [
                            (torch.where(emit[:, None, None], a, c), torch.where(emit[:, None, None, None], d, e))
                            for (a, d), (c, e) in zip(new, state)
                        ]
                    dt = scores[:, BLANK + 1:].argmax(-1)
                    count = count + emit.long()
                    dt = torch.where(emit & (count < 10), dt, dt.clamp_min(1))
                    dt = torch.where(active, dt, 0)
                    count = torch.where(dt > 0, 0, count)
                    t = t + dt
                carry_t = torch.where(to_decode > 0, (t - to_decode).clamp_min(0), carry_t)
            decoded += chunk_s
        if not tokens:
            return [""] * b
        seqs = torch.stack(tokens, 1).tolist()
        return [self.detokenize(seq) for seq in seqs]


def segments(wave):
    while len(wave) > 30 * 16000:
        stop = min(30 * 16000, len(wave) - 16000)
        region = wave[22 * 16000:stop - stop % 640].reshape(-1, 640)
        cut = 22 * 16000 + int(region.square().mean(1).argmin()) * 640 + 320
        yield wave[:cut]
        wave = wave[cut:]
    yield wave


def default_model():
    root = Path(__file__).resolve().parent / "output"
    small = root / "haas-ja-ternary.safetensors"
    quality = root / "haas-ja-q4.safetensors"
    return quality if quality.is_file() and not small.is_file() else small


def default_speaker_model(asr_model):
    candidate = Path(asr_model).resolve().parent / "haas-ja-speaker.safetensors"
    if candidate.is_file():
        return candidate
    fallback = Path(__file__).resolve().parent / "output" / "haas-ja-speaker.safetensors"
    return fallback if fallback.is_file() else Path(asr_model)


def inference_dtype(device, force_fp32=False):
    if force_fp32:
        return torch.float32
    if torch.device(device).type == "cpu":
        caps = getattr(torch.cpu, "get_capabilities", lambda: {})()
        return torch.bfloat16 if caps.get("avx512_bf16") or caps.get("amx_bf16") else torch.float32
    return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float32


def save_transcript(source, text):
    for n in range(1, 10000):
        suffix = "" if n == 1 else f"-{n}"
        dest = Path(str(source) + f".haas{suffix}.txt")
        try:
            with dest.open("x", encoding="utf-8") as out:
                print(text, file=out)
            return dest
        except FileExistsError:
            continue
    raise FileExistsError("No free transcript filename")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", nargs="+")
    parser.add_argument("--model", default=default_model())
    parser.add_argument("--mode", choices=MODES, default="verbatim")
    parser.add_argument("--speaker", type=Path, help="Enrollment audio (0.5..60 s) for Focus Mode")
    parser.add_argument("--speaker-model", type=Path, help="Speaker embedder safetensors or .nemo")
    parser.add_argument("--voiceprint", type=Path, help="Precomputed 192-d float32 voiceprint (.npy or .f32)")
    parser.add_argument("--stream", action="store_true", help="Decode with buffered streaming")
    parser.add_argument("--chunk", type=int, default=2, choices=(1, 2))
    parser.add_argument("--right", type=int, default=8)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--save", action="store_true", help="Write UTF-8 text next to the audio")
    precision = parser.add_mutually_exclusive_group()
    precision.add_argument("--bf16", action="store_true")
    precision.add_argument("--fp32", action="store_true")
    a = parser.parse_args()
    if a.speaker and a.voiceprint:
        parser.error("Choose either --speaker or --voiceprint")
    torch.set_num_threads(a.threads)
    m = Haas.load(a.model, a.device, torch.bfloat16 if a.bf16 else inference_dtype(a.device, a.fp32))
    m.set_mode(a.mode)
    if a.voiceprint:
        from speaker import load_voiceprint
        m.speaker = load_voiceprint(a.voiceprint)
    elif a.speaker:
        from speaker import SpeakerEmbedder
        spk_src = a.speaker_model or default_speaker_model(a.model)
        m.speaker = SpeakerEmbedder.load(spk_src, a.device).embed(load_audio(a.speaker))
    for name in a.audio:
        run_fn = (lambda chunk: m.stream_transcribe([chunk], chunk=a.chunk, right=a.right)[0]) if a.stream else (lambda chunk: m.transcribe([chunk])[0])
        transcript = "".join(run_fn(y) for y in segments(load_audio(name)))
        print(transcript)
        if a.save:
            print(save_transcript(name, transcript))
