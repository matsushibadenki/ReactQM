"""Compare the desktop CI-NEB → saddle → IRC H + H2 path to energy-only UHF calculations."""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from pathlib import Path

import h5py
import numpy as np
from ase import units
from ase.data import atomic_masses
from pyscf import gto, scf
from scipy.constants import c, physical_constants
from scipy.optimize import minimize_scalar

from history_restore import ROOT, PROBE, SETTINGS, corrupt, request, run
from reactqm_worker.workspace_backup import backup_workspace


def energy(z):
    mol = gto.M(atom=[("H", (0., 0., float(a))) for a in z], unit="Angstrom",
                basis="sto-3g", spin=1, charge=0, verbose=0)
    solver = scf.UHF(mol)
    solver.conv_tol = 1e-12
    result = solver.kernel()
    assert solver.converged
    return result


def calculate(workspace):
    # Slightly different H2 distances give distinguishable forward and reverse barriers.
    start = [[0., 0., z] for z in (-1.57, -.83, 1.57)]
    end = [[0., 0., z] for z in (-1.57, .80, 1.57)]
    job = request("H3 exchange", method="UHF", settings={**SETTINGS, "method": "UHF"},
                  neb={"product": end, "climb": True})
    job["document"].update(spin=1, atoms=[{"atomic_number": 1, "position_angstrom": xyz} for xyz in start])
    input_path = workspace.parent / "request.json"
    input_path.write_text(json.dumps(job))
    run(PROBE, "calculate", workspace, input_path)
    run(PROBE, "transition", workspace, job["job_id"])
    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
        ts, = db.execute("SELECT id FROM jobs WHERE id!=? AND status='succeeded'", (job["job_id"],)).fetchone()
    return job["job_id"], ts


def check_accuracy(workspace, ci, ts):
    output = subprocess.check_output([PROBE, "barriers", workspace, ci, ts])
    comparison = json.loads(output)
    band, saddle = comparison["rows"]
    assert comparison["comparable"] and band["kind"] == "ci_neb" and saddle["status"] == "confirmed"
    directory = workspace / "jobs" / ts
    source = json.loads((directory / "input.json").read_bytes())["transition"]
    report = json.loads((directory / "result.json").read_bytes())["transition"]
    assert report["seed_image"] + 1 == band["peakImage"] and report["source_job"] == ci
    optimum = minimize_scalar(lambda r: energy([-r, 0, r]), bounds=(.8, 1.15),
                              method="bounded", options={"xatol": 1e-8})
    assert optimum.success and .8 < optimum.x < 1.15
    equilibrium = np.array([-optimum.x, 0, optimum.x])
    # Opposite changes in adjacent bond lengths isolate the unstable stretch at the symmetric saddle.
    step = 2e-4
    displacement = step * np.array([1., -2., 1.]) / np.sqrt(6)
    curvature = (energy(equilibrium + displacement) + energy(equilibrium - displacement) - 2 * optimum.fun) / step**2
    assert curvature < 0
    joules = physical_constants["Hartree energy"][0]
    mass = atomic_masses[1] * physical_constants["atomic mass constant"][0]
    imaginary = -np.sqrt(-curvature * joules / (1e-20 * mass)) / (2*np.pi*c*100)
    unstable = [value for value in report["frequencies_cm1"] if value < -20]
    assert len(unstable) == 1 and abs(unstable[0] - imaginary) < 25, (unstable, imaginary)

    endpoints = [energy(np.array(source[key])[:, 2]) for key in ("reactant", "product")]
    kj_mol = joules * physical_constants["Avogadro constant"][0] / 1000
    expected = (optimum.fun - np.array(endpoints)) * kj_mol
    run(PROBE, "restore", workspace, ts)
    assert abs(expected[0] - expected[1]) > 1.
    np.testing.assert_allclose([saddle["forward"], saddle["reverse"]], expected, rtol=0, atol=.05)
    np.testing.assert_allclose(saddle["reactionEnergy"], expected[0] - expected[1], rtol=0, atol=.01)
    with h5py.File(directory / "result.h5") as artifact:
        lengths = np.linalg.norm(np.diff(artifact["coordinates"][:], axis=0), axis=1)
        np.testing.assert_allclose(lengths, optimum.x, rtol=0, atol=.002)
        reached = []
        for direction, branch in zip(("forward", "reverse"), report["branches"], strict=True):
            tip = artifact[f"transition/{direction}"][-1]
            left, right = np.linalg.norm(np.diff(tip, axis=0), axis=1)
            assert min(left, right) < .85 and max(left, right) > 2.0, (left, right)
            reached.append("reactant" if left < right else "product")
            assert branch["converged"] and reached[-1] == branch["match"]
        assert set(reached) == {"reactant", "product"}
    print(f"UHF/STO-3G H3: reference bond {optimum.x:.6f} Å, saddle bonds {lengths} Å; "
          f"imaginary {unstable[0]:.2f} vs curvature {imaginary:.2f} cm^-1; "
          f"forward/reverse {saddle['forward']:.4f}/{saddle['reverse']:.4f} vs {expected} kJ/mol", flush=True)


def reject_damage(workspace, ci, ts):
    for id_, dataset, mutation in [(ci, "neb/energies", "unit"), (ts, "transition/hessian", "hessian_value"),
                                   (ts, "transition/forward", "irc_endpoint"), (ts, "transition/reverse", "irc_middle")]:
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "copy"
            backup_workspace(workspace, copy)
            receipt = corrupt(copy / "jobs" / id_, dataset, None, mutation)
            with sqlite3.connect(copy / "jobs.sqlite3") as db:
                db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, id_))
            # The TS row must verify its parent even when the CI-NEB itself isn't selected.
            cmd = [PROBE, "barriers", copy, ts, ci]
            failed = subprocess.run(cmd, capture_output=True)
            assert failed.returncode and b"artifact_invalid" in failed.stderr, (dataset, failed.stderr)
            with sqlite3.connect(copy / "jobs.sqlite3") as db:
                assert db.execute("SELECT status FROM jobs WHERE id=?", (id_,)).fetchone() == ("corrupt",)

    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "copy"
        backup_workspace(workspace, copy)
        damage_parent(copy, ci)
        failed = subprocess.run([PROBE, "transition", copy, ci], capture_output=True)
        assert failed.returncode and b"artifact_invalid" in failed.stderr
        with sqlite3.connect(copy / "jobs.sqlite3") as db:
            assert db.execute("SELECT count(*) FROM jobs").fetchone() == (2,)
    print("Rejected re-sealed CI-NEB energy units, Hessian, IRC endpoint and intermediate frame.")


def check_legacy(directory):
    from reactqm_worker.hdf5_validation import validate

    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp)
        result = json.loads((directory / "result.json").read_bytes())
        report = result["transition"]
        del report["path_sha256"]
        (copy / "result.json").write_text(json.dumps(result))
        for name in ("input.json", "result.h5"):
            shutil.copyfile(directory / name, copy / name)
        validate(copy, report["positions_angstrom"])
        with h5py.File(copy / "result.h5", "r+") as h5:
            h5["transition/hessian"][1, 1, 2, 2] += .02
        try:
            validate(copy, report["positions_angstrom"])
        except ValueError as error:
            assert "Hessian frequencies" in str(error)
        else:
            raise AssertionError("Accepted inconsistent legacy Hessian")


def check_parent_link(workspace, ci, ts):
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "copy"
        backup_workspace(workspace, copy)
        # Both jobs pass individual restore. The claimed CI-NEB has a different mapped endpoint.
        job = json.loads((copy / "jobs" / ts / "input.json").read_bytes())
        job["job_id"] = str(uuid.uuid4())
        job["transition"]["reactant"][1][2] -= .01
        source = Path(temp) / "request.json"
        source.write_text(json.dumps(job))
        run(PROBE, "calculate", copy, source)
        run(PROBE, "restore", copy, job["job_id"])
        failed = subprocess.run([PROBE, "barriers", copy, ci, job["job_id"]], capture_output=True)
        assert failed.returncode and b"barrier_source" in failed.stderr
    print("Rejected mismatched parent endpoints on two individually valid results.")


def damage_parent(workspace, ci):
    receipt = corrupt(workspace / "jobs" / ci, "neb/energies", None, "unit")
    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
        db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, ci))


def desktop(workspace, ci, ts):
    root = workspace.parent
    run("npm", "run", "build")
    run("cargo", "build", "--manifest-path", "src-tauri/Cargo.toml", "--locked",
        "--features", "custom-protocol", "--bin", "reactqm")
    ax = root / "history-ax"
    run("swiftc", "-module-cache-path", root / "swift-cache", ROOT / "worker/validation/history_restore_ax.swift", "-o", ax)
    output = subprocess.check_output([PROBE, "barriers", workspace, ci, ts])
    row = json.loads(output)["rows"][1]
    # Isolate the TS history row for the shared restore-and-save UI regression.
    from history_restore_ui import check_case
    restored = root / "saddle-restore"
    backup_workspace(workspace, restored)
    with sqlite3.connect(restored / "jobs.sqlite3") as db:
        db.execute("DELETE FROM jobs WHERE id != ?", (ts,))
    result = json.loads((restored / "jobs" / ts / "result.json").read_bytes())
    check_case(restored, ts, "H3 exchange", result["energy_hartree"], "valid", ax)
    for mode in ("barriers", "invalid-barriers"):
        dest = root / mode
        backup_workspace(workspace, dest)
        if mode == "invalid-barriers":
            damage_parent(dest, ci)
        app = subprocess.Popen([PROBE.parents[1] / "reactqm"], cwd=ROOT,
                               env={**os.environ, "REACTQM_DATA_DIR": str(dest)})
        try:
            subprocess.run([ax, str(app.pid), mode, ci[:8], ts[:8], f'{row["forward"]:.2f}',
                            f'{row["reverse"]:.2f}'], check=True, timeout=180)
        finally:
            app.terminate()
            try:
                app.wait(timeout=8)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()
        print("macOS barrier comparison:", mode, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop", action="store_true", help="Also check the native Japanese macOS window")
    args = parser.parse_args()
    run("cargo", "build", "--manifest-path", "src-tauri/Cargo.toml", "--locked", "--example", "history_restore_probe")
    with tempfile.TemporaryDirectory(prefix="reactqm-path-accuracy-") as temp:
        workspace = Path(temp) / "workspace"
        ci, ts = calculate(workspace)
        check_accuracy(workspace, ci, ts)
        reject_damage(workspace, ci, ts)
        check_legacy(workspace / "jobs" / ts)
        check_parent_link(workspace, ci, ts)
        if args.desktop:
            desktop(workspace, ci, ts)


if __name__ == "__main__":
    main()
