"""Page canvas geometry: trim plus a bleed ring on every side.

Conventions: arrays are [H, W, C], origin top-left; the trim rect is (x0, y0, x1, y1)
half-open. A canvas is the trim plus B pixels on every side, so the trim sits at
(B, B, B + W, B + H) inside it.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np

from .config import apron_px, bleed_px

EDGES = ("top", "right", "bottom", "left")
CORNERS = ("tl", "tr", "br", "bl")


@dataclass(frozen=True)
class TrimBox:
    """Half-open pixel rectangle (x0, y0, x1, y1) of the trim inside a page array."""
    x0: int
    y0: int
    x1: int
    y1: int

    @classmethod
    def of(cls, page: np.ndarray) -> "TrimBox":
        """The whole array is the trim."""
        h, w = page.shape[:2]
        return cls(0, 0, w, h)

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0

    def crop(self, page: np.ndarray) -> np.ndarray:
        return page[self.y0:self.y1, self.x0:self.x1]


@dataclass(frozen=True)
class Geometry:
    dpi: int = 300
    b: int = 38            # requested ring (the bleed)
    a: int = 10            # apron: unknown, unscored, outside the bleed
    scored: int | None = None   # V12: scored ring width (<= b); None = b

    @property
    def B(self) -> int:
        return self.b + self.a

    @property
    def s(self) -> int:
        return self.b if self.scored is None else self.scored

    def __post_init__(self) -> None:
        # `s` is read by callers as the effective scored width, so a request wider than the band
        # is clamped here rather than silently overridden inside canvas_masks.
        if self.scored is not None and self.scored > self.b:
            warnings.warn(f"Geometry.scored {self.scored} exceeds the ring b={self.b}; clamping to b",
                          stacklevel=2)
            object.__setattr__(self, "scored", self.b)

    @classmethod
    def at(cls, dpi: int = 300, bleed_in: float = 0.125, scored: int | None = None) -> "Geometry":
        b = bleed_px(dpi, bleed_in)
        return cls(dpi=dpi, b=b, a=apron_px(b), scored=scored)


# --- masks ------------------------------------------------------------------------------------
def canvas_masks(W: int, H: int, g: Geometry, sides: dict | None = None) -> tuple[np.ndarray, np.ndarray]:
    """(unknown, scored) for a page canvas of trim + B on every side.

    unknown = everything outside the trim; scored = trim dilated by s (Chebyshev) minus trim,
    i.e. the ring including the corner squares. The apron (outer B - s) is unknown, unscored.
    sides: optional per-edge scored widths (V12 is per edge); each is capped at g.s.
    A corner square then spans its two arms' widths (left/right width x top/bottom width).
    """
    B = g.B
    # g.s <= b <= B by construction; clamp sides to [0, g.s] so no slice starts before the canvas.
    s = {e: g.s if sides is None else max(0, min(sides[e], g.s)) for e in EDGES}
    unk = np.ones((H + 2 * B, W + 2 * B), bool)
    unk[B:B + H, B:B + W] = False
    sc = np.zeros_like(unk)
    sc[B - s["top"]:B + H + s["bottom"], B - s["left"]:B + W + s["right"]] = True
    sc &= unk
    return unk, sc


def rot(arr: np.ndarray, r: int) -> np.ndarray:
    """Rotate counter-clockwise by r degrees (multiple of 90); content and mask together."""
    return np.ascontiguousarray(np.rot90(arr, k=(r // 90) % 4, axes=(0, 1)))


def unrot(arr: np.ndarray, r: int) -> np.ndarray:
    return rot(arr, (360 - r) % 360)

