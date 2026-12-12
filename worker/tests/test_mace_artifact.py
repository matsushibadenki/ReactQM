"""Storage contract tests independent of the optional inference environment."""
import json
from pathlib import Path
import tempfile
import unittest

import h5py
import numpy as np

from reactqm_worker.hdf5_validation import validate
from reactqm_worker.mace_potential import CHECKPOINT_SHA256, MEDIUM_SHA256, diagnostics
from test_calculation import request


class MaceArtifactTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        job = request()
        job.update(method="MACE-OFF23", basis="small")
        self.coordinates = [atom["position_angstrom"] for atom in job["document"]["atoms"]]
        self.report = {
            "checkpoint_sha256": CHECKPOINT_SHA256, "torch_version": "fixture", "ase_version": "fixture",
            "energy_ev": -1., "forces_ev_per_angstrom": [[1., 0., 0.], [-1., 0., 0.]],
        }
        (self.root / "input.json").write_text(json.dumps(job))
        with h5py.File(self.root / "result.h5", "w") as h5:
            h5.attrs.update(schema_version=1, job_id=job["job_id"], input_sha256=job["input_hash"],
                            torch_version="fixture", ase_version="fixture", mace_version="fixture")
            h5.create_dataset("coordinates", data=self.coordinates).attrs["unit"] = "angstrom"
            h5.create_dataset("energy", data=-1.).attrs["unit"] = "eV"
            h5.create_dataset("forces", data=self.report["forces_ev_per_angstrom"]).attrs["unit"] = "eV/angstrom"

    def check(self):
        # Change both copies together so this also tests recomputation.
        if "diagnostics" in self.report:
            with h5py.File(self.root / "result.h5", "r+") as h5:
                h5.attrs["diagnostics_json"] = json.dumps(self.report["diagnostics"])
        (self.root / "result.json").write_text(json.dumps({"mace": self.report, "engine_version": "fixture"}))
        validate(self.root, self.coordinates)

    def test_legacy_and_small_only(self):
        self.check()
        self.report["diagnostics"] = diagnostics([1, 1], self.coordinates)
        self.check()
        with h5py.File(self.root / "result.h5", "r+") as h5:
            h5.attrs["schema_version"] = 2
        self.check()
        self.report["diagnostics"]["minimum_ratio"] -= .01
        with self.assertRaisesRegex(ValueError, "distance ratio"):
            self.check()

    def test_medium_forces_required_only_in_new_dual_model_files(self):
        gap = {"checkpoint_sha256": MEDIUM_SHA256, "atom": 1,
               "max_force_ev_per_angstrom": 1., "rms_force_ev_per_angstrom": np.sqrt(.5)}
        self.report["diagnostics"] = diagnostics([1, 1], self.coordinates, gap)
        self.check()
        with h5py.File(self.root / "result.h5", "r+") as h5:
            h5.attrs["schema_version"] = 2
        with self.assertRaisesRegex(ValueError, "medium forces"):
            self.check()
        with h5py.File(self.root / "result.h5", "r+") as h5:
            h5.create_dataset("medium_forces", data=[[1., 0., 0.], [0., 0., 0.]]).attrs["unit"] = "eV/angstrom"
        self.check()
        for key, value in (("atom", 0), ("rms_force_ev_per_angstrom", .3), ("max_force_ev_per_angstrom", 2.)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "force disagreement"):
                self.report["diagnostics"]["disagreement"] = {**gap, key: value}
                self.check()
