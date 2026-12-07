"""Inference-time label isolation.

`store.LabelStore` refuses to open while `BLEEDBENCH_INFERENCE=1`. `sealed()` sets that flag for
the duration of a filler call, so an in-process filler that reaches for ground truth fails loudly
instead of scoring against it. The judge opens its own label store before the seal, and a filler
only receives the trim content. This is a tripwire, not a sandbox: a filler that already holds a
store handle, or reads _private/ directly, is still in process. `judge.SubprocessFiller` runs a
filler in its own process, which inherits the flag.
"""
from __future__ import annotations

import contextlib
import os

FLAG = "BLEEDBENCH_INFERENCE"


@contextlib.contextmanager
def sealed():
    """Set BLEEDBENCH_INFERENCE for the duration of a method call, then restore it."""
    prev = os.environ.get(FLAG)
    os.environ[FLAG] = "1"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(FLAG, None)
        else:
            os.environ[FLAG] = prev
