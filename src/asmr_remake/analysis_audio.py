"""Channel linkage and reproducible alternate ASR inputs. No reference subtitles."""
from __future__ import annotations

import numpy as np
from scipy import ndimage, signal

from .common import SR


def highpass(x: np.ndarray, freq: float) -> np.ndarray:
    return signal.sosfiltfilt(signal.butter(4, freq, fs=SR, btype="highpass", output="sos"),
                              x, axis=0).astype("f")


def db(power: np.ndarray | float) -> np.ndarray:
    return 10 * np.log10(np.maximum(1e-14, power))


def link(x: np.ndarray) -> np.ndarray:
    """Blend the stronger ear preferentially without abrupt switches."""
    if x.ndim == 1:
        return x
    if len(x) < 90:
        return x.mean(axis=1)
    stride = 240
    q = highpass(x, 250)[::4].astype("f8")
    avg = ndimage.uniform_filter1d(q*q, round(SR*.032/4), axis=0, mode="nearest")
    level = db(avg[::stride // 4])
    ild = ndimage.gaussian_filter1d(level[:, 0]-level[:, 1], 6, mode="nearest")
    left = np.interp(np.arange(len(x)) / stride, np.arange(len(ild)), .5+.49*np.tanh(ild/9.))
    return (left*x[:, 0] + (1-left)*x[:, 1]).astype("f")


def prepare_guide(x: np.ndarray) -> tuple[np.ndarray, float, float]:
    """Keep low voices unless pressure noise dominates below the speech band."""
    if len(x) < SR // 10:
        raise ValueError("A segment shorter than 100 ms cannot be isolated reliably")
    voice = highpass(x, 225)
    ratio = float(db((x.astype('f8')**2).mean())-db((voice.astype('f8')**2).mean()))
    cutoff = float(np.interp(ratio,[1.,5.,14.,22.],[44.,68.,143.,178.]))
    return highpass(x,cutoff), cutoff, ratio


def asr_views(x: np.ndarray, v: np.ndarray) -> dict[str, np.ndarray]:
    """Independent views preserve directional speech and quiet whispered consonants."""
    near = link(v)
    physical = link(x)
    mixed = highpass(.72*near + .28*physical, 160.)
    return {"voice": near, "ambient": highpass(physical, 225.), "balanced": mixed}


def asr_audio(y: np.ndarray, emphasis: bool = True) -> np.ndarray:
    y = signal.resample_poly(y, 1, 3).astype("f8")
    scale = float(np.max(np.abs(y)))
    if scale <= 1e-9:
        return np.zeros(len(y),dtype="f")
    if emphasis:
        # Gently lift whispered consonants, do not normalize a silent gap to speech.
        avg = np.maximum(ndimage.uniform_filter1d(y*y, 2560),0.)
        y /= (np.sqrt(avg)+.024*scale)**.52
    return (y*(.82/np.max(abs(y)))).astype("f")
