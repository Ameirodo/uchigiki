"""Pure-PyTorch ReDimNet2-B6 speaker embedding network for Haas-ja-v1.5 Focus Mode."""
import math
from pathlib import Path

import numpy as np
from safetensors import safe_open
import torch
import torch.nn as nn
import torch.nn.functional as F

SAMPLE_RATE = 16000
EMBED_DIM = 192
MIN_ENROLLMENT_SECONDS = 0.5
MAX_ENROLLMENT_SECONDS = 60.0
UNIT_TOLERANCE = 1e-3

B6_STAGES = (
    ((1, 1), 3, 3, [(3, 3)], 64),
    ((2, 1), 4, 2, [(3, 3)], 64),
    ((1, 2), 5, 2, [(3, 3)], 48),
    ((2, 1), 5, 1, [(3, 3)], 48),
    ((1, 2), 4, 0.75, [(3, 3)], 32),
    ((2, 1), 3, 0.5, [(3, 3)], 24),
)


class _ChannelLayerNorm(nn.Module):
    def __init__(self, c, eps=1e-6):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(c))
        self.bias = nn.Parameter(torch.zeros(c))
        self.eps = eps

    def forward(self, x):
        u = x.mean(1, keepdim=True)
        s = (x - u).pow(2).mean(1, keepdim=True)
        x = (x - u) / torch.sqrt(s + self.eps)
        shape = [1, -1] + [1] * (x.ndim - 2)
        return self.weight.view(*shape) * x + self.bias.view(*shape)


class _To1d(nn.Module):
    def forward(self, x):
        b, c, f, t = x.shape
        return x.permute(0, 2, 1, 3).reshape(b, c * f, t)


class _To2d(nn.Module):
    def __init__(self, f, c):
        super().__init__()
        self.f, self.c = f, c

    def forward(self, x):
        b, _, t = x.shape
        return x.reshape(b, self.f, self.c, t).permute(0, 2, 1, 3)


class _Weight1d(nn.Module):
    def __init__(self, n, c):
        super().__init__()
        self.w = nn.Parameter(torch.zeros(1, n, c, 1))

    def forward(self, xs):
        stacked = torch.stack(xs, dim=1)
        return (F.softmax(self.w, dim=1) * stacked).sum(dim=1)


class _ResBasicBlock(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.conv1 = nn.Conv2d(c, c, kernel_size=3, padding=1, bias=False, groups=c)
        self.conv1pw = nn.Conv2d(c, c, 1)
        self.bn1 = nn.BatchNorm2d(c)
        self.conv2 = nn.Conv2d(c, c, kernel_size=3, padding=1, bias=False, groups=c)
        self.conv2pw = nn.Conv2d(c, c, 1)
        self.bn2 = nn.BatchNorm2d(c)

    def forward(self, x):
        out = self.bn1(F.relu(self.conv1pw(self.conv1(x)), inplace=True))
        out = self.bn2(self.conv2pw(self.conv2(out)))
        return F.relu(out + x, inplace=True)


class _ConvBlock2d(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.conv_block = _ResBasicBlock(c)

    def forward(self, x):
        return self.conv_block(x)


class _ConvNeXt1d(nn.Module):
    def __init__(self, c, kernel_size):
        super().__init__()
        self.dwconvs = nn.ModuleList([nn.Conv1d(c, c, kernel_size=kernel_size, padding="same", groups=c)])
        self.norm = nn.BatchNorm1d(c)
        self.act = nn.GELU()
        self.pwconv1 = nn.Conv1d(c, c, 1)

    def forward(self, x):
        h = torch.cat([conv(x) for conv in self.dwconvs], dim=1)
        return x + self.pwconv1(self.act(self.norm(h)))


class _MultiHeadAttention(nn.Module):
    def __init__(self, dim, heads):
        super().__init__()
        self.num_heads = heads
        self.head_dim = dim // heads
        self.scaling = self.head_dim ** -0.5
        self.k_proj = nn.Linear(dim, dim)
        self.v_proj = nn.Linear(dim, dim)
        self.q_proj = nn.Linear(dim, dim)
        self.out_proj = nn.Linear(dim, dim)

    def forward(self, x):
        b, t, d = x.shape
        h, hd = self.num_heads, self.head_dim
        q = self.q_proj(x).view(b, t, h, hd).transpose(1, 2).reshape(b * h, t, hd)
        k = self.k_proj(x).view(b, t, h, hd).transpose(1, 2).reshape(b * h, t, hd)
        v = self.v_proj(x).view(b, t, h, hd).transpose(1, 2).reshape(b * h, t, hd)
        probs = F.softmax(torch.bmm(q, k.transpose(1, 2)) * self.scaling, dim=-1)
        out = torch.bmm(probs, v).view(b, h, t, hd).transpose(1, 2).reshape(b, t, d)
        return self.out_proj(out)


class _NewGELU(nn.Module):
    def forward(self, x):
        return 0.5 * x * (1.0 + torch.tanh(math.sqrt(2.0 / math.pi) * (x + 0.044715 * x.pow(3.0))))


class _FeedForward(nn.Module):
    def __init__(self, dim):
        super().__init__()
        self.intermediate_dense = nn.Linear(dim, dim)
        self.intermediate_act_fn = _NewGELU()
        self.output_dense = nn.Linear(dim, dim)

    def forward(self, x):
        return self.output_dense(self.intermediate_act_fn(self.intermediate_dense(x)))


class _TransformerLayer1d(nn.Module):
    def __init__(self, dim):
        super().__init__()
        self.attention = _MultiHeadAttention(dim, 4)
        self.layer_norm = nn.LayerNorm(dim, eps=1e-6)
        self.feed_forward = _FeedForward(dim)
        self.final_layer_norm = nn.LayerNorm(dim, eps=1e-6)

    def forward(self, x):
        h = x.permute(0, 2, 1)
        h = self.layer_norm(h + self.attention(h))
        h = self.final_layer_norm(h + self.feed_forward(h))
        return h.permute(0, 2, 1)


class _TimeContextBlock1d(nn.Module):
    def __init__(self, c, hc):
        super().__init__()
        self.red_dim_conv = nn.Sequential(nn.Conv1d(c, hc, 1), _ChannelLayerNorm(hc))
        self.tcm = nn.Sequential(
            _ConvNeXt1d(hc, 7),
            _ConvNeXt1d(hc, 19),
            _ConvNeXt1d(hc, 31),
            _ConvNeXt1d(hc, 59),
            _TransformerLayer1d(hc),
        )
        self.exp_dim_conv = nn.Conv1d(hc, c, 1)

    def forward(self, x):
        return x + self.exp_dim_conv(self.tcm(self.red_dim_conv(x)))


class _NormalizeAudio(nn.Module):
    def __init__(self, eps=1e-8):
        super().__init__()
        self.eps = eps

    def forward(self, x):
        if x.ndim == 2:
            x = x.unsqueeze(1)
        return ((x - x.mean(dim=2, keepdim=True)) / (x.std(dim=2, keepdim=True, unbiased=False) + self.eps)).squeeze(1)


class _PreEmphasis(nn.Module):
    def __init__(self, coef=0.97):
        super().__init__()
        self.register_buffer("flipped_filter", torch.tensor([[[-coef, 1.0]]], dtype=torch.float32))

    def forward(self, x):
        if x.ndim == 2:
            x = x.unsqueeze(1)
        return F.conv1d(F.pad(x, (1, 0), "reflect"), self.flipped_filter).squeeze(1)


class _SpectralFeaturesTF(nn.Module):
    def __init__(self, num_bins=72, frame_length=400, frame_step=160, fft_length=512, eps=1e-8):
        super().__init__()
        self.shift = frame_step
        self.eps = eps
        self.register_buffer("real_kernel_pt", torch.zeros(fft_length // 2, 1, frame_length))
        self.register_buffer("image_kernel_pt", torch.zeros(fft_length // 2, 1, frame_length))
        self.register_buffer("melbanks_pt", torch.zeros(num_bins, fft_length // 2, 1))

    def forward(self, x):
        x = x.float()
        if x.ndim == 2:
            x = x.unsqueeze(1)
        real = F.conv1d(x, self.real_kernel_pt, stride=self.shift, padding=self.shift // 2)
        imag = F.conv1d(x, self.image_kernel_pt, stride=self.shift, padding=self.shift // 2)
        power = (real.square() + imag.square()).clamp(self.eps, 1.0 / self.eps)
        return F.conv1d(power, self.melbanks_pt, stride=1, padding=0).clamp(self.eps, 1.0 / self.eps)


class _TFMelBanks(nn.Module):
    def __init__(self, n_mels=72, hop_length=160, eps=1e-8):
        super().__init__()
        self.eps = eps
        self.torchfbank = nn.Sequential(_NormalizeAudio(eps), _PreEmphasis(0.97), _SpectralFeaturesTF(n_mels, 400, hop_length, 512, eps))

    def forward(self, x):
        x = (self.torchfbank(x.float()) + self.eps).log()
        return x - x.mean(dim=-1, keepdim=True)


class _ASTP(nn.Module):
    def __init__(self, in_dim, bottleneck_dim=128):
        super().__init__()
        self.linear1 = nn.Conv1d(in_dim * 3, bottleneck_dim, kernel_size=1)
        self.linear2 = nn.Conv1d(bottleneck_dim, in_dim, kernel_size=1)

    def forward(self, x):
        if x.ndim == 4:
            x = x.reshape(x.shape[0], x.shape[1] * x.shape[2], x.shape[3])
        mean_ctx = x.mean(dim=-1, keepdim=True).expand_as(x)
        std_ctx = torch.sqrt(x.var(dim=-1, keepdim=True) + 1e-7).expand_as(x)
        alpha = torch.softmax(self.linear2(torch.tanh(self.linear1(torch.cat((x, mean_ctx, std_ctx), dim=1)))), dim=2)
        mean = (alpha * x).sum(dim=2)
        std = torch.sqrt(((alpha * x.square()).sum(dim=2) - mean.square()).clamp_min(1e-7))
        return torch.cat((mean, std), dim=1)


class _ReDimNet2Backbone(nn.Module):
    def __init__(self, F_bins=72, C_base=64, out_channels=224):
        super().__init__()
        cf = C_base * F_bins
        self.stem = nn.Sequential(nn.Conv2d(1, C_base, kernel_size=3, padding="same"), _ChannelLayerNorm(C_base), _To1d())
        self.stem_gnorm = nn.GroupNorm(C_base, cf)
        c, f, stt, sft, max_stt, feat_count = C_base, F_bins, 1, 1, 1, 1
        self.num_stages = len(B6_STAGES)
        for idx, ((sf, st), num_blocks, conv_exp, _, att_red) in enumerate(B6_STAGES):
            sft *= sf
            stt *= st
            max_stt = max(max_stt, stt)
            out_c = int(sf * c * conv_exp)
            layers = [
                _Weight1d(feat_count, cf),
                _To2d(f, c),
                nn.Conv2d(c, out_c, kernel_size=(sf, stt), stride=(sf, stt), groups=math.gcd(c, out_c)),
            ]
            c *= sf
            f //= sf
            for _ in range(num_blocks):
                layers.append(_ConvBlock2d(int(c * conv_exp)))
            if conv_exp != 1:
                layers.append(nn.Sequential(nn.Conv2d(int(c * conv_exp), c, kernel_size=1, padding="same"), nn.BatchNorm2d(c, eps=1e-6)))
            layers.extend([_To1d(), _TimeContextBlock1d(cf, cf // att_red), nn.Upsample(scale_factor=stt, mode="nearest"), nn.GroupNorm(C_base, cf)])
            setattr(self, f"stage{idx}", nn.Sequential(*layers))
            feat_count += 1
        self.fin_wght1d = _Weight1d(feat_count, cf)
        self.fin_to2d = _To2d(f, c)
        self.head = nn.Conv2d(c, out_channels, 1)
        self.time_stride = max_stt
        self.freq_stride = sft

    def forward(self, x):
        t = (x.shape[-1] // self.time_stride) * self.time_stride
        outs = [self.stem_gnorm(self.stem(x[:, :, :, :t]))]
        for idx in range(self.num_stages):
            outs.append(getattr(self, f"stage{idx}")(outs))
        return self.head(self.fin_to2d(self.fin_wght1d(outs)))


class SpeakerEmbedder(nn.Module):
    def __init__(self):
        super().__init__()
        self.backbone = _ReDimNet2Backbone(72, 64, 224)
        self.spec = _TFMelBanks(72, 160)
        pool_in = (72 // self.backbone.freq_stride) * 224
        self.pool = _ASTP(pool_in)
        self.bn = nn.BatchNorm1d(pool_in * 2)
        self.linear = nn.Linear(pool_in * 2, EMBED_DIM)
        self.eval()

    @classmethod
    def from_state_dict(cls, state, device="cpu"):
        prefix = "speaker_embedder.net."
        sub = {(k[len(prefix):] if k.startswith(prefix) else k): (v.float() if v.is_floating_point() else v)
               for k, v in state.items() if (k.startswith(prefix) or not any(s.startswith(prefix) for s in state))
               and not k.endswith(".num_batches_tracked")}
        net = cls()
        missing, unexpected = net.load_state_dict(sub, strict=False)
        missing = [k for k in missing if not k.endswith(".num_batches_tracked")]
        if missing or unexpected:
            raise ValueError(f"Invalid speaker weights: missing={missing}, unexpected={unexpected}")
        return net.to(device).eval()

    @classmethod
    def load(cls, path, device="cpu"):
        path = Path(path)
        if str(path).endswith(".nemo"):
            from haas import read_nemo
            state, _ = read_nemo(path)
            return cls.from_state_dict(state, device)
        state = {}
        with safe_open(str(path), framework="pt", device="cpu") as f:
            for k in f.keys():
                state[k] = f.get_tensor(k)
        return cls.from_state_dict(state, device)

    @torch.inference_mode()
    def embed(self, wave):
        y = torch.as_tensor(wave, dtype=torch.float32).reshape(1, -1)
        seconds = y.shape[1] / SAMPLE_RATE
        if seconds < MIN_ENROLLMENT_SECONDS or seconds > MAX_ENROLLMENT_SECONDS:
            raise ValueError(f"Enrollment must be {MIN_ENROLLMENT_SECONDS}..{MAX_ENROLLMENT_SECONDS} s, got {seconds:.2f} s")
        dev = next(self.parameters()).device
        y = y.to(dev)
        with torch.autocast(device_type=dev.type, enabled=False):
            x = self.spec(y).unsqueeze(1)
            out = self.backbone(x)
            b, c, f, t = out.shape
            emb = self.linear(self.bn(self.pool(out.reshape(b, c * f, t))))
        return (emb[0] / emb[0].norm().clamp_min(1e-9)).cpu()


def validate_voiceprint(vec, dim=EMBED_DIM):
    v = torch.as_tensor(vec, dtype=torch.float32).reshape(-1)
    if v.numel() != dim:
        raise ValueError(f"Expected {dim}-d voiceprint, got {v.numel()}")
    norm = float(v.double().norm())
    if not abs(norm - 1.0) <= UNIT_TOLERANCE:
        raise ValueError(f"Voiceprint must be unit length within {UNIT_TOLERANCE}, got {norm:.6f}")
    return v


def load_voiceprint(path):
    p = Path(path)
    arr = np.load(p) if p.suffix.lower() == ".npy" else np.fromfile(p, dtype="<f4")
    return validate_voiceprint(arr)
