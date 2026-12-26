"""
Reads audio files: how long they are (seconds: the formats FL Studio loads and exports) and how
loud a WAV is (measure). FL Studio isn't needed.
"""
import math
import struct
from pathlib import Path
from typing import NamedTuple

import numpy as np

# --- Length --------------------------------------------------------------------
MP3_RATES = (44100, 48000, 32000)  # MPEG 1; MPEG 2 has half, 2.5 a quarter
MP3_KBPS = {  # by (MPEG 1?, layer)
    (True, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (True, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (True, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (False, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (False, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (False, 3): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
WAVPACK_RATES = (6000, 8000, 9600, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 64000, 88200, 96000, 192000)
TAIL = 70_000  # bytes read from an Ogg file's end: more than its longest page

def riff_chunks(file, order="<"):
    """(id, where its data starts, size) of each chunk after a RIFF or FORM header"""
    end = file.seek(0, 2)
    at = 12
    while at + 8 <= end:
        file.seek(at)
        name, size = struct.unpack(order + "4sI", file.read(8))
        yield name, at + 8, min(size, end - at - 8)  # a file still being written has no sizes yet
        at += 8 + size + size % 2

def wav_seconds(file):
    rate = None
    for name, at, size in riff_chunks(file):
        if name == b"fmt ":
            file.seek(at + 8)
            rate = struct.unpack("<I", file.read(4))[0]  # bytes a second
        elif name == b"data" and rate:
            return size / rate

def aiff_seconds(file):
    for name, at, _ in riff_chunks(file, ">"):
        if name == b"COMM":
            file.seek(at)
            frames, exponent, mantissa = struct.unpack(">xxIxxHQ", file.read(18))
            return frames / math.ldexp(mantissa, (exponent & 0x7FFF) - 16383 - 63)  # an 80-bit float

def flac_seconds(file):
    file.seek(18)
    packed = int.from_bytes(file.read(8), "big")  # rate 20 bits, channels 3, sample size 5, samples 36
    return (packed & (1 << 36) - 1) / (packed >> 44)

def ogg_seconds(file):
    head = file.read(100)
    opus, vorbis = head.find(b"OpusHead"), head.find(b"\x01vorbis")
    if opus < 0 and vorbis < 0:
        return None
    rate = 48000 if opus >= 0 else struct.unpack_from("<I", head, vorbis + 12)[0]
    file.seek(max(0, file.seek(0, 2) - TAIL))
    tail = file.read()
    return struct.unpack_from("<q", tail, tail.rindex(b"OggS") + 6)[0] / rate

def wavpack_seconds(file):
    samples, flags = struct.unpack("<I8xI", file.read(28)[12:])
    return samples / WAVPACK_RATES[flags >> 23 & 15]

def boxes(file, at, end):
    """(name, where its data starts, its end) of each MP4 box in a range"""
    while at + 8 <= end:
        file.seek(at)
        size, name = struct.unpack(">I4s", file.read(8))
        start = at + 8
        if size == 1:
            size, start = struct.unpack(">Q", file.read(8))[0], at + 16
        size = size or end - at  # 0: up to the end
        if size < 8:
            return
        yield name, start, min(at + size, end)
        at += size

def mp4_seconds(file):
    for name, start, end in boxes(file, 0, file.seek(0, 2)):
        if name == b"moov":
            for name, start, _ in boxes(file, start, end):
                if name == b"mvhd":
                    file.seek(start)
                    data = file.read(32)
                    scale, length = struct.unpack_from(">IQ" if data[0] else ">II", data, 20 if data[0] else 12)
                    return length / scale

class Mp3Frame(NamedTuple):
    samples: int
    rate: int
    kbps: int
    info: int  # where in it a header that counts the frames would be
    size: int  # bytes

def mp3_frame(data, at):
    """The Mp3Frame whose header is at data[at], or None"""
    bits = int.from_bytes(data[at:at + 4], "big")
    version, layer, rate, kbps = bits >> 19 & 3, 4 - (bits >> 17 & 3), bits >> 10 & 3, bits >> 12 & 15
    if bits >> 21 != 0x7FF or version == 1 or layer == 4 or rate == 3 or kbps in (0, 15):
        return None
    first, mono, padded = version == 3, bits >> 6 & 3 == 3, bits >> 9 & 1
    samples = 384 if layer == 1 else 576 if layer == 3 and not first else 1152
    rate = MP3_RATES[rate] >> (0 if first else 1 if version == 2 else 2)
    kbps = MP3_KBPS[first, layer][kbps - 1]
    slot = 4 if layer == 1 else 1  # bytes its size is a multiple of
    return Mp3Frame(samples, rate, kbps, 4 + ((17 if mono else 32) if first else (9 if mono else 17)),
                    (samples * kbps * 125 // rate // slot + padded) * slot)

def mp3_seconds(file):
    head, start = file.read(10), 0
    if head[:3] == b"ID3":  # its size: 4 x 7 bits
        start = 10 + sum((byte & 0x7F) << shift for byte, shift in zip(head[6:10], (21, 14, 7, 0)))
    end = file.seek(0, 2)
    file.seek(start)
    data = file.read(TAIL)
    for at in range(len(data) - 4):
        frame = mp3_frame(data, at)
        if frame and mp3_frame(data, at + frame.size):  # another one follows: not just bytes that look like one
            break
    else:
        return None
    info = at + frame.info
    if data[info:info + 4] in (b"Xing", b"Info") and data[info + 7] & 1:  # it counts the frames
        return struct.unpack_from(">I", data, info + 8)[0] * frame.samples / frame.rate
    return (end - start - at) * 8 / (frame.kbps * 1000)

FORMATS = (  # (first bytes, those at 8, how to read its length)
    (b"RIFF", b"WAVE", wav_seconds), (b"FORM", b"AIFF", aiff_seconds), (b"FORM", b"AIFC", aiff_seconds),
    (b"fLaC", b"", flac_seconds), (b"OggS", b"", ogg_seconds), (b"wvpk", b"", wavpack_seconds))

def seconds(path):
    """An audio file's length, by what it holds, not its name. ValueError if it isn't one this knows
    (WAV, AIFF, FLAC, Ogg Vorbis or Opus, WavPack, M4A, MP3) or it's empty."""
    with open(path, "rb") as file:
        head = file.read(12)
        file.seek(0)
        read = next((read for first, eighth, read in FORMATS if head.startswith(first) and head[8:].startswith(eighth)),
                    mp4_seconds if head[4:8] == b"ftyp" else mp3_seconds)
        try:
            length = read(file)
        except (struct.error, ValueError, IndexError, ArithmeticError):
            length = None
    if not length or length < 0:
        raise ValueError(f"{Path(path).name} isn't an audio file this can read, or it's empty.")
    return length

# --- Loudness ------------------------------------------------------------------
BLOCK = 10  # s filtered at once
RUN_IN = 1  # s before each block, so its start hears what came before (the filters ring for about 0.2 s)
SILENT = -120.0  # dB shown for silence
MAX_STEPS = 400

def wav_format(file):
    """(numpy type (None for 24-bit), channels, sample rate, where the samples start, frames)"""
    kind = None
    for name, at, size in riff_chunks(file):
        if name == b"fmt ":
            file.seek(at)
            data = file.read(min(size, 40))
            code, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", data)
            if code == 0xFFFE:  # "extensible": the real code comes later
                code = struct.unpack_from("<H", data, 24)[0]
            kind = {(1, 8): "u1", (1, 16): "<i2", (1, 24): None, (1, 32): "<i4", (3, 32): "<f4", (3, 64): "<f8"}.get(
                (code, bits), "")
        elif name == b"data" and kind != "" and data:
            return kind, channels, rate, at, size // (channels * bits // 8)
    raise ValueError("Only WAV files with plain samples can be measured.")

def samples(file, layout, first, last):
    """Frames first to last as floats (full scale 1), a row per channel"""
    kind, channels, _, start, _ = layout
    width = 3 if kind is None else np.dtype(kind).itemsize
    file.seek(start + first * channels * width)
    raw = np.frombuffer(file.read((last - first) * channels * width), dtype="u1" if kind is None else kind)
    if kind is None:
        parts = raw.reshape(-1, 3).astype("i4")
        values = ((parts[:, 0] << 8 | parts[:, 1] << 16 | parts[:, 2] << 24) >> 8) / 2 ** 23
    elif kind == "u1":
        values = (raw.astype("f8") - 128) / 128
    else:
        values = raw / (1 if kind[1] == "f" else 2 ** (8 * width - 1))
    return values.reshape(-1, channels).T

def k_weighting(rate, size):
    """How much the loudness standard (ITU-R BS.1770) counts each frequency of an FFT of size samples:
    its two filters, a treble boost and a bass cut"""
    z = np.exp(-2j * np.pi * np.fft.rfftfreq(size))
    k, q = math.tan(math.pi * 1681.974450955533 / rate), 0.7071752369554196
    high = 10 ** (3.999843853973347 / 20)
    band = high ** 0.4996667741545416
    shelf = ((high + band * k / q + k * k) + 2 * (k * k - high) * z + (high - band * k / q + k * k) * z ** 2) / (
        (1 + k / q + k * k) + 2 * (k * k - 1) * z + (1 - k / q + k * k) * z ** 2)
    k, q = math.tan(math.pi * 38.13547087602444 / rate), 0.5003270373238773
    a0 = 1 + k / q + k * k
    cut = (1 - z) ** 2 / (1 + 2 * (k * k - 1) / a0 * z + (1 - k / q + k * k) / a0 * z ** 2)
    return shelf * cut

def decibels(power):
    return round(10 * math.log10(power), 1) + 0.0 if power > 10 ** (SILENT / 10) else SILENT

def loudness(tenths):
    """LUFS from the weighted power (channels added up) of each 0.1 s, or None under 0.4 s"""
    if len(tenths) < 4:
        return None
    power = np.convolve(tenths, np.ones(4) / 4, "valid")  # 0.4 s blocks, a new one every 0.1 s
    level = lambda p: -0.691 + 10 * np.log10(np.maximum(p, 1e-20))
    heard = power[level(power) > -70]
    if not len(heard):
        return SILENT
    heard = heard[level(heard) > level(heard.mean()) - 10]
    return round(float(level(heard.mean())), 1)

def measure(path, start=0.0, end=None, step=None):
    """A WAV's level between two times (s): {"seconds", "peak_db" (highest sample, 0 = full scale),
    "lufs" (integrated loudness; left out under 0.4 s), "clipped" (samples at or over full scale, if any)};
    step: also "levels", the RMS dB of each step s."""
    with open(path, "rb") as file:
        if file.read(12)[8:] != b"WAVE":
            raise ValueError("Only WAV files can be measured.")
        layout = kind, channels, rate, _, frames = wav_format(file)
        first, last = round(start * rate), frames if end is None else min(round(end * rate), frames)
        if not 0 <= first < last:
            raise ValueError(f"start and end are times in the file (0 to {frames / rate:.2f} s), start first.")
        per_step = None if step is None else max(1, round(step * rate))
        if per_step and (last - first) / per_step > MAX_STEPS:
            raise ValueError(f"That's over {MAX_STEPS} steps: a longer step, or a shorter part.")
        bits = 24 if kind is None else 8 * np.dtype(kind).itemsize
        top = 1.0 if kind and kind[1] == "f" else 1 - 1.5 / 2 ** (bits - 1)  # full scale, or the highest sample
        tenth = rate // 10
        size = (BLOCK + RUN_IN) * 10 * tenth
        weights = k_weighting(rate, size)
        peak, clipped, tenths, levels = 0.0, 0, [], []
        for at in range(first, last, BLOCK * 10 * tenth):
            before = min(RUN_IN * 10 * tenth, at)
            stop = min(at + BLOCK * 10 * tenth, last)
            sound = samples(file, layout, at - before, stop)
            heard = np.abs(sound[:, before:])
            peak, clipped = max(peak, float(heard.max())), clipped + int((heard >= top).sum())
            weighted = np.fft.irfft(np.fft.rfft(sound, size) * weights, size)[:, before:before + stop - at]
            whole = weighted.shape[1] // tenth * tenth
            tenths += list((weighted[:, :whole] ** 2).reshape(channels, -1, tenth).mean(axis=2).sum(axis=0))
        if per_step:
            for at in range(first, last, per_step):
                levels.append(decibels(float((samples(file, layout, at, min(at + per_step, last)) ** 2).mean())))
    lufs = loudness(np.array(tenths))
    return {"seconds": round((last - first) / rate, 2), "peak_db": decibels(peak ** 2),
            **({} if lufs is None else {"lufs": lufs}), **({"clipped": clipped} if clipped else {}),
            **({"levels": levels} if per_step else {})}
