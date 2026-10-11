"""Shared comfort evaluation (M2).

ComfortEvaluator is the sole owner of discomfort exposure integration and
continuous out-of-band duration (contract v0.1). Comfort references are fixed
per person and never move with DR targets.
"""
from .evaluator import (
    ComfortEvaluator,
    ComfortSegment,
    PersonComfortProfile,
)

__all__ = [
    "ComfortEvaluator",
    "ComfortSegment",
    "PersonComfortProfile",
]
