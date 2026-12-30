"""Serialize row-major quintets in base 3, or signed 4-bit pairs, with FP16 scales."""
import argparse
import json
from pathlib import Path

import numpy as np
from safetensors import safe_open
from safetensors.torch import save_file
import torch

from fetch_data import MODEL_REPO, MODEL_REV
from haas import LAYERS, MATRICES, read_nemo

MAJOR = [f"encoder.layers.{i}.{m}.weight" for i in range(LAYERS) for m in MATRICES]
AUX8 = {"encoder.pre_encode.out.weight", "decoder.prediction.embed.weight", "joint.joint_net.2.weight"}
FP32_KEYS = {"mode_tags.prednet_term", "speaker_modulation.proj.0.weight", "speaker_modulation.proj.0.bias"}
SPEAKER_PREFIX = "speaker_embedder.net."
FORMAT = "haas-ja-redux-v1"
SPEAKER_FORMAT = "haas-ja-speaker-v1"


def quantize(w, mode, group):
    a = w.float().reshape(-1, group)
    if mode == "ternary":
        mag = a.abs()
        threshold = 0.7 * mag.mean(1, keepdim=True)
        for _ in range(3):
            keep = mag > threshold
            s = (mag * keep).sum(1, keepdim=True) / keep.sum(1, keepdim=True).clamp_min(1)
            threshold = s * 0.5
        return (keep * a.sign()).to(torch.int8), s.half()
    limit = 7 if mode == "q4" else 127
    scale = a.abs().amax(1, keepdim=True).clamp_min(1e-7) / limit
    for _ in range(3):
        code = (a / scale).round().clamp(-limit - 1, limit)
        scale = ((code * a).sum(1, keepdim=True) / code.square().sum(1, keepdim=True).clamp_min(1)).clamp_min(1e-8)
    return code.to(torch.int8), scale.half()


def compress(code, mode):
    c = code.flatten()
    if mode == "int8":
        return c
    if mode == "q4":
        return ((c[::2] + 8) | ((c[1::2] + 8) << 4)).byte()
    c = torch.nn.functional.pad(c, (0, -len(c) % 5)).reshape(-1, 5).to(torch.uint8) + 1
    return c[:, 0] + 3 * c[:, 1] + 9 * c[:, 2] + 27 * c[:, 3] + 81 * c[:, 4]


def expand(code, mode, size):
    if mode == "int8":
        return code
    if mode == "q4":
        return torch.stack((code & 15, code >> 4), 1).flatten().to(torch.int8) - 8
    digits = torch.arange(256, dtype=torch.int32)[:, None]
    lut = ((digits // torch.tensor([1, 3, 9, 27, 81])) % 3 - 1).to(torch.int8)
    return torch.index_select(lut, 0, code.int()).flatten()[:size]


def pack(path, state, vocab, mode, group, learned=None, info=None):
    data = {"vocab": torch.from_numpy(np.frombuffer(vocab, dtype=np.uint8).copy())}
    specs = {}
    for key, value in state.items():
        if key.endswith(".num_batches_tracked") or key.startswith(SPEAKER_PREFIX):
            continue
        if key in MAJOR:
            kind, width = mode, group
        elif key in AUX8:
            kind, width = "int8", value.shape[1]
        elif key in FP32_KEYS:
            data[key] = value.detach().float().cpu().contiguous()
            continue
        else:
            data[key] = value.detach().bfloat16().cpu().contiguous()
            continue
        codes, scales = learned[key] if learned is not None and key in learned else quantize(value, kind, width)
        data[key] = compress(codes, kind).cpu().contiguous()
        data[key + "_scale"] = scales.reshape(-1).half().cpu().contiguous()
        specs[key] = (kind, width, list(value.shape))
    meta = {
        "format": FORMAT,
        "spec": json.dumps(specs),
        "source": MODEL_REPO,
        "revision": MODEL_REV,
        "license": "Apache-2.0",
        "training": json.dumps(info or {}),
    }
    path = Path(path)
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix(".tmp")
    save_file(data, str(tmp), metadata=meta)
    tmp.replace(path)
    print(path.name, path.stat().st_size, "bytes", flush=True)


def pack_speaker(path, state):
    data = {}
    for key, value in state.items():
        if not key.startswith(SPEAKER_PREFIX) or key.endswith(".num_batches_tracked"):
            continue
        short = key[len(SPEAKER_PREFIX):]
        t = value.detach().cpu()
        data[short] = (t.half() if t.is_floating_point() else t).contiguous()
    if not data:
        return
    meta = {
        "format": SPEAKER_FORMAT,
        "source": MODEL_REPO,
        "revision": MODEL_REV,
        "license": "Apache-2.0",
    }
    path = Path(path)
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix(".tmp")
    save_file(data, str(tmp), metadata=meta)
    tmp.replace(path)
    print(path.name, path.stat().st_size, "bytes", flush=True)


def unpack(path, dtype=torch.float32):
    state = {}
    with safe_open(str(path), framework="pt", device="cpu") as f:
        if f.metadata().get("format") != FORMAT:
            raise ValueError("Not a Haas-ja Redux archive")
        specs = json.loads(f.metadata()["spec"])
        vocab = f.get_tensor("vocab").numpy().tobytes()
        for key in f.keys():
            if key.endswith("_scale") or key == "vocab":
                continue
            item = f.get_tensor(key)
            if key in specs:
                kind, width, shape = specs[key]
                scale = f.get_tensor(key + "_scale").float()
                code = expand(item, kind, scale.numel() * width)
                item = (code.reshape(-1, width) * scale[:, None]).reshape(shape)
                if key.startswith("encoder."):
                    item = item.to(dtype)
            state[key] = item
    return state, vocab


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("--device", default="cpu")
    args = parser.parse_args()
    torch.set_num_threads(6)
    w, vocab = read_nemo(args.model)
    pack_speaker("output/haas-ja-speaker.safetensors", w)
    w = {k: v.to(args.device) for k, v in w.items() if not k.startswith(SPEAKER_PREFIX)}
    pack("output/haas-ja-q4.safetensors", w, vocab, "q4", 64)
    pack("work/initial.safetensors", w, vocab, "ternary", 32)
