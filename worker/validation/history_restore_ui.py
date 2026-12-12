"""Exercise desktop history restoration through the native macOS window."""
from contextlib import contextmanager
import json
import math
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
    workflow_mutations,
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


def solution_path_evidence(directory):
    inputs = json.loads((directory / "input.json").read_bytes())["solution_path"]
    with h5py.File(directory / "result.h5") as h5:
        path = h5["solution_path"]
        meta = json.loads(path.attrs["report_json"])
        gas = np.array(inputs["baseline"]["energies_hartree"])
        gas_barriers = (gas[2] - gas[:2]) * 2625.499639
        branches = []
        for name, branch in zip(("forward", "reverse"), meta["saddle"]["branches"], strict=True):
            frames = path[f"saddle/irc_{name}"]
            branches.append({"length": len(frames), "match": branch["match"],
                             "hydrogen": frames[[0, 1, len(frames) - 1], -1].tolist()})
        return {"gas": gas_barriers.tolist(),
                "solution": [meta["electronic_barriers_kj_mol"][d] for d in ("forward", "reverse")],
                "branches": branches}


def thermal_evidence(directory):
    from pyscf.data import nist

    with h5py.File(directory / "result.h5") as h5:
        group = h5["thermochemistry"]
        meta = group.attrs
        totals = {}
        missing = []
        for role in ("reactant", "product", "saddle"):
            attrs = group[role].attrs
            if "gibbs_hartree" not in attrs:
                missing.append(role)
                totals[role] = {}
                continue
            total = {"zpe": attrs["electronic_hartree"] + attrs["zpe_hartree"], "gas": attrs["gibbs_hartree"]}
            if "pcm_model" in meta:
                total["pcm"] = attrs["solvated_electronic_hartree"] + (total["gas"] - attrs["electronic_hartree"])
            totals[role] = total
        rows = {}
        for kind in ("zpe", "gas", *(["pcm"] if "pcm_model" in meta else [])):
            rows[kind] = [
                (totals["saddle"][kind] - totals[side][kind]) * nist.HARTREE2J * nist.AVOGADRO / 1000
                if kind in totals["saddle"] and kind in totals[side] else None for side in ("reactant", "product")
            ]
        return {"temperature": meta["temperature_kelvin"], "state": meta.get("standard_state", "atmosphere"),
                "quasi": "entropy_model" in meta, "model": meta.get("pcm_model"), "medium": meta.get("pcm_solvent"),
                "missing": missing, "rows": rows}


def stoichiometry_evidence(directory):
    from scipy.constants import Avogadro, R, physical_constants

    with h5py.File(directory / "result.h5") as h5:
        report = json.loads(h5["stoichiometry/report_json"][()])
    temperature = report["temperature_kelvin"]
    reactants, products = report["reactants"], report["products"]
    reactant_count, product_count = (sum(term["coefficient"] for term in side) for side in (reactants, products))
    reactant_g, product_g = (math.fsum(term["coefficient"] * term["corrections"]["gibbs_hartree"]
                                      for term in side) for side in (reactants, products))
    factor = physical_constants["Hartree energy"][0] * Avogadro / 1000
    shift = R * temperature / 1000 * math.log(1000 * R * temperature / 101325)
    reaction = (product_g - reactant_g) * factor
    rows = {"反応 ΔG": [reaction, reaction + (product_count - reactant_count) * shift]}
    for label, total, count in (("正方向 ΔG‡", reactant_g, reactant_count), ("逆方向 ΔG‡", product_g, product_count)):
        if report["saddle"] is None:
            rows[label] = [None, None]
        else:
            barrier = (report["saddle"]["corrections"]["gibbs_hartree"] - total) * factor
            rows[label] = [barrier, barrier + (1 - count) * shift]
    sides = [" + ".join(f'{term["coefficient"]} × {term["name"]}' for term in side) for side in (reactants, products)]
    model = "Grimme quasi-RRHO" if report["quasi_rrho"] else "RRHO"
    return {"conditions": f"{temperature:g} K · {model}", "equation": " → ".join(sides),
            "counts": f"化学量論係数の合計 · {reactant_count} → {product_count}",
            "shift": f"化学種1 molあたりの補正 · {shift:.2f} kJ/mol",
            "rows": {label: [f"{value:,.2f}" if value is not None else "—" for value in pair]
                     for label, pair in rows.items()}}


def refinement_evidence(directory):
    from scipy.constants import Avogadro, physical_constants

    with h5py.File(directory / "result.h5") as h5:
        group = h5["refinement"]
        original = json.loads(group.attrs["baseline_json"])
        energies = group["energies_hartree"][:]
        method = {"mp2": "MP2", "ccsdt": "CCSD(T)"}[group.attrs["method"]]
        basis = h5.attrs["basis"].upper()
    settings = original["settings"]
    original_method = " · ".join(value for value in (settings["method"], settings.get("xc")) if value)
    original_label = f'{original_method} / {settings["basis"].upper()}'
    factor = physical_constants["Hartree energy"][0] * Avogadro / 1000
    initial = [(original["energies_hartree"][2] - value) * factor for value in original["energies_hartree"][:2]]
    refined = [(energies[2] - value) * factor for value in energies[:2]]
    rows = {
        original_label: [f"{value:.2f}" for value in initial],
        f"{method} / {basis}": [f"{value:.2f}" for value in refined],
        "元の計算からの差": [f"{value:+.2f}" if abs(value) >= .005 else "0.00"
                          for value in (new - old for old, new in zip(initial, refined, strict=True))],
    }
    record = [f'{original_label} · PySCF {original["engine_version"]}',
              f'TS {original["source_job"]}', f'CI-NEB {original["path_job"]}']
    return {"method": method, "rows": rows, "record": record}


def xtb_followup_evidence(directory):
    from ase import units

    def maximum_force(h5):
        gradient = h5["gradient"][:]
        return np.linalg.norm(gradient, axis=1).max() * units.Hartree / units.Bohr

    request = json.loads((directory / "input.json").read_bytes())
    policy = request["xtb_followup"]
    source = directory.with_name(policy["source_job"])
    with h5py.File(source / "result.h5") as original:
        source_force = maximum_force(original)
        engine = original.attrs["tblite_version"]
        energy = original["energy"][()]
    np.testing.assert_allclose(source_force, policy["max_force_ev_per_angstrom"], rtol=1e-10, atol=1e-10)
    assert energy == policy["source_energy_hartree"] and engine == policy["source_engine"]

    document = request["document"]
    budget = policy["budget"]
    unsupported = any(atom["atomic_number"] > 10 for atom in document["atoms"])
    reason = None
    if unsupported:
        decision = "out_of_scope"
        with sqlite3.connect(directory.parents[1] / "jobs.sqlite3") as db:
            (formula,) = db.execute("SELECT formula FROM jobs WHERE id=?", (request["job_id"],)).fetchone()
        reason = f"H〜Neの範囲外の元素を含む · {formula}"
    elif source_force <= .30:
        decision = "below_threshold"
    elif budget == 0:
        decision = "no_budget"
    else:
        decision = "dft"
        reason = "適用範囲内・閾値超過・予算あり"
    assert decision == policy["decision"]
    verdict = {"dft": "PBE0 / def2-SVP", "no_budget": "停止・DFT予算なし",
               "below_threshold": "停止・最大力が0.30 eV/Å以下", "out_of_scope": "停止・DFT判定の適用範囲外"}[decision]
    values = {"最大力 · GFN2-xTB": f"{source_force:.3f} eV/Å", "力の閾値": "0.30 eV/Å",
              "DFT計算の予算": f"{int(decision == 'dft')}/{budget}"}
    provenance = [f"tblite {engine} · {energy:.10f} Eh", policy["source_job"]]
    if decision == "dft":
        with h5py.File(directory / "result.h5") as h5:
            values.update({"全エネルギー · DFT": f"{h5['energy'][()]:.10f} Eh",
                           "最大力 · DFT": f"{maximum_force(h5):.3f} eV/Å"})
            provenance.append(f"PySCF {h5.attrs['pyscf_version']}")
    return {"decision": decision, "verdict": verdict, "title": verdict, "reason": reason,
            "values": values, "provenance": provenance}


def escalation_evidence(directory):
    from pyscf import gto

    request = json.loads((directory / "input.json").read_bytes())
    policy = request["escalation"]
    with h5py.File(directory.with_name(policy["dft_job"]) / "result.h5") as dft:
        reference = dft["mace_reference/forces"][:]
        reference_energy = dft["energy"][()]
        coordinates = dft["coordinates"][:]
    with h5py.File(directory.with_name(policy["mace_job"]) / "result.h5") as mace:
        predicted = mace["forces"][:]
        # PySCF converts its internal bohr coordinates back to angstrom.
        np.testing.assert_allclose(coordinates, mace["coordinates"][:], rtol=0, atol=1e-12)
    gap = np.linalg.norm(reference - predicted, axis=1).max()
    atoms = [atom["atomic_number"] for atom in request["document"]["atoms"]]
    orbitals = gto.M(atom=list(zip(atoms, coordinates, strict=True)), unit="Angstrom",
                     basis="def2-svp", verbose=0).nao_nr()
    budget = policy["budget"]
    if budget == 0:
        method, label, cost = "no_budget", "停止・予算なし", 0
        reason = "MP2には予算が最低1単位必要"
    elif gap > 2.0 and orbitals <= 32 and budget >= 3:
        method, label, cost = "ccsdt", "CCSD(T)", 3
        reason = "力差2.00 eV/Å超・基底関数32以下・予算3単位"
    else:
        method, label, cost = "mp2", "MP2", 1
        assert gap > 2.0 and orbitals <= 32 and budget < 3
        reason = "CCSD(T)には予算3単位が必要"
    assert gap > .50 and policy["decision"] == method and policy["orbitals"] == orbitals
    assert policy["dft_energy_hartree"] == reference_energy
    np.testing.assert_allclose(policy["max_force_difference"], gap, rtol=1e-10, atol=1e-10)

    values = {"MACEとDFTの最大力差": f"{gap:.3f} eV/Å", "基底関数数": str(orbitals),
              "予算（計算単位）": f"{cost}/{budget}"}
    provenance = ["判定ルール v1", f"PBE0 / def2-SVP · {reference_energy:.10f} Eh",
                  f'DFT {policy["dft_job"]}', f'MACE {policy["mace_job"]}']
    with h5py.File(directory / "result.h5") as h5:
        if cost:
            values[f"全エネルギー · {label}"] = f"{h5['energy'][()]:.10f} Eh"
            provenance.append(f"PySCF {h5.attrs['pyscf_version']}")
        else:
            assert h5["energy"][()] == reference_energy
    return {"decision": method, "verdict": label, "title": f"{label} / def2-SVP" if cost else label,
            "reason": reason, "values": values, "provenance": provenance}


def force_rows(forces):
    return [[f"{value:.6f}".replace("-0.000000", "0.000000") for value in vector] for vector in forces]


def mace_evidence(directory):
    from ase.data import covalent_radii

    # Both probe geometries are O, H, H. Verify which O-H edge first joins
    # a pair and which connects the third atom, independently of the report.
    with h5py.File(directory / "result.h5") as h5:
        positions = h5["coordinates"][:]
        energy = float(h5["energy"][()])
        small = h5["forces"][:]
        gap = np.linalg.norm(small - h5["medium_forces"][:], axis=1)
    oh = np.linalg.norm(positions[1:] - positions[0], axis=1) / (covalent_radii[1] + covalent_radii[8])
    assert np.linalg.norm(positions[2] - positions[1]) / (2 * covalent_radii[1]) > oh.max()
    close, bridge = np.argsort(oh)
    warning = oh.min() < .80 or oh.max() > 1.20 or gap.max() > .50
    labels = ["推論完了", f"{energy:.8f}", "外挿の疑い" if warning else "警告条件に該当なし",
              "最短距離／共有結合半径の和", f"{oh[close]:.3f} ({close + 2}–1)",
              "連結に必要な距離比", f"{oh[bridge]:.3f} ({bridge + 2}–1)",
              "small／medium間の力の差",
              f"{'⚠ ' if gap.max() > .5 else ''}max {gap.max():.3f} (#{gap.argmax() + 1}) · RMS {np.sqrt(np.mean(gap**2)):.3f} eV/Å"]
    return {"labels": labels, "capture": "warning" if warning else "clear", "forces": force_rows(small)}


def mace_reference_evidence(workspace, job, name, selection):
    from ase import units

    source = workspace / "jobs" / selection["source_job"]
    with h5py.File(source / "result.h5") as h5:
        coordinates = h5["coordinates"][:]
        diagnostics = json.loads(h5.attrs["diagnostics_json"])
    with h5py.File(workspace / "jobs" / job / "result.h5") as h5:
        np.testing.assert_allclose(h5["coordinates"][:], coordinates, rtol=0, atol=1e-12)
        forces = -h5["gradient"][:] * units.Hartree / units.Bohr
        np.testing.assert_allclose(h5["mace_reference/forces"][:], forces, rtol=1e-10, atol=1e-10)
        assert json.loads(h5["mace_reference"].attrs["selection_json"]) == selection
    assert selection["max_disagreement"] == diagnostics["disagreement"]["max_force_ev_per_angstrom"]
    if warning := selection.get("warning_v1"):
        assert warning == {key: diagnostics[key] for key in ("minimum_ratio", "connectivity_ratio")}
    rank, budget = selection["rank"], selection["budget"]
    labels = ["small／medium間の最大力差が大きい順",
              f"{selection['max_disagreement']:.3f} eV/Å", f"{rank}/{budget}", selection["source_job"]]
    if warning:
        labels.extend([f"{warning['minimum_ratio']:.3f}", f"{warning['connectivity_ratio']:.3f}"])
        assert warning["minimum_ratio"] >= .80 and warning["connectivity_ratio"] <= 1.20
        labels.append("モデル間の最大力差 > 0.50 eV/Å")
    return {
        "restore": f"検証して結果を復元: {name} · MACE参照計算 #{rank} · {job[:8]}",
        "labels": labels, "capture": f"budget-{budget}-rank-{rank}",
        "forces": force_rows(forces),
    }


def check_mace_reference_queue(source, root, ax):
    with sqlite3.connect(source / "jobs.sqlite3") as db:
        rows = db.execute("SELECT id,name,request_json FROM jobs WHERE status='succeeded' ORDER BY sequence").fetchall()
    candidates = []
    for job, name, request in rows:
        if json.loads(request)["method"] != "MACE-OFF23":
            continue
        with h5py.File(source / "jobs" / job / "result.h5") as h5:
            diagnostics = json.loads(h5.attrs["diagnostics_json"])
        score = diagnostics["disagreement"]["max_force_ev_per_angstrom"]
        candidates.append((job, name, score))
    assert len(candidates) == 2 and candidates[0][2] < candidates[1][2]
    ids = [job for job, _, _ in candidates]
    labels = [f"MACE候補を選択: {name} · {job[:8]}" for job, name, _ in candidates]
    for budget in (1, 2):
        with tempfile.TemporaryDirectory(dir=root, prefix=f"reference-budget-{budget}-") as temporary:
            workspace = Path(temporary) / "workspace"
            backup_workspace(source, workspace)
            with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                db.execute("DELETE FROM jobs WHERE id NOT IN (?, ?)", ids)
            with desktop_session(workspace, ids[1], candidates[1][1], f"reference-submit-{budget}", ax) as app:
                with (workspace / "automation.log").open("wb") as output:
                    subprocess.run([ax, str(app.pid), "reference-submit", str(budget), *labels],
                                   stdout=output, stderr=subprocess.STDOUT, check=True, timeout=150)
                with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                    queued = db.execute("SELECT id,name,request_json FROM jobs WHERE status='queued' ORDER BY sequence").fetchall()
                    assert db.execute("SELECT value FROM catalog_meta WHERE key='queue_paused'").fetchone() == ("1",)
                assert len(queued) == budget
                for rank, (_, _, data) in enumerate(queued, 1):
                    selection = json.loads(data)["mace_reference"]
                    assert (selection["source_job"], selection["rank"], selection["budget"]) == (ids[-rank], rank, budget)
                    assert bool(selection.get("warning_v1")) == (budget == 1)

            with desktop_session(workspace, queued[0][0], queued[0][1], f"reference-run-{budget}", ax) as app:
                with (workspace / "automation.log").open("wb") as output:
                    subprocess.run([ax, str(app.pid), "reference-resume"], stdout=output,
                                   stderr=subprocess.STDOUT, check=True, timeout=60)
                    deadline = time.monotonic() + 120
                    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                        for job, name, data in queued:
                            while time.monotonic() < deadline:
                                status, error = db.execute("SELECT status,error FROM jobs WHERE id=?", (job,)).fetchone()
                                if status == "succeeded":
                                    break
                                if status not in ("queued", "running"):
                                    raise RuntimeError(f"Reference job {job} ended in {status}: {error}")
                                time.sleep(.2)
                            else:
                                raise TimeoutError(f"Reference job {job}")
                            evidence = mace_reference_evidence(workspace, job, name, json.loads(data)["mace_reference"])
                            subprocess.run([ax, str(app.pid), "reference-result", json.dumps(evidence)],
                                           stdout=output, stderr=subprocess.STDOUT, check=True, timeout=150)
                            saved = workspace / "workspace.json"
                            save_deadline = time.monotonic() + 10
                            while time.monotonic() < save_deadline:
                                if saved.exists() and json.loads(saved.read_bytes())["project"]["calculation"]["job_id"] == job:
                                    break
                                time.sleep(.1)
                            else:
                                raise TimeoutError(f"Saving reference result {job}")
            print(f"macOS MACE reference queue: budget {budget}, {len(queued)} results passed", flush=True)


@contextmanager
def desktop_session(workspace, job_id, name, outcome, ax):
    executable = PROBE.parents[1] / "reactqm"
    env = {**os.environ, "REACTQM_DATA_DIR": str(workspace)}
    with (workspace / "desktop.log").open("wb") as log:
        app = subprocess.Popen([executable], cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            yield app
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



def check_case(workspace, job_id, name, energy, outcome, ax):
    with desktop_session(workspace, job_id, name, outcome, ax) as app:
        with (workspace / "automation.log").open("wb") as log:
            mode = "valid" if outcome == "valid" else "invalid"
            expected_labels = []
            if mode == "valid":
                result = json.loads((workspace / "jobs" / job_id / "result.json").read_bytes())
                if result.get("mace"):
                    mode = "mace"
                    expected_labels.append(json.dumps(mace_evidence(workspace / "jobs" / job_id)))
                if result.get("neb"):
                    mode = "neb"
                    with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                        # Atom 2 is the transferring H in both real core fixtures.
                        frames = [{"position": xyz.tolist(), "energy": float(energy), "force": float(force)}
                                  for xyz, energy, force in zip(h5["neb/positions"][:, 1],
                                      h5["neb/energies"][:], np.linalg.norm(h5["neb/forces"][:], axis=2).max(axis=1),
                                      strict=True)]
                    expected_labels.append(json.dumps(frames))
                if result.get("thermochemistry"):
                    mode = "thermal"
                    expected_labels.append(json.dumps(thermal_evidence(workspace / "jobs" / job_id)))
                if result.get("stoichiometry"):
                    mode = "stoichiometry"
                    expected_labels.append(json.dumps(stoichiometry_evidence(workspace / "jobs" / job_id)))
                if result.get("refinement"):
                    mode = "refinement"
                    expected_labels.append(json.dumps(refinement_evidence(workspace / "jobs" / job_id)))
                if result.get("xtb_followup"):
                    mode = "xtb-followup"
                    expected_labels.append(json.dumps(xtb_followup_evidence(workspace / "jobs" / job_id)))
                if result.get("escalation"):
                    mode = "escalation"
                    expected_labels.append(json.dumps(escalation_evidence(workspace / "jobs" / job_id)))
                if result.get("solution"):
                    mode = "solution"
                    with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                        group = h5["solution"]
                        meta = json.loads(group.attrs["report_json"])
                        expected_labels.append(json.dumps({
                            "positions": group["positions"][:].tolist(),
                            "frequencies": group["frequencies"][:].tolist(),
                            "model": meta["model"], "medium": meta["medium"],
                            "force": meta["max_force_ev_per_angstrom"],
                            "minimum": meta["minimum_confirmed"],
                        }))
                if result.get("solution_path"):
                    mode = "solution-irc"
                    expected_labels.append(json.dumps(solution_path_evidence(workspace / "jobs" / job_id)))
                if result.get("transition"):
                    mode = "transition"
                    with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                        expected_labels.append(json.dumps({
                            "positions": h5["coordinates"][:].tolist(),
                            "frequencies": h5["transition/frequencies"][:].tolist(),
                            "branches": json.loads(h5["transition"].attrs["branches_json"]),
                        }))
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
            if result.get("solution"):
                with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                    np.testing.assert_array_equal([a["position_angstrom"] for a in project["document"]["atoms"]],
                                                  h5["solution/positions"][:])
            if result.get("solution_path"):
                with h5py.File(workspace / "jobs" / job_id / "result.h5") as h5:
                    np.testing.assert_array_equal([a["position_angstrom"] for a in project["document"]["atoms"]],
                                                  h5["solution_path/saddle/positions"][:])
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


def rate_evidence(source, job, name):
    from scipy.constants import Boltzmann, Planck, R

    data = thermal_evidence(source / "jobs" / job)
    temp = data["temperature"]
    medium = {"water": "水", "acetonitrile": "アセトニトリル"}.get(data["medium"])
    solvent = f'{data["model"]} · {medium}' if medium else "気相"
    conditions = " · ".join([f"{temp:g} K", "1 M" if data["state"] == "molar" else "1 atm",
                             solvent, "Grimme quasi-RRHO" if data["quasi"] else "RRHO"])
    rows = {}
    for key, label in (("gas", "気相"), ("pcm", solvent)):
        if key not in data["rows"]:
            continue
        cells = []
        for barrier in data["rows"][key]:
            if barrier is None:
                cells.append(["—", "ΔG‡ 未算出"])
            else:
                k = Boltzmann * temp / Planck * math.exp(-1000 * barrier / (R * temp))
                mantissa, power = f"{k:.2e}".split("e")
                cells.append([f"{mantissa}e{int(power)}", f"ΔG‡ {barrier:.2f} kJ/mol"])
        rows[label] = cells
    return {"selection": f"速度比較に選択: {name} · {conditions} · {job[:8]}", "conditions": conditions, "rows": rows}


def check_rate_comparisons(source, root, ax):
    with sqlite3.connect(source / "jobs.sqlite3") as db:
        jobs = db.execute("SELECT id,name FROM jobs WHERE status='succeeded' ORDER BY sequence").fetchall()
    assert len(jobs) == 4
    evidence = [rate_evidence(source, job, name) for job, name in jobs]
    for case, indices in (("solvent", [0, 1]), ("temperature", [0, 2]), ("partial", [0, 3]), ("corrupt", [1])):
        with tempfile.TemporaryDirectory(dir=root) as temporary:
            workspace = Path(temporary) / "workspace"
            backup_workspace(source, workspace)
            job, name = jobs[indices[-1]]
            if case == "corrupt":
                receipt = corrupt(workspace / "jobs" / job, "thermochemistry/saddle/frequencies", None, "thermal_pcm")
                with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                    db.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, job))
            with desktop_session(workspace, job, name, "rates-" + case, ax) as app:
                with (workspace / "automation.log").open("wb") as output:
                    subprocess.run([ax, str(app.pid), "rates", case, json.dumps([evidence[i] for i in indices])],
                                   stdout=output, stderr=subprocess.STDOUT, check=True, timeout=180)
                if case == "corrupt":
                    with sqlite3.connect(workspace / "jobs.sqlite3") as db:
                        assert db.execute("SELECT status,error FROM jobs WHERE id=?", (job,)).fetchone() == (
                            "corrupt", "artifact_invalid")
            print(f"macOS Eyring comparison: {case} passed", flush=True)


def repeat_count(text):
    count = int(text)
    if not 1 <= count <= 100:
        raise ValueError("repeat must be between 1 and 100")
    return count


def configure(parser):
    parser.add_argument("--repeat", type=repeat_count, default=1, help="Repeat the complete selected suite")
    filters = parser.add_mutually_exclusive_group()
    filters.add_argument("--rates-only", action="store_true", help="Check history selection and Eyring comparisons")
    filters.add_argument("--thermal-only", dest="only_probe", action="store_const", const="rate_probe", help="Check the real endpoint thermochemistry fixtures")
    filters.add_argument("--stoichiometry-only", dest="only_probe", action="store_const", const="stoichiometry_probe", help="Check standard-state conversions for the real stoichiometry fixtures")
    filters.add_argument("--refinement-only", dest="only_probe", action="store_const", const="refinement_probe", help="Check electronic barriers for real MP2 and CCSD(T) calculations")
    filters.add_argument("--xtb-only", dest="only_probe", action="store_const", const="settings_probe", help="Check real xTB jobs and all four DFT follow-up decisions")
    filters.add_argument("--solution-only", dest="only_probe", action="store_const", const="solution_probe", help="Check the standalone PCM optimization fixtures")
    filters.add_argument("--solution-path-only", dest="only_probe", action="store_const", const="solution_path_probe", help="Generate and check the extended PCM path fixture")
    filters.add_argument("--neb-only", action="store_true", help="Generate and check the two core NEB fixtures")
    filters.add_argument("--mace-diagnostics-only", action="store_true", help="Check official MACE forces and warning evidence")
    filters.add_argument("--mace-reference-only", action="store_true", help="Only run MACE DFT reference results")
    filters.add_argument("--escalation-only", action="store_true", help="Check correlated decisions from real MACE and DFT references")
    filters.add_argument("--reference-queue-only", action="store_true", help="Submit real MACE candidates from macOS history, resume and restore")


def main():
    if sys.platform != "darwin":
        raise SystemExit("This suite requires a logged-in macOS desktop")
    args = parse_suite(__doc__, configure, allow_all=True)
    if args.rates_only:
        args.only_probe = "rate_probe"
    if args.only_probe and args.suite != "extended":
        raise SystemExit("The selected probe requires the extended suite")
    if args.neb_only and args.suite != "core":
        raise SystemExit("--neb-only requires the core suite")
    if args.mace_diagnostics_only and args.suite != "mace":
        raise SystemExit("--mace-diagnostics-only requires the mace suite")
    if args.mace_reference_only and args.suite != "mace":
        raise SystemExit("--mace-reference-only requires the mace suite")
    if args.escalation_only and args.suite != "mace":
        raise SystemExit("--escalation-only requires the mace suite")
    if args.reference_queue_only and args.suite != "mace":
        raise SystemExit("--reference-queue-only requires the mace suite")
    report_filter = "mace_reference" if args.mace_reference_only else "escalation" if args.escalation_only else None
    if args.mace_diagnostics_only:
        report_filter = "mace"
    build_probes(args.suite, args.only_probe)
    run("npm", "run", "tauri", "--", "build", "--debug", "--no-bundle")
    with tempfile.TemporaryDirectory(prefix="reactqm-history-ui-") as temporary:
        root = Path(temporary)
        ax = root / "history-restore-ax"
        run("swiftc", "-module-cache-path", root / "swift-cache",
            ROOT / "worker/validation/history_restore_ax.swift", "-o", ax)
        suites = tuple(SUITES) if args.suite == "all" else (args.suite,)
        workspaces = []
        for suite in suites:
            for source, label in fixture_workspaces(suite, neb_only=args.neb_only, only_probe=args.only_probe):
                # Preserve a sealed source after the fixture generator cleans up its workspace.
                saved = root / f"fixture-{len(workspaces)}"
                backup_workspace(source, saved)
                workspaces.append((saved, label))
        for iteration in range(1, args.repeat + 1):
            print(f"macOS history UI sweep {iteration}/{args.repeat}: {args.suite}", flush=True)
            if not args.rates_only and not args.reference_queue_only:
                check_workspaces(workspaces, root, ax, report_filter)
            if args.reference_queue_only or (args.suite in ("mace", "all") and not report_filter):
                for source, label in workspaces:
                    if label == "mace_probe":
                        check_mace_reference_queue(source, root, ax)
            if args.rates_only or not args.only_probe:
                for source, label in workspaces:
                    if label == "rate_probe":
                        check_rate_comparisons(source, root, ax)


def check_workspaces(workspaces, root, ax, report_filter=None):
    selected = 0
    for source, label in workspaces:
        with sqlite3.connect(source / "jobs.sqlite3") as db:
            jobs = db.execute("SELECT id,name FROM jobs WHERE status='succeeded' ORDER BY sequence").fetchall()
        if not jobs:
            raise RuntimeError(f"No successful fixtures in {label}")
        for job_id, name in jobs:
            result = json.loads((source / "jobs" / job_id / "result.json").read_bytes())
            if report_filter and result.get(report_filter) is None:
                continue
            selected += 1
            dataset, report = mutation_targets(result)
            mutations = ["report" if report else "unit"]
            mutations += workflow_mutations(result)
            if result.get("solution"):
                mutations += ["minimum_verdict", "hessian_value", "solution_position"]
            if result.get("solution_path", {}).get("path_verified"):
                mutations += ["solution_barrier", "solution_endpoint"]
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
                    if refinement := result.get("refinement"):
                        decision = {"mp2": "MP2", "ccsdt": "CCSD(T)"}[refinement["method"]]
                    detail = f" / {decision}" if decision else ""
                    print(f"macOS history UI: {label} / {name}{detail}: {outcome} passed", flush=True)
    if not selected:
        raise RuntimeError("No matching completed history fixtures")


if __name__ == "__main__":
    main()
