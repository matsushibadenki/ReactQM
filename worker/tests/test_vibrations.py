import tempfile
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path

import h5py
import numpy as np
from pyscf import gto, scf
from scipy.constants import atomic_mass, c, physical_constants

from reactqm_worker.calculation import atomic_json, calculate
from reactqm_worker.hdf5_validation import validate
from test_calculation import request


def stretch_from_energies(distance, charge=0, spin=0):
    def energy(r):
        molecule = gto.M(atom=[("H", [0, 0, 0]), ("H", [0, 0, r])], basis="sto-3g",
                         charge=charge, spin=spin, verbose=0)
        solver = scf.UHF(molecule) if spin else scf.RHF(molecule)
        return solver.kernel(), molecule.atom_mass_list(isotope_avg=True)[0]

    delta = 0.0001
    center, mass = energy(distance)
    curvature = (energy(distance + delta)[0] - 2 * center + energy(distance - delta)[0]) / delta**2
    force_constant = curvature * physical_constants["Hartree energy"][0] * 1e20
    return np.sqrt(force_constant / (mass * atomic_mass / 2)) / (2 * np.pi * c * 100)


class HarmonicModesTests(unittest.TestCase):
    def test_h2_stretch_and_checked_playback(self):
        job = request()
        job["vibration_source"] = str(uuid.uuid4())
        coordinates = [atom["position_angstrom"] for atom in job["document"]["atoms"]]
        distance = coordinates[1][2]

        wavenumber = stretch_from_energies(distance)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            atomic_json(directory / "input.json", job)
            report = calculate(job, directory, lambda _: None)["vibrations"]
            np.testing.assert_allclose(report["frequencies_cm1"], [wavenumber], rtol=1e-5)
            self.assertLess(report["ir_intensities_km_mol"][0], 1e-10)
            validate(directory, coordinates)
            frames = np.fromfile(directory / "trajectory.bin", dtype="<f8").reshape(24, 2, 3)
            np.testing.assert_allclose(frames[0], coordinates, atol=1e-10)
            np.testing.assert_allclose((frames[6] + frames[18]) / 2, coordinates, atol=1e-10)
            self.assertAlmostEqual(np.linalg.norm(frames[6, 0] - coordinates[0]), 0.15)
            with h5py.File(directory / "result.h5", "r+") as artifact:
                artifact["vibrations/modes"][0, 0, 2] *= 1.1
            with self.assertRaisesRegex(ValueError, "modes or Hessian"):
                validate(directory, coordinates)

    def test_unoccupied_beta_channel_uses_saved_gradient_step(self):
        job = request()
        job.update(method="UHF", vibration_source=str(uuid.uuid4()), settings={
            "method": "UHF", "basis": job["basis"], "xc": None, "grid_level": None,
            "max_cycle": job["max_cycle"], "conv_tol": job["conv_tol"],
        })
        job["document"].update(charge=1, spin=1)
        job["document"]["atoms"][1]["position_angstrom"][2] = 1.05
        coordinates = [atom["position_angstrom"] for atom in job["document"]["atoms"]]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            atomic_json(directory / "input.json", job)
            report = calculate(job, directory, lambda _: None)["vibrations"]
            self.assertEqual(report["gradient_difference_step_bohr"], 0.001)
            np.testing.assert_allclose(report["frequencies_cm1"],
                                       [stretch_from_energies(1.05, charge=1, spin=1)], rtol=1e-5)
            validate(directory, coordinates)

    def test_lih_absolute_ir_intensity_and_legacy_restore(self):
        job = request()
        job["vibration_source"] = str(uuid.uuid4())
        distance = 1.6  # angstrom
        job["document"]["atoms"] = [
            {"atomic_number": 3, "position_angstrom": [0, 0, 0]},
            {"atomic_number": 1, "position_angstrom": [0, 0, distance]},
        ]
        coordinates = [atom["position_angstrom"] for atom in job["document"]["atoms"]]

        # Independent diatomic reference. Move only H along the bond; for
        # neutral LiH translation has no effect on the molecular dipole.
        def dipole(r):
            mol = gto.M(atom=[("Li", (0, 0, 0)), ("H", (0, 0, r))], basis="sto-3g", verbose=0)
            mf = scf.RHF(mol)
            mf.conv_tol = 1e-12
            mf.kernel()
            self.assertTrue(mf.converged)
            return mf.dip_moment(unit="Debye", verbose=0)[2], mol.atom_mass_list(isotope_avg=True)

        delta = 0.0002
        plus, masses = dipole(distance + delta)
        minus, _ = dipole(distance - delta)
        reduced_mass = np.prod(masses) / sum(masses)
        # 42.255 km/mol per (debye/angstrom)^2/amu.
        reference = 42.255 * ((plus - minus) / (2 * delta))**2 / reduced_mass
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            atomic_json(directory / "input.json", job)
            result = calculate(job, directory, lambda _: None)
            intensity, = result["vibrations"]["ir_intensities_km_mol"]
            self.assertGreater(intensity, 1)
            np.testing.assert_allclose(intensity, reference, rtol=0.002)
            validate(directory, coordinates)
            with h5py.File(directory / "result.h5", "r+") as artifact:
                artifact["vibrations/infrared/dipoles_minus_plus"][0, 0, 2] += 0.01
            with self.assertRaisesRegex(ValueError, "Inconsistent IR"):
                validate(directory, coordinates)
            with h5py.File(directory / "result.h5", "r+") as artifact:
                del artifact["vibrations/infrared"]
            with self.assertRaisesRegex(ValueError, "infrared"):
                validate(directory, coordinates)
            del result["vibrations"]["ir_intensities_km_mol"]
            atomic_json(directory / "result.json", result)
            validate(directory, coordinates)

    def test_displaced_scf_failure_keeps_checked_modes(self):
        job = request()
        job["vibration_source"] = str(uuid.uuid4())
        coordinates = [atom["position_angstrom"] for atom in job["document"]["atoms"]]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            atomic_json(directory / "input.json", job)
            with patch.object(scf.hf.SCF, "as_scanner") as factory:
                factory.return_value.converged = False
                report = calculate(job, directory, lambda _: None)["vibrations"]
            self.assertEqual(report["ir_error"], "not_converged")
            self.assertNotIn("ir_intensities_km_mol", report)
            self.assertEqual(len(report["frequencies_cm1"]), 1)
            validate(directory, coordinates)
