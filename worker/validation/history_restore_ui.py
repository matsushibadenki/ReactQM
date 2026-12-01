"""Exercise desktop history restoration through the native macOS window."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

import h5py
import numpy as np

from history_restore import (
    ROOT, PROBE, SUITES, build_probes, corrupt, fixture_workspaces, mutation_targets, parse_suite, run,
)
from reactqm_worker.workspace_backup import backup_workspace


def save_failure(workspace, job_id, name, outcome, ax, pid, error):
    artifact_dir = os.environ.get("REACTQM_UI_ARTIFACT_DIR")
    if artifact_dir:
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
    report = Path(tempfile.mkdtemp(prefix="reactqm-history-ui-failure-", dir=artifact_dir))
    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
        state = db.execute("SELECT status,error FROM jobs WHERE id=?", (job_id,)).fetchone()
    (report / "failure.json").write_text(json.dumps({
        "job_id": job_id, "name": name, "case": outcome, "catalog_state": state,
        "error": str(error),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    for log in (workspace / "desktop.log", workspace / "automation.log",
                workspace / "jobs" / job_id / "worker.log"):
        if log.is_file():
            shutil.copyfile(log, report / log.name)
    with (report / "screen-ax.txt").open("wb") as stream:
        try:
            subprocess.run([ax, str(pid), "dump"], stdout=stream, stderr=subprocess.STDOUT,
                           timeout=12, check=True)
        except (OSError, subprocess.SubprocessError) as capture_error:
            stream.write(f"\nCapture failed: {capture_error}\n".encode())
    print(f"macOS history UI failure saved to {report}", file=sys.stderr, flush=True)


def check_captured_neb_images(directory, name, positions):
    from PIL import Image
    from scipy.ndimage import label

    # The selected H is the large gold sphere in the test window. Scrolling moves it
    # vertically, so compare horizontal positions for this fixed-camera, linear path.
    centers = {}
    for step, number in enumerate((1, 5, 3, 2, 4, 1, 3)):
        with Image.open(Path(directory) / f"{name}-{step}-{number}.png") as screenshot:
            red, green, blue = np.asarray(screenshot.convert("RGB"), dtype=np.int16).transpose(2, 0, 1)
        regions, count = label((red > 100) & (red > green + 11) & (green > blue + 30))
        assert count, f"No highlighted atom in {name} image {number}"
        sizes = np.bincount(regions.ravel())[1:]
        largest = int(sizes.argmax())
        assert sizes[largest] > 50, (name, number, sizes[largest])
        x = np.nonzero(regions == largest + 1)[1].mean()
        if number in centers:
            assert abs(centers[number] - x) < 2, (name, number, centers[number], x)
        centers[number] = x

    # The five HDF5 frames have distinct positions along z, which projects onto
    # the screen's x axis at the default oblique camera angle.
    order = np.argsort(positions[:, 1, 2])
    steps = np.diff([centers[int(index) + 1] for index in order])
    assert np.all(steps > 2) or np.all(steps < -2), (name, centers)
    print(f"{name} selected H, screen x in image order: " +
          ", ".join(f"{centers[n]:.1f}" for n in range(1, 6)) + " px", flush=True)


def check_case(workspace, job_id, name, energy, outcome, ax):
    executable = PROBE.parents[1] / "reactqm"
    env = {**os.environ, "REACTQM_DATA_DIR": str(workspace)}
    with (workspace / "desktop.log").open("wb") as log:
        app = subprocess.Popen([executable], cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            with (workspace / "automation.log").open("wb") as log:
                mode = "valid" if outcome == "valid" else "invalid"
                expected_labels = []
                if mode == "valid":
                    result = json.loads((workspace / "jobs" / job_id / "result.json").read_bytes())
                    if result.get("neb"):
                        mode = "neb"
                        with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                            # Atom 2 is the transferring H in both real core fixtures.
                            frames = [{"position": xyz.tolist(), "energy": float(energy), "force": float(force)}
                                      for xyz, energy, force in zip(h5["neb/positions"][:, 1],
                                          h5["neb/energies"][:], np.linalg.norm(h5["neb/forces"][:], axis=2).max(axis=1),
                                          strict=True)]
                        expected_labels.append(json.dumps(frames))
                    if report := result.get("vibrations"):
                        mode = "vibrations"
                        if "ir_intensities_km_mol" in report and report["frequencies_cm1"][0] > 0:
                            intensity = f'{report["ir_intensities_km_mol"][0]:,.3f}'.rstrip("0").rstrip(".")
                            expected_labels.append(f"IR強度 · {intensity} km/mol")
                automation = subprocess.run(
                    [ax, str(app.pid), mode, name, *expected_labels],
                    cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=150,
                )
            print((workspace / "automation.log").read_text(errors="replace"), end="", flush=True)
            automation.check_returncode()
            deadline = time.monotonic() + 10
            saved = workspace / "workspace.json"
            while not saved.exists() and time.monotonic() < deadline:
                time.sleep(.1)
            project = json.loads(saved.read_bytes())["project"]
            with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                status = db.execute("SELECT status,error FROM jobs WHERE id=?", (job_id,)).fetchone()
            if outcome == "valid":
                result = project["calculation"]
                assert status == ("succeeded", None) and result["job_id"] == job_id
                assert result["energy_hartree"] == energy
                if result.get("neb"):
                    # The UI left the middle image selected when saving the project.
                    with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                        saved_positions = [atom["position_angstrom"] for atom in project["document"]["atoms"]]
                        positions = h5["neb/positions"][:]
                        np.testing.assert_array_equal(saved_positions, positions[0])
                    if directory := os.environ.get("REACTQM_NEB_CAPTURE_DIR"):
                        check_captured_neb_images(directory, name, positions)
            else:
                assert status == ("corrupt", "artifact_invalid")
                assert project["document"]["name"] == "H₂O" and project.get("calculation") is None
        except Exception as error:
            try:
                save_failure(workspace, job_id, name, outcome, ax, app.pid, error)
            except Exception as capture_error:
                print(f"Could not save failure diagnostics: {capture_error}", file=sys.stderr)
            raise
        finally:
            if app.poll() is None:
                app.terminate()
                try:
                    app.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    app.kill()
                    app.wait()


def repeat_count(text):
    count = int(text)
    if not 1 <= count <= 100:
        raise ValueError("repeat must be between 1 and 100")
    return count


def configure(parser):
    parser.add_argument("--repeat", type=repeat_count, default=1, help="Repeat the complete selected suite")
    parser.add_argument("--neb-only", action="store_true", help="Generate and check the two core NEB fixtures")
    parser.add_argument("--mace-reference-only", action="store_true", help="Only run MACE DFT reference results")


def main():
    if sys.platform != "darwin":
        raise SystemExit("This suite requires a logged-in macOS desktop")
    args = parse_suite(__doc__, configure, allow_all=True)
    if args.neb_only and args.suite != "core":
        raise SystemExit("--neb-only requires the core suite")
    if args.mace_reference_only and args.suite != "mace":
        raise SystemExit("--mace-reference-only requires the mace suite")
    build_probes(args.suite)
    run("npm", "run", "tauri", "--", "build", "--debug", "--no-bundle")
    with tempfile.TemporaryDirectory(prefix="reactqm-history-ui-") as temporary:
        root = Path(temporary)
        ax = root / "history-restore-ax"
        run("swiftc", "-module-cache-path", root / "swift-cache",
            ROOT / "worker/validation/history_restore_ax.swift", "-o", ax)
        suites = tuple(SUITES) if args.suite == "all" else (args.suite,)
        workspaces = []
        for suite in suites:
            for source, label in fixture_workspaces(suite, neb_only=args.neb_only):
                # Preserve a sealed source after the fixture generator cleans up its workspace.
                saved = root / f"fixture-{len(workspaces)}"
                backup_workspace(source, saved)
                workspaces.append((saved, label))
        for iteration in range(1, args.repeat + 1):
            print(f"macOS history UI sweep {iteration}/{args.repeat}: {args.suite}", flush=True)
            check_workspaces(workspaces, root, ax, args.mace_reference_only)


def check_workspaces(workspaces, root, ax, reference_only=False):
    selected = 0
    for source, label in workspaces:
        with sqlite3.connect(source / "jobs.sqlite3") as db:
            jobs = db.execute("SELECT id,name FROM jobs WHERE status='succeeded' ORDER BY sequence").fetchall()
        if not jobs:
            raise RuntimeError(f"No successful fixtures in {label}")
        for job_id, name in jobs:
            result = json.loads((source / "jobs" / job_id / "result.json").read_bytes())
            if reference_only and result.get("mace_reference") is None:
                continue
            selected += 1
            dataset, report = mutation_targets(result)
            mutations = ["report" if report else "unit"]
            if result.get("optimization", {}).get("gradient_sha256"):
                mutations.append("gradient_direction")
            if label == "core" and name == "hf":
                mutations += ["shape", "value", "nonfinite"]
            for outcome in ("valid", *mutations):
                with tempfile.TemporaryDirectory(dir=root) as case:
                    workspace = Path(case) / "workspace"
                    backup_workspace(source, workspace)
                    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                        # Make the case unambiguous even when several runs share the same name.
                        db.execute("DELETE FROM jobs WHERE id != ?", (job_id,))
                        if outcome != "valid":
                            receipt = corrupt(workspace / "jobs" / job_id, dataset, report, outcome)
                            db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, job_id))
                    check_case(workspace, job_id, name, result["energy_hartree"], outcome, ax)
                    decision = result.get(report or "", {}).get("policy_v1", {}).get("decision")
                    detail = f" / {decision}" if decision else ""
                    print(f"macOS history UI: {label} / {name}{detail}: {outcome} passed", flush=True)
    if not selected:
        raise RuntimeError("No matching completed history fixtures")


if __name__ == "__main__":
    main()
