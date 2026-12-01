"""Exercise the desktop grid-pair queue and history comparison with real calculations."""
import json
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import h5py
import numpy as np
from ase import units

from history_restore import PROBE, SETTINGS, corrupt, request, run, sha256
from reactqm_worker.workspace_backup import backup_workspace


def calculate(workspace, name, atoms, *, method="RKS", level=3, charge=0, spin=0, **overrides):
    settings = {**SETTINGS, "method": method, "xc": "PBE", "grid_level": level, **overrides}
    job = request(name, method=method, basis=settings["basis"], settings=settings)
    job["document"].update(charge=charge, spin=spin, atoms=[
        {"atomic_number": z, "position_angstrom": list(xyz)} for z, xyz in atoms
    ])
    source = workspace.parent / "request.json"
    source.write_text(json.dumps(job))
    run(PROBE, "calculate", workspace, source)
    return job["job_id"]


def compare(workspace, first, second, *, error=None):
    result = subprocess.run([PROBE, "grids", workspace, first, second], capture_output=True, text=True)
    if error:
        assert result.returncode and error in result.stderr, result
        return
    result.check_returncode()
    return json.loads(result.stdout)


def real_pair(workspace, source):
    run(PROBE, "other-grid", workspace, source)
    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
        other, = db.execute("SELECT id FROM jobs ORDER BY sequence DESC LIMIT 1").fetchone()
    report = compare(workspace, other, source)
    assert report == compare(workspace, source, other)
    inputs = []
    values = []
    for expected_level, job_id in zip([3, 5], report["ids"], strict=True):
        directory = workspace / "jobs" / job_id
        job = json.loads((directory / "input.json").read_bytes())
        assert job["settings"].pop("grid_level") == expected_level
        inputs.append(job)
        with h5py.File(directory / "result.h5") as h5:
            values.append((h5["energy"][()], h5["gradient"][:]))
    for key in ("document", "settings", "remote_port", "input_hash"):
        assert inputs[0].get(key) == inputs[1].get(key)
    (e3, g3), (e5, g5) = values
    differences = np.linalg.norm((g5 - g3) * units.Hartree / units.Bohr, axis=1)
    np.testing.assert_array_equal(report["energies"], [e3, e5])
    assert report["differenceHartree"] == e5 - e3
    np.testing.assert_allclose([report["maxForceDifference"], report["rmsForceDifference"]],
                               [max(differences), np.sqrt(np.mean(differences**2))], rtol=1e-7, atol=1e-13)
    assert np.isclose(differences[report["atomNumber"] - 1], max(differences), rtol=1e-8, atol=1e-13)
    print(f'{report["formula"]}: E5 − E3 = {e5-e3:.8g} Eh, max |ΔF| = {max(differences):.8g} eV/Å', flush=True)
    return other


def legacy_provenance(workspace, first, other):
    # Use the pre-digest result schema on a copy of a genuine calculation.
    copy = workspace.parent / "legacy"
    backup_workspace(workspace, copy)
    directory = copy / "jobs" / first
    result_path = directory / "result.json"
    result = json.loads(result_path.read_bytes())
    del result["dft_gradient"]
    result_path.write_text(json.dumps(result))
    completion = directory / "completion.json"
    receipt = json.loads(completion.read_bytes())
    for response, error in [(True, None), (False, "grid_conditions"), (None, "grid_provenance")]:
        with h5py.File(directory / "result.h5", "r+") as h5:
            attrs = h5["gradient"].attrs
            if response is None:
                del attrs["grid_response"]
            else:
                attrs["grid_response"] = response
        for entry in receipt["artifacts"]:
            if entry["name"] in ("result.h5", "result.json"):
                path = directory / entry["name"]
                entry.update(bytes=path.stat().st_size, sha256=sha256(path))
        completion.write_text(json.dumps(receipt))
        with sqlite3.connect(copy / "jobs.sqlite3") as db:
            db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (sha256(completion), first))
        compare(copy, first, other, error=error)
    run(PROBE, "restore", copy, first)


def main():
    run("cargo", "build", "--manifest-path", "src-tauri/Cargo.toml", "--locked", "--example", "history_restore_probe")
    with tempfile.TemporaryDirectory(prefix="reactqm-grid-pair-") as temp:
        workspace = Path(temp) / "workspace"
        atoms = [(8, (0., 0., 0.)), (1, (.91, 0., .53)), (1, (-.82, .13, .66))]
        first = calculate(workspace, "Water", atoms)
        other = real_pair(workspace, first)
        legacy_provenance(workspace, first, other)
        compare(workspace, first, first, error="grid_pair")
        changed = calculate(workspace, "Water", atoms, level=5, xc="PBE0")
        compare(workspace, first, changed, error="grid_conditions")
        moved = calculate(workspace, "Water", [*atoms[:2], (1, (-.82, .13, .67))], level=5)
        compare(workspace, first, moved, error="grid_geometry")
        compare(workspace, other, moved, error="grid_pair")
        ion = calculate(workspace, "Hydrogen ion", [(1, (0., 0., 0.)), (1, (0., 0., 1.05))],
                        method="UKS", level=5, charge=1, spin=1)
        real_pair(workspace, ion)
        receipt = corrupt(workspace / "jobs" / other, "gradient", None, "gradient_direction")
        with sqlite3.connect(workspace / "jobs.sqlite3") as db:
            db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, other))
        compare(workspace, first, other, error="artifact_invalid")
        with sqlite3.connect(workspace / "jobs.sqlite3") as db:
            assert db.execute("SELECT status FROM jobs WHERE id=?", (other,)).fetchone() == ("corrupt",)
        print("Passed grid comparison, reverse selection, incompatible pairs and resealed sign-reversed gradient.")


if __name__ == "__main__":
    main()
