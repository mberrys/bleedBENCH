"""Content class of a strip, measured from its ground truth (label side only).

The class drives the A6 thresholds and the flat-colour drift metric in
`harness.metrics`. It is computed from GT, so it is never an input to a filler.
"""
from __future__ import annotations

import cv2
import numpy as np

from .colour import srgb_to_lab
from .harness.metrics import dilate

BAND = 64

# Thresholds on local statistics of the trim band next to the seam plus the GT ring.
CLASS_T = {"flat_std": 3.0, "flat_edge": 0.005, "grad_edge": 0.02, "texture_edge": 0.12}


def _known_band(img: np.ndarray, unknown: np.ndarray, width: int = BAND) -> np.ndarray:
    """Known pixels within `width` px of the unknown region."""
    return dilate(unknown, width) & ~unknown


def _stats(rgb: np.ndarray, region: np.ndarray, unknown: np.ndarray | None = None) -> dict:
    """Colour and texture over `region`, with gradient stats kept off the seam.

    The unknown band is zeroed in an input canvas, so a Sobel window centred on a pixel next
    to it reads black and reports a false edge on a flat tile. Excluding the 1 px seam border
    from the gradient and Canny means keeps `grad_mean` and `edge_density` about the content.
    """
    if not region.any():
        return {"grad_mean": 0.0, "color_var": 0.0, "edge_density": 0.0,
                "near_white": 0.0, "local_entropy": 0.0, "local_contrast": 0.0}
    lab = srgb_to_lab(rgb)
    L = lab[..., 0]
    gx = cv2.Sobel(L, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(L, cv2.CV_64F, 0, 1, ksize=3)
    grad = np.hypot(gx, gy) / 8.0
    edges = cv2.Canny(np.clip(L * 2.55, 0, 255).astype(np.uint8), 40, 120) > 0
    core = region & ~dilate(unknown, 1) if unknown is not None else region
    if not core.any():
        core = region
    px = rgb[region].astype(np.float64)
    hist = np.histogram(L[region], bins=32, range=(0, 100))[0].astype(np.float64)
    p = hist / max(1.0, hist.sum())
    ent = float(-(p[p > 0] * np.log2(p[p > 0])).sum())
    return {
        "grad_mean": float(grad[core].mean()),
        "color_var": float(px.std(0).max()),
        "edge_density": float(edges[core].mean()),
        "near_white": float((L[region] > 95).mean()),
        "local_entropy": ent,
        "local_contrast": float(np.percentile(L[region], 95) - np.percentile(L[region], 5)),
    }


def classify(st: dict, t: dict = CLASS_T) -> str:
    if st["color_var"] < t["flat_std"] and st["edge_density"] < t["flat_edge"]:
        return "flat"
    if st["edge_density"] >= t["texture_edge"]:
        return "texture"
    if st["edge_density"] < t["grad_edge"]:
        return "gradient"
    return "structure"


def label_content_class(gt: np.ndarray, unknown: np.ndarray, scored: np.ndarray) -> str:
    """Class from GT (known band + GT ring). Label side only."""
    return classify(_stats(gt, _known_band(gt, unknown) | scored, unknown))
