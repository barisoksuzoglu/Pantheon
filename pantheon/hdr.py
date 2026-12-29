"""HDR → SDR conversion for phone footage (iPhone HLG / Dolby Vision 8.4, HDR10 PQ).

The ffmpeg builds Pantheon ships have no zscale or libplacebo, so the whole conversion (transfer curve, highlight
roll-off, BT.2020 → BT.709 colours) is baked into a 3D LUT that ffmpeg's own `lut3d` filter applies. The curve was
tuned on real iPhone footage to match what Apple's converter (avconvert) makes of the same frames.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

HDR_TRANSFERS = {"arib-std-b67": "HLG", "smpte2084": "PQ"}
SIZE = 65
PEAK_NITS = 1000.0
WHITE_NITS = 500.0       # exposure anchor of the roll-off curve
GAMMA = 2.4              # SDR display curve (BT.1886)


def is_hdr(info: dict) -> bool:
    """info: media.video_info()"""
    return (info.get("color_transfer") or "") in HDR_TRANSFERS


def convert(rgb, transfer: str):
    """HDR R'G'B' (BT.2020, 0-1, last axis) → SDR R'G'B' (BT.709, 0-1)."""
    import numpy as np
    x = np.asarray(rgb, np.float64)
    if transfer == "arib-std-b67":
        a, b, c = 0.17883277, 0.28466892, 0.55991073
        scene = np.where(x <= 0.5, x * x / 3, (np.exp((x - c) / a) + b) / 12)
        y = (scene @ np.array([0.2627, 0.6780, 0.0593]))[..., None]
        light = scene * np.maximum(y, 1e-9) ** 0.2                           # HLG system gamma 1.2 at 1000 nits
    elif transfer == "smpte2084":
        m1, m2, c1, c2, c3 = 0.1593017578125, 78.84375, 0.8359375, 18.8515625, 18.6875
        p = np.clip(x, 0, 1) ** (1 / m2)
        light = np.minimum((np.maximum(p - c1, 0) / (c2 - c3 * p)) ** (1 / m1) * 10000 / PEAK_NITS, 1.0)
    else:
        raise ValueError(f"not an HDR transfer: {transfer}")
    n = light * PEAK_NITS / WHITE_NITS
    m = np.maximum(n.max(axis=-1, keepdims=True), 1e-9)                      # on the largest channel: hue is kept
    peak = PEAK_NITS / WHITE_NITS
    n = n * (1 / (1 + m * (peak - 1) / peak))                                # 1:1 in shadows, exactly 1.0 at peak
    to709 = np.array([[1.660491, -0.587641, -0.072850], [-0.124550, 1.132900, -0.008349],
                      [-0.018151, -0.100579, 1.118730]])
    return np.clip(n @ to709.T, 0, 1) ** (1 / GAMMA)


def _lut_file(transfer: str) -> Path:
    """The LUT as a .cube file in the temp folder, made once. Written atomically: two recordings may ask at once."""
    import numpy as np
    path = Path(tempfile.gettempdir()) / f"pantheon-hdr-v2-{os.getpid()}-{HDR_TRANSFERS[transfer].lower()}.cube"
    if path.exists() and path.stat().st_size:
        return path
    g = np.linspace(0, 1, SIZE)
    b, gr, r = np.meshgrid(g, g, g, indexing="ij")                           # .cube order: red changes fastest
    with np.errstate(all="ignore"):        # numpy on Apple Silicon raises false alarms in matmul; checked below
        out = convert(np.stack([r, gr, b], -1).reshape(-1, 3), transfer)
    if not np.isfinite(out).all():
        raise RuntimeError("the HDR conversion table came out broken")
    fd, tmp = tempfile.mkstemp(suffix=".cube", dir=path.parent)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(f"LUT_3D_SIZE {SIZE}\n")
        np.savetxt(f, out, fmt="%.6f")
    os.replace(tmp, path)
    return path


def _escape(path: Path) -> str:
    """A path inside a quoted ffmpeg filter option (Windows drive colons, apostrophes in user names)."""
    return "'" + path.as_posix().replace(":", "\\:").replace("'", "'\\\\\\''") + "'"


def sdr_filter(info: dict) -> str | None:
    """ffmpeg filter chain that turns this source into SDR BT.709, or None when it already is SDR."""
    if not is_hdr(info):
        return None
    lut = _escape(_lut_file(info["color_transfer"]))
    return ("scale=in_color_matrix=bt2020nc:in_range=auto:out_range=pc:flags=accurate_rnd+full_chroma_int,"
            f"format=gbrp10le,lut3d=file={lut}:interp=tetrahedral,"
            "sidedata=mode=delete,setparams=color_primaries=bt709:color_trc=bt709,"
            "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int,format=yuv420p,"
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709")
