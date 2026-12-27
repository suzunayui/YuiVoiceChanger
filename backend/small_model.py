"""Small causal voice model: 10 ms frames on the CPU, with state carried between them.

A GRU reads the voice and its pitch. A pulse source draws the low harmonics and a small waveform
network draws the rest. Dilated convolutions run as matrix products, because PyTorch's own are
several times slower on a CPU. The weights file is the user's own; none is part of this app.
"""
import ctypes
import math
import os
from pathlib import Path
import time

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F
import torchaudio

from backend.audio_controls import apply_gain, normalize_controls

RATE, HOP, WINDOW = 48000, 480, 2048
LOOKAHEAD = 3                       # frames the voice waits, to hear what comes next
DELAY = (1+LOOKAHEAD)*HOP           # samples the output lags behind the input
WIDTH, WIDE, NARROW, BANDS = 384, 160, 80, 96
COARSE, FINE, HARMONICS = 32, 8, 8  # samples per step in each stage; phase harmonics given as hints
NOISE, FINE_NOISE = 2, 8
PITCH_LOW, PITCH_BINS, PITCH_STEP = 55., 200, 12*math.log2(1000/90)/199
MARKERS = (b'coarse_hint.weight', b'fine_noise.weight', b'extra_gru.weight_ih_l0')


def is_small_model(value):
    """Tell the format from the parameter names near the start of the file, without unpickling it."""
    path = Path(value or '').expanduser()
    if path.suffix.lower() != '.pt':
        return False
    try:
        with path.open('rb') as file:
            head = file.read(65536)
    except OSError:
        return False
    return head[:2] == b'PK' and all(name in head for name in MARKERS)


class Block(nn.Module):
    """A gated dilated convolution over the past, one frame at a time."""
    def __init__(self, width, dilation, cond):
        super().__init__()
        self.width, self.dilation, self.pad = width, dilation, 2*dilation
        self.dw = nn.Conv1d(width, 2*width, 3, dilation=dilation)
        self.film = nn.Conv1d(cond, 2*width, 1)
        self.mix = nn.Conv1d(width, width, 1)

    def prepare(self):
        w = self.dw.weight
        self.taps = torch.cat([w[:, :, 0], w[:, :, 1], w[:, :, 2]], 1).T.contiguous()
        self.film_in, self.film_bias = self.film.weight[:, :, 0].T.contiguous(), (self.film.bias+self.dw.bias)[None]
        self.mix_in, self.mix_bias = self.mix.weight[:, :, 0].T.contiguous(), self.mix.bias[None]

    def forward(self, h, cond, past):
        """h: steps x width. cond: frames x channels."""
        steps, d = len(h), self.dilation
        x = torch.cat([past, h])
        y = torch.cat([x[:steps], x[d:d+steps], h], 1)@self.taps
        c = torch.addmm(self.film_bias, cond, self.film_in)
        a, b = (y.view(len(c), -1, 2*self.width)+c[:, None]).view(steps, -1).split(self.width, 1)
        return h+torch.addmm(self.mix_bias, torch.tanh(a).mul_(torch.sigmoid(b)), self.mix_in), x[-self.pad:]


class SmallModel(nn.Module):
    device_name = 'CPU'
    source_format = 'Small causal model / FP32 CPU'

    def __init__(self, path=None):
        super().__init__()
        lags = torch.arange(100, 800, 4)
        self.lags = lags
        size, hints = 100+len(lags)+1, 2*HARMONICS+NOISE
        self.norm = nn.BatchNorm1d(size, affine=False)
        self.inp = nn.Linear(size, WIDTH)
        self.gru = nn.ModuleList(nn.GRU(WIDTH, WIDTH, batch_first=True) for _ in range(3))
        self.ln = nn.ModuleList(nn.LayerNorm(WIDTH) for _ in range(3))
        self.pitch = nn.Linear(WIDTH, PITCH_BINS)
        self.f0_in = nn.Linear(1, WIDTH)
        self.filters = nn.Sequential(nn.Linear(WIDTH, WIDTH), nn.SiLU(), nn.Linear(WIDTH, BANDS))
        self.extra_ln, self.extra_gru = nn.LayerNorm(WIDTH), nn.GRU(WIDTH, WIDTH, batch_first=True)
        self.extra_out = nn.Linear(WIDTH, WIDTH, bias=False)
        self.coarse_in, self.coarse_hint = nn.Conv1d(WIDTH, WIDE, 1), nn.Conv1d(hints, WIDE, 1)
        self.coarse = nn.ModuleList(Block(WIDE, d, WIDTH) for d in (1, 3, 9, 27)*2)
        self.fine_in, self.fine_hint = nn.Conv1d(WIDE, NARROW, 1), nn.Conv1d(hints+FINE, NARROW, 1)
        self.fine = nn.ModuleList(Block(NARROW, d, WIDE) for d in (1, 3, 9, 27, 1, 3))
        self.fine_noise = nn.Conv1d(FINE_NOISE, NARROW, 1, bias=False)
        self.dec = nn.ConvTranspose1d(NARROW, 1, 2*FINE, FINE, bias=False)

        self.hann, self.synth = torch.hann_window(WINDOW), torch.hann_window(2*HOP)
        self.mel = torchaudio.functional.melscale_fbanks(WINDOW//2+1, 40, 7600, 100, RATE, 'slaney', 'slaney')
        self.low = (torch.arange(WINDOW+1)*RATE/(2*WINDOW) < 1200).float()
        # Filter bands evenly spaced in mel, interpolated to every FFT bin; they fade out above 2 kHz.
        f = torch.arange(WINDOW//2+1)*RATE/WINDOW
        mel = 2595*torch.log10(1+f/700)
        position = mel/mel[-1]*(BANDS-1)
        i = position.floor().long().clamp(max=BANDS-2)
        spread = torch.zeros(WINDOW//2+1, BANDS)
        spread[torch.arange(len(f)), i] = 1-(position-i)
        spread[torch.arange(len(f)), i+1] = position-i
        self.spread = spread.T
        self.rolloff = -math.log(10)/20*24*torch.log2((f/2000).clamp(min=1))
        self.fold = torch.zeros(WINDOW)
        self.fold[0] = self.fold[WINDOW//2] = 1
        self.fold[1:WINDOW//2] = 2
        self.harmonics = torch.arange(1, HARMONICS+1)[:, None]*2*math.pi
        self.ramp = torch.arange(1, HOP+1)/HOP
        self.bins = torch.arange(PITCH_BINS)
        if path is not None:
            self.load(path)
        self.eval().requires_grad_(False)
        for block in (*self.coarse, *self.fine):
            block.prepare()
        self.reset()

    def load(self, path):
        path = Path(path).expanduser()
        if not path.is_file():
            raise ValueError(f'声のモデルが見つかりません: {path}')
        try:
            weights = torch.load(path, map_location='cpu', weights_only=True)
            self.load_state_dict(weights)
        except Exception as error:
            raise ValueError('この小型モデルは読み込めません。ファイルが壊れているか、対応していない版です。') from error
        if not all(torch.isfinite(value).all() for value in weights.values() if value.is_floating_point()):
            raise ValueError('小型モデルの重みに異常な値があります。')

    def reset(self):
        self.s = dict(audio=torch.zeros(1, WINDOW-HOP), h=[torch.zeros(1, 1, WIDTH) for _ in self.gru], extra=torch.zeros(1, 1, WIDTH),
                      hz=300., phase=0., pulse=torch.zeros(HOP), track=torch.zeros(HOP), low=torch.zeros(WINDOW-HOP), tail=torch.zeros(FINE),
                      coarse=[torch.zeros(b.pad, WIDE) for b in self.coarse], fine=[torch.zeros(b.pad, NARROW) for b in self.fine])

    def analyse(self, x):
        frame = x.unfold(-1, WINDOW, HOP)*self.hann
        power = torch.fft.rfft(frame).abs().square()
        # Low-passed autocorrelation shows the pitch period directly.
        acf = torch.fft.irfft(torch.fft.rfft(frame, 2*WINDOW).abs().square()*self.low)
        acf = acf[..., self.lags]/(acf[..., :1]+1e-4)
        return torch.cat([(power@self.mel+1e-6).log(), acf, (power.sum(-1, keepdim=True)+1e-6).log()], -1)

    def own_pitch(self, y):
        """Weighted mean around the strongest bin, in Hz."""
        logits = self.pitch(y)
        near = (self.bins-logits.argmax(-1, keepdim=True)).abs() <= 4
        p = logits.masked_fill(~near, -1e9).softmax(-1)
        return float(PITCH_LOW*2**((p*self.bins).sum(-1)*PITCH_STEP/12))

    def hint(self, phase, step):
        angle = phase[None, step-1::step]*self.harmonics
        return torch.cat([angle.sin(), angle.cos(), torch.randn(NOISE, angle.shape[1])])

    @torch.inference_mode()
    def frame(self, audio, shift):
        """480 new samples in, 480 out."""
        s = self.s
        x = torch.cat([s['audio'], audio[None]], 1)
        s['audio'] = x[:, HOP:]
        y = self.inp(self.norm(self.analyse(x).transpose(1, 2)).transpose(1, 2))
        for i, (gru, ln) in enumerate(zip(self.gru, self.ln)):
            o, s['h'][i] = gru(ln(y), s['h'][i])
            y = y+o
        pitch = min(1100., max(50., self.own_pitch(y)*2**(shift/12)))
        o, s['extra'] = self.extra_gru(self.extra_ln(y), s['extra'])
        y = y+self.extra_out(o)
        hidden = y+self.f0_in(y.new_tensor([[[math.log2(pitch/300)]]]))
        before = s['hz']
        phase = ((s['phase']+(before+(pitch-before)*self.ramp).double().div(RATE).cumsum(0)) % 1).float()
        s['hz'], s['phase'] = pitch, float(phase[-1])
        # Steady lows: a band-limited pulse train through one minimum-phase filter per frame.
        half, count = phase*math.pi, math.floor(20000/max(before, pitch))
        sine = torch.sin(half)
        near = sine.abs() < 1e-4
        pulse = torch.where(near, 2.*count, torch.sin((2*count+1)*half)/torch.where(near, 1., sine)-1)/math.sqrt(count)/1.4
        spectrum = torch.fft.rfft(torch.cat([s['pulse'], pulse])*self.synth, WINDOW)
        s['pulse'] = pulse
        gain = (12*torch.tanh(self.filters(hidden)[0, 0]/12))@self.spread+self.rolloff
        minimum_phase = torch.exp(torch.fft.rfft(torch.fft.irfft(gain, WINDOW)*self.fold))
        low = torch.fft.irfft(spectrum*minimum_phase, WINDOW)
        low[:WINDOW-HOP] += s['low']
        s['low'], low = low[HOP:], low[:HOP]
        # The lows are one frame behind, so the phase hints wait for them.
        phase, s['track'] = s['track'], phase
        cond = hidden[0]
        h = self.coarse_in(cond.T[None])[0].T+self.coarse_hint(self.hint(phase, COARSE)[None])[0].T
        for i, block in enumerate(self.coarse):
            h, s['coarse'][i] = block(h, cond, s['coarse'][i])
        k = F.silu(h)
        h = self.fine_in(k.T[None])[0].T.repeat_interleave(COARSE//FINE, 0)
        h = h+self.fine_hint(torch.cat([self.hint(phase, FINE), low.view(-1, FINE).T*4])[None])[0].T
        h = h+self.fine_noise(torch.randn(1, FINE_NOISE, len(h)))[0].T
        for i, block in enumerate(self.fine):
            h, s['fine'][i] = block(h, k, s['fine'][i])
        # Overlap-add of the last layer: each step adds 16 samples, 8 apart.
        o = F.silu(h)@self.dec.weight[:, 0]
        first, second = o[:, :FINE], o[:, FINE:]
        high = first+torch.cat([s['tail'][None], second[:-1]])
        s['tail'] = second[-1]
        return low+high.reshape(-1)


def prioritise_audio_thread():
    """Windows' scheduling class for audio, so a busy game cannot keep this thread waiting. It ends with the thread."""
    if os.name != 'nt':
        return False
    try:
        register = ctypes.WinDLL('avrt').AvSetMmThreadCharacteristicsW
        register.argtypes, register.restype = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_void_p
        return bool(register('Pro Audio', ctypes.byref(ctypes.c_ulong(0))))
    except OSError:
        return False


class SmallPipeline:
    """The same interface as BeatricePipeline, converting 10 ms at a time."""
    rate = input_rate = RATE
    device = pitch_device = 'cpu'
    streaming = True            # state runs from frame to frame, so no block may be skipped
    supports_formant = False
    fixed_lookback_ms = DELAY/48

    def __init__(self, config, notify=lambda message: None, model=None):
        self.set_controls(config)
        self.previous_input_gain, self.previous_output_gain = self.input_gain, self.output_gain
        notify('声のモデルを読み込み中' if model is None else '読み込み済みの声のモデルを使用')
        torch.set_num_threads(1)
        self.model = SmallModel(config.get('beatrice_model', '')) if model is None else model
        self.device_name, self.format = self.model.device_name, self.model.source_format
        self.block = HOP
        self.config = {'block': HOP/RATE}
        self.measured_block = HOP/RATE
        self.stats = {}
        self.reset()

    def set_controls(self, values):
        controls = normalize_controls(values)
        self.pitch = controls['beatrice_pitch']
        self.input_gain, self.output_gain = 10**(controls['input_gain']/20), 10**(controls['gain']/20)

    def reset(self):
        self.model.reset()

    def run_silence(self, frames, stop_event=None):
        times = []
        for _ in range(frames):
            if stop_event is not None and stop_event.is_set():
                break
            started = time.perf_counter()
            self.model.frame(torch.zeros(HOP), self.pitch)
            times.append((time.perf_counter()-started)*1000)
        self.reset()
        return times

    def warmup(self, stop_event):
        times = self.run_silence(60, stop_event)
        if not stop_event.is_set() and float(np.median(times[10:])) > 9:
            raise ValueError('このPCのCPUでは、この声のモデルをリアルタイムに変換できません。他の重いアプリを閉じて、もう一度試してください。')

    def restore_budget(self, block_seconds):
        if block_seconds != self.measured_block:
            raise ValueError('保持した更新間隔が不正です。')
        # A new thread's first conversion takes about 0.1 s; spend it before any sound flows.
        self.run_silence(5)

    def convert(self, audio):
        started = time.perf_counter()
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        if len(audio) != self.block or not np.isfinite(audio).all():
            raise ValueError('10msの有限値の音声ブロックが必要です。')
        source = np.clip(apply_gain(audio, self.previous_input_gain, self.input_gain), -1, 1).astype(np.float32)
        self.previous_input_gain = self.input_gain
        output = apply_gain(self.model.frame(torch.from_numpy(source), self.pitch).numpy(), self.previous_output_gain, self.output_gain)
        self.previous_output_gain = self.output_gain
        if not np.isfinite(output).all():
            raise RuntimeError('生成した音声に非有限値があります。')
        peak = float(np.max(np.abs(output)))
        rms = float(np.sqrt(np.mean(audio*audio)))
        self.stats = dict(ms=(time.perf_counter()-started)*1000, rms=rms, silent=rms<1e-5,
                          clip=int(peak>1.), peak=peak, alignment_ms=0., lookback_ms=self.fixed_lookback_ms)
        return np.clip(output, -1, 1).astype(np.float32)


def pipeline_class(config):
    """The pipeline that fits the chosen voice model file."""
    from backend.direct_gpu import BeatricePipeline
    return SmallPipeline if is_small_model(config.get('beatrice_model', '')) else BeatricePipeline
