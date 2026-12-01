"""Round-trip verified desktop exports from a fresh H2 calculation history."""
import csv
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile

import h5py
import numpy as np
from ase.io import read

from history_restore import PROBE, corrupt, request, run


def main():
    run("cargo", "build", "--locked", "--manifest-path", "src-tauri/Cargo.toml",
        "--example", "history_restore_probe")
    with tempfile.TemporaryDirectory(prefix="reactqm-export-") as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        opt = request('H₂, "伸縮"', optimize=True)
        md = request("H₂ NVE", dynamics={"ensemble": "nve", "steps": 3, "timestep_fs": 0.5,
                                        "temperature_k": 300, "seed": 42})
        for job in (opt, md):
            source = root / "request.json"
            source.write_text(json.dumps(job), encoding="utf-8")
            run(PROBE, "calculate", workspace, source)
        run(PROBE, "vibrations", workspace, opt["job_id"])
        with sqlite3.connect(workspace / "jobs.sqlite3") as db:
            ids = [row[0] for row in db.execute("SELECT id FROM jobs ORDER BY sequence DESC")]
        assert len(ids) == 3 and ids[1:] == [md["job_id"], opt["job_id"]]
        results = workspace / "jobs"
        csv_path = root / "results.csv"
        run(PROBE, "export", workspace, "csv", csv_path, *ids)
        with csv_path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert [row["job_id"] for row in rows] == ids
        assert [row["workflow"] for row in rows] == ["harmonic_analysis", "molecular_dynamics", "optimization"]
        assert rows[2]["name"] == opt["document"]["name"]
        assert rows[1]["ensemble"] == "nve" and float(rows[1]["timestep_fs"]) == 0.5
        assert rows[2]["method"] == "RHF" and rows[2]["basis_or_model"] == "sto-3g"
        summary = json.loads((results / ids[0] / "result.json").read_bytes())
        assert float(rows[0]["energy_hartree"]) == summary["energy_hartree"]
        assert json.loads(rows[0]["ir_intensities_km_mol"]) == summary["vibrations"]["ir_intensities_km_mol"]
        xyz = root / "structures.xyz"
        run(PROBE, "export", workspace, "xyz", xyz, *ids)
        structures = read(xyz, index=":", format="xyz")
        assert len(structures) == len(ids)
        for job_id, atoms in zip(ids, structures, strict=True):
            assert atoms.get_chemical_symbols() == ["H", "H"]
            with h5py.File(results / job_id / "result.h5") as artifact:
                np.testing.assert_allclose(atoms.positions, artifact["coordinates"][:], rtol=0, atol=1e-10)
        run(PROBE, "export", workspace, "trajectory", xyz, md["job_id"])
        trajectory = read(xyz, index=":", format="xyz")
        with h5py.File(results / md["job_id"] / "result.h5") as artifact:
            np.testing.assert_array_equal([atoms.positions for atoms in trajectory], artifact["dynamics/positions_angstrom"][:])
        assert "time_fs=1.5" in xyz.read_text()

        # The last item is damaged, so a partially written CSV would look valid.
        original = csv_path.read_bytes()
        receipt = corrupt(results / ids[-1], "coordinates", None, "unit")
        with sqlite3.connect(workspace / "jobs.sqlite3") as db:
            db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, ids[-1]))
        failed = subprocess.run([PROBE, "export", workspace, "csv", csv_path, *ids], capture_output=True)
        assert failed.returncode != 0 and b"artifact_invalid" in failed.stderr
        assert csv_path.read_bytes() == original
        print("PASS: checked CSV, XYZ, NVE frames and atomic rejection of a re-sealed invalid result")


if __name__ == "__main__":
    main()
