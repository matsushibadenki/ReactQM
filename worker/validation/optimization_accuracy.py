"""Phase 2 numerical checks for queued closed- and open-shell HF/DFT structure optimizations."""
import csv
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

import h5py
import numpy as np
from ase import units
from pyscf import dft, gto, lib, scf
from scipy.optimize import minimize, minimize_scalar
from scipy.spatial.distance import pdist

from history_restore import PROBE, SETTINGS, corrupt, request, run
from reactqm_worker.hdf5_validation import validate


def diatomic(bond):
    return np.array([[0., 0., 0.], [0., 0., bond]])


def water(bond, angle):
    half = np.deg2rad(angle / 2)
    x, z = bond * np.sin(half), bond * np.cos(half)
    return np.array([[0., 0., 0.], [x, 0., z], [-x, 0., z]])


def methane(bond):
    directions = np.array([[0, 0, 0], [1, 1, 1], [-1, -1, 1], [-1, 1, -1], [1, -1, -1]])
    return bond * directions / np.sqrt(3.)


def reference_scf(numbers, positions, charge, spin, settings):
    molecule = gto.M(atom=list(zip(numbers, positions, strict=True)), unit="Angstrom",
                     basis=settings["basis"], spin=spin, charge=charge, verbose=0)
    solver = {"RHF": scf.RHF, "UHF": scf.UHF, "RKS": dft.RKS, "UKS": dft.UKS}[settings["method"]](molecule)
    if settings["xc"]:
        solver.xc = settings["xc"]
        solver.grids.level = settings["grid_level"]
    solver.conv_tol = 1e-12
    solver.kernel()
    assert solver.converged
    return solver


def check(root, name, numbers, geometry, parameters, *, method="RHF", charge=0, spin=0, grid=None):
    initial = geometry(*parameters)
    workspace = root / name
    settings = {**SETTINGS, "method": method, "grid_level": grid, "xc": "PBE" if grid else None}

    def energy(positions):
        return reference_scf(numbers, positions, charge, spin, settings).e_tot

    for optimize in (False, True):
        job = request(name, method=method, settings=settings, optimize=optimize)
        job["document"].update(charge=charge, spin=spin)
        job["document"]["atoms"] = [
            {"atomic_number": z, "position_angstrom": xyz.tolist()}
            for z, xyz in zip(numbers, initial, strict=True)
        ]
        input_path = root / "request.json"
        input_path.write_text(json.dumps(job))
        run(PROBE, "calculate", workspace, input_path)
        run(PROBE, "restore", workspace, job["job_id"])
        directory = workspace / "jobs" / job["job_id"]
        result = json.loads((directory / "result.json").read_bytes())
        with h5py.File(directory / "result.h5") as h5:
            positions = h5["coordinates"][:]
            stored_energy = h5["energy"][()]
            forces = -h5["gradient"][:] * units.Hartree / units.Bohr
            assert h5.attrs["charge"] == charge and h5.attrs["multiplicity"] == spin + 1
            assert json.loads(h5.attrs["settings_json"]) == settings
            if grid:
                assert h5["gradient"].attrs["grid_response"]
            if spin:
                assert h5.attrs["spin_squared"] == result["spin_squared"]
        reference_solver = reference_scf(numbers, positions, charge, spin, settings)
        assert abs(reference_solver.e_tot - stored_energy) < 1e-8
        if spin:
            assert abs(reference_solver.spin_square()[0] - result["spin_squared"]) < 1e-6
        if not optimize:
            np.testing.assert_allclose(positions, initial, rtol=0, atol=1e-12)
            # Differentiate energies along every Cartesian coordinate independently.
            step = 1e-4  # angstrom
            numerical = np.empty_like(positions)
            for atom, axis in np.ndindex(positions.shape):
                delta = np.zeros_like(positions)
                delta[atom, axis] = step
                numerical[atom, axis] = (energy(positions - delta) - energy(positions + delta)) * units.Hartree / (2 * step)
            force_error = np.max(np.abs(numerical - forces))
            assert force_error < (2e-5 if grid else 1e-4), (name, force_error)
            if grid or spin:
                reject_mutation(workspace, job["job_id"], "dft_grid" if grid else "spin_multiplicity")
            continue

        # Energy-only optimization in the symmetry coordinates of each fixture.
        if len(parameters) == 1:
            optimum = minimize_scalar(lambda r: energy(geometry(r)), bounds=(0.6, 1.5),
                                      method="bounded", options={"xatol": 1e-7})
            reference = geometry(optimum.x)
        else:
            optimum = minimize(lambda q: energy(geometry(*q)), parameters, method="Nelder-Mead",
                               options={"xatol": 1e-6, "fatol": 1e-12})
            reference = geometry(*optimum.x)
        assert optimum.success
        distance_error = np.max(np.abs(pdist(reference) - pdist(positions)))
        energy_error = abs(optimum.fun - stored_energy)
        assert distance_error < .005 and energy_error < 2e-5, (name, distance_error, energy_error)
        reported = result["optimization"]["max_force_ev_per_angstrom"]
        assert abs(np.linalg.norm(forces, axis=1).max() - reported) < 1e-10 and reported < .05
        csv_path = root / "comparison.csv"
        run(PROBE, "export", workspace, "csv", csv_path, job["job_id"])
        with csv_path.open() as stream:
            row, = csv.DictReader(stream)
        assert row["method"] == method and row["basis_or_model"] == settings["basis"]
        assert int(row["multiplicity"]) == spin + 1 and int(row["charge"]) == charge
        assert row["xc"] == (settings["xc"] or "") and row["grid_level"] == (str(grid) if grid else "")
        assert float(row["max_force_ev_per_angstrom"]) == reported
        assert int(row["optimization_steps"]) == result["optimization"]["steps"]
        print(f"{name}: force component error {force_error:.3g} eV/Å, pair distance error "
              f"{distance_error:.3g} Å, minimum energy difference {energy_error:.3g} Eh", flush=True)

        check_legacy(directory, positions)
        reject_mutation(workspace, job["job_id"], "gradient_direction")


def reject_mutation(workspace, job_id, mutation):
    receipt = corrupt(workspace / "jobs" / job_id, "gradient", None, mutation)
    with sqlite3.connect(workspace / "jobs.sqlite3") as index:
        index.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, job_id))
    run(PROBE, "reject", workspace, job_id)


def check_legacy(source, positions):
    # Exercise the old payload contract without invalidating the catalog fixture.
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        for name in ("input.json", "result.h5"):
            shutil.copyfile(source / name, directory / name)
        result = json.loads((source / "result.json").read_bytes())
        result["optimization"].pop("gradient_sha256")
        (directory / "result.json").write_text(json.dumps(result))
        validate(directory, positions)
        with h5py.File(directory / "result.h5", "r+") as h5:
            h5["gradient"][0, 0] += .01
        try:
            validate(directory, positions)
        except ValueError as error:
            assert "optimization force" in str(error)
        else:
            raise AssertionError("Inconsistent legacy force was accepted")


def main():
    run("cargo", "build", "--locked", "--manifest-path", "src-tauri/Cargo.toml",
        "--example", "history_restore_probe")
    lib.num_threads(1)
    with tempfile.TemporaryDirectory(prefix="reactqm-opt-accuracy-") as temp:
        for fixture in (("H2", [1, 1], diatomic, [1.1]),
                        ("H2O", [8, 1, 1], water, [1.12, 115.]),
                        ("CH4", [6, 1, 1, 1, 1], methane, [1.23])):
            check(Path(temp), *fixture)
        check(Path(temp), "H2+ UHF", [1, 1], diatomic, [1.35], method="UHF", charge=1, spin=1)
        for grid in (3, 5):
            check(Path(temp), f"HF RKS PBE grid {grid}", [1, 9], diatomic, [1.1], method="RKS", grid=grid)
            check(Path(temp), f"O2 UKS PBE grid {grid}", [8, 8], diatomic, [1.35], method="UKS", spin=2, grid=grid)


if __name__ == "__main__":
    main()
