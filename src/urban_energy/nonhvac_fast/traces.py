"""Frozen trajectory I/O independent of the load generator."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .behavior import WET
from .compiler import ACTIVITIES
from .ledger import obligation_balance


@dataclass
class Traces:
    ids: tuple
    start_date: str
    private_meter_w: np.ndarray
    private_gain_w: np.ndarray
    occupancy: np.ndarray
    sleeping: np.ndarray
    wet_w: np.ndarray
    cycles: np.ndarray
    metadata: dict
    activities: np.ndarray
    appliance_sha256: str

    @classmethod
    def read(cls, path):
        folder = Path(path)
        with np.load(folder / "traces.npz", allow_pickle=False) as data:
            if tuple(data["wet_channels"]) != WET or tuple(data["activity_names"]) != ACTIVITIES:
                raise ValueError("incompatible non-HVAC channels")
            arrays = {
                k: data[k]
                for k in (
                    "private_meter_w",
                    "private_gain_w",
                    "occupancy",
                    "sleeping",
                    "wet_w",
                    "cycles",
                    "activities",
                )
            }
            metadata = json.loads((folder / "household_metadata.json").read_text())
            return cls(
                tuple(map(str, data["ids"])),
                str(data["start_date"]),
                **arrays,
                metadata=metadata,
                appliance_sha256=str(data["appliance_sha256"]),
            )

    @property
    def boundary_jobs(self):
        return self.cycles[self.cycles["start"] < 0]

    def obligation_balance(self, elapsed_s=None):
        return obligation_balance(self.cycles, elapsed_s=elapsed_s, wet_w=self.wet_w)

    def write(self, path):
        folder = Path(path)
        folder.mkdir(parents=True, exist_ok=True)
        np.savez(
            folder / "traces.npz",
            **{k: v for k, v in vars(self).items() if k != "metadata"},
            wet_channels=WET,
            activity_names=ACTIVITIES,
        )
        (folder / "household_metadata.json").write_text(json.dumps(self.metadata, allow_nan=False))
