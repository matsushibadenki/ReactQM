"""Run real desktop catalog restores with valid and re-sealed HDF5 results."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import uuid

import h5py
import numpy as np

from reactqm_worker.workspace_backup import backup_workspace

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "src-tauri/target/debug/examples"
PROBE = EXAMPLES / "history_restore_probe"
REACTION = {
    "reactant": [[0., 0., -1.57], [0., 0., -.83], [0., 0., 1.57]],
    "product": [[0., 0., -1.57], [0., 0., .83], [0., 0., 1.57]],
}
H2 = [[0., 0., 0.], [0., 0., .74]]
SETTINGS = {"method": "RHF", "basis": "sto-3g", "xc": None, "grid_level": None,
            "max_cycle": 50, "conv_tol": 1e-9}


def run(executable, *args, env=None):
    subprocess.run([executable, *args], cwd=ROOT, check=True, env=env)


def request(name, **options):
    return {
        "schema_version": 1, "job_id": str(uuid.uuid4()), "document_revision": 1,
        "input_hash": "", **{key: SETTINGS[key] for key in ("method", "basis", "max_cycle", "conv_tol")},
        "settings": SETTINGS,
        "document": {
            "schema_version": 1, "name": name, "coordinate_unit": "angstrom", "charge": 0, "spin": 0,
            "atoms": [{"atomic_number": 1, "position_angstrom": xyz} for xyz in H2],
        },
        **options,
    }


def base_requests():
    yield request("hf")
    yield request("optimization", optimize=True)
    for ensemble in ("nve", "langevin"):
        yield request(ensemble, dynamics={"ensemble": ensemble, "steps": 3, "timestep_fs": .5,
                                         "temperature_k": 300, "seed": 42})
    yield request("pcm", solution={"model": "c_pcm", "medium": "water"})
    yield request("pbe", method="RKS", settings={**SETTINGS, "method": "RKS", "xc": "PBE", "grid_level": 3})
    baseline = {"source_job": str(uuid.uuid4()), "path_job": str(uuid.uuid4()),
                "settings": SETTINGS, "engine_version": "PySCF", "energies_hartree": [-1.1167593] * 3}
    for method in ("mp2", "ccsdt"):
        yield request(method, refinement={"method": method, "baseline": baseline,
                                          "reactant": H2, "product": H2})
    yield request("thermochemistry", thermochemistry={"source_job": baseline["source_job"],
                  "temperature_kelvin": 298.15, "reactant": H2, "product": H2})
    for name, options in (
        ("uhf", {}),
        ("neb", {"neb": {"climb": False, "product": REACTION["product"]}}),
        ("ci-neb", {"neb": {"climb": True, "product": REACTION["product"]}}),
        ("transition", {"transition": {"source_job": baseline["source_job"], "seed_image": 2, **REACTION}}),
    ):
        job = request(name, method="UHF", settings={**SETTINGS, "method": "UHF"}, **options)
        positions = [[0., 0., z] for z in (-.93, 0., .93)] if name == "transition" else REACTION["reactant"]
        job["document"].update(spin=1, atoms=[
            {"atomic_number": 1, "position_angstrom": xyz} for xyz in positions
        ])
        yield job


def keep_fixture_worker_logs(root, label):
    artifact_dir = os.environ.get("REACTQM_UI_ARTIFACT_DIR")
    if not artifact_dir:
        return
    for log in Path(root).rglob("jobs/*/worker.log"):
        destination = Path(artifact_dir) / "fixture-worker-logs" / label / log.parent.name
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(log, destination / log.name)


def probe_workspace(name, temporary, *args):
    env = {**os.environ, "REACTQM_KEEP_PROBE_WORKSPACE": "1", "TMPDIR": temporary}
    process = subprocess.run([EXAMPLES / name, *args], cwd=ROOT, env=env,
                             text=True, stdout=subprocess.PIPE)
    print(process.stdout, end="", flush=True)
    if process.returncode:
        keep_fixture_worker_logs(temporary, name)
        process.check_returncode()
    return Path(next(line.removeprefix("Workspace: ") for line in process.stdout.splitlines()
                     if line.startswith("Workspace: ")))


def mutation_targets(result):
    for kind, dataset in (
        ("solution_path", "solution_path/saddle/hessian"), ("solution", "solution/hessian"),
        ("vibrations", "vibrations/modes"), ("dynamics", "dynamics/momenta_ase"), ("neb", "neb/forces"),
        ("transition", "transition/hessian"), ("refinement", "refinement/energies_hartree"),
        ("thermochemistry", "thermochemistry/saddle/frequencies"),
        ("mace_reference", "mace_reference/forces"), ("mace", "forces"),
    ):
        if kind in result:
            return dataset, None
    for kind in ("stoichiometry", "escalation", "xtb_followup"):
        if kind in result:
            return "coordinates", kind
    return ("fields/density" if "density" in result.get("fields", []) else "coordinates"), None


def corrupt(job_dir, dataset, report, mutation):
    artifact_path = job_dir / "result.h5"
    with h5py.File(artifact_path, "r+") as artifact:
        data = artifact[dataset]
        if mutation == "job_id":
            artifact.attrs["job_id"] = str(uuid.uuid4())
        elif mutation == "input_hash":
            key = "input_sha256" if "input_sha256" in artifact.attrs else "input_hash"
            artifact.attrs[key] = "0" * 64
        elif mutation == "engine":
            key = next(key for key in ("pyscf_version", "tblite_version", "mace_version") if key in artifact.attrs)
            artifact.attrs[key] = "other-version"
        elif mutation == "medium_force":
            artifact["medium_forces"][0, 0] += 1.0
        elif mutation == "shape":
            shape = (*data.shape, 1)
            attrs = dict(data.attrs)
            del artifact[dataset]
            artifact.create_dataset(dataset, shape=shape, dtype=data.dtype).attrs.update(attrs)
        elif mutation == "unit":
            data.attrs["unit"] = "invalid-unit"
        elif mutation == "value":
            # Finite but different from the independently saved result energy.
            artifact["energy"][()] += 1.0
        elif mutation == "hessian_value":
            data[1, 1, 2, 2] += .02
        elif mutation == "thermal_gibbs":
            product = artifact["thermochemistry/product"].attrs
            product["gibbs_hartree"] = product.get("gibbs_hartree", 0.0) + 0.01
        elif mutation == "thermal_temperature":
            artifact["thermochemistry"].attrs["temperature_kelvin"] += 10
        elif mutation == "thermal_pcm":
            artifact["thermochemistry/saddle"].attrs["solvated_electronic_hartree"] += 0.02
        elif mutation == "minimum_verdict":
            group = artifact["solution"]
            record = json.loads(group.attrs["report_json"])
            record["minimum_confirmed"] = not record["minimum_confirmed"]
            group.attrs["report_json"] = json.dumps(record)
        elif mutation == "solution_position":
            artifact["solution/positions"][0, 0] += .05
        elif mutation == "solution_barrier":
            group = artifact["solution_path"]
            record = json.loads(group.attrs["report_json"])
            record["electronic_barriers_kj_mol"]["forward"] += 1.0
            group.attrs["report_json"] = json.dumps(record)
        elif mutation == "solution_endpoint":
            artifact["solution_path/product/positions"][-1, 2] += .15
        elif mutation == "irc_endpoint":
            data[-1, 1, 2] += .05
        elif mutation == "irc_middle":
            data[len(data) // 2, 1, 2] += .03
        elif mutation == "dft_grid":
            settings = json.loads(artifact.attrs["settings_json"])
            settings["grid_level"] = 5 if settings["grid_level"] == 3 else 3
            artifact.attrs["settings_json"] = json.dumps(settings)
        elif mutation == "spin_multiplicity":
            artifact.attrs["multiplicity"] += 2
        elif mutation == "gradient_direction":
            gradient = artifact["gradient"]
            gradient[...] = -gradient[...]
        elif mutation == "xtb_force":
            artifact["gradient"][0, 2] += .1
        elif mutation == "mace_diagnostics":
            diagnostics = json.loads(artifact.attrs["diagnostics_json"])
            diagnostics["minimum_ratio"] += .01
            artifact.attrs["diagnostics_json"] = json.dumps(diagnostics)
        elif mutation == "mace_reference_selection":
            group = artifact["mace_reference"]
            selection = json.loads(group.attrs["selection_json"])
            selection["max_disagreement"] += .01
            group.attrs["selection_json"] = json.dumps(selection)
        elif mutation == "refinement_energy":
            artifact["refinement/energies_hartree"][1] += .01
        elif mutation == "refinement_geometry":
            artifact["refinement/geometries"][0, 0, 0] += .05
        elif mutation == "refinement_baseline":
            group = artifact["refinement"]
            baseline = json.loads(group.attrs["baseline_json"])
            baseline["energies_hartree"][1] += .01
            group.attrs["baseline_json"] = json.dumps(baseline)
        elif mutation == "refinement_order":
            artifact["refinement"].attrs["species_order"] = "product, reactant, saddle"
        elif mutation == "nonfinite":
            if np.issubdtype(data.dtype, np.floating):
                data[(0,) * data.ndim] = np.nan
            else:
                raise AssertionError("Expected floating point scientific array")
        elif report == "stoichiometry":
            record = artifact["stoichiometry/report_json"]
            summary = json.loads(record[()])
            if mutation == "species_gibbs":
                summary["reactants"][0]["corrections"]["gibbs_hartree"] += .01
            elif mutation == "species_delta":
                summary["delta_species_count"]["reaction"] += 1
            else:
                summary["temperature_kelvin"] += 10
            record[()] = json.dumps(summary)
        elif report == "escalation":
            group = artifact["escalation"]
            policy = json.loads(group.attrs["report_json"])
            policy["policy_v1"]["max_force_difference"] += .01
            group.attrs["report_json"] = json.dumps(policy)
        else:
            artifact[report].attrs.modify("report_json", "{}")
    receipt_path = job_dir / "completion.json"
    receipt = json.loads(receipt_path.read_bytes())
    updated = next(entry for entry in receipt["artifacts"] if entry["name"] == "result.h5")
    updated.update(bytes=artifact_path.stat().st_size, sha256=sha256(artifact_path))
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    return sha256(receipt_path)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def workflow_mutations(result):
    if thermal := result.get("thermochemistry"):
        return ["thermal_gibbs", "thermal_temperature"] + (["thermal_pcm"] if thermal.get("solvent") else [])
    if result.get("stoichiometry"):
        return ["species_gibbs", "species_delta"]
    if result.get("refinement"):
        return ["refinement_energy", "refinement_geometry", "refinement_baseline", "refinement_order"]
    if result.get("mace_reference"):
        return ["gradient_direction", "mace_reference_selection"]
    if result.get("mace", {}).get("diagnostics"):
        return ["mace_diagnostics"] + (["medium_force"] if result["mace"]["diagnostics"]["disagreement"] else [])
    if ("xtb_max_force" in result
            or result.get("xtb_followup", {}).get("dft_max_force_ev_per_angstrom") is not None):
        return ["xtb_force"]
    return []


def check_workspace(workspace, label):
    with sqlite3.connect(workspace / "jobs.sqlite3") as index:
        jobs = index.execute("SELECT id, name FROM jobs WHERE status='succeeded' ORDER BY sequence").fetchall()
    if not jobs:
        raise RuntimeError(f"No completed jobs in {label}")
    for job, name in jobs:
        run(PROBE, "restore", workspace, job)
        result = json.loads((workspace / "jobs" / job / "result.json").read_bytes())
        dataset, report = mutation_targets(result)
        mutations = ["shape", "unit", "value", "nonfinite"] + (["report"] if report else [])
        mutations += workflow_mutations(result)
        if name == "hf" or result.get("mace") or "xtb_max_force" in result:
            mutations += ["job_id", "input_hash", "engine"]
        if result.get("solution"):
            mutations += ["minimum_verdict", "hessian_value", "solution_position"]
        if result.get("optimization", {}).get("gradient_sha256"):
            mutations.append("gradient_direction")
        for mutation in mutations:
            with tempfile.TemporaryDirectory() as temporary:
                copy = Path(temporary) / "mutated"
                backup_workspace(workspace, copy)
                receipt = corrupt(copy / "jobs" / job, dataset, report, mutation)
                with sqlite3.connect(copy / "jobs.sqlite3") as index:
                    index.execute("UPDATE jobs SET receipt_sha256=? WHERE id=?", (receipt, job))
                mode = "reject"
                if name == "hf" and mutation == "job_id":
                    mode = "reject-species"
                elif name == "pbe" and mutation == "unit":
                    mode = "reject-field"
                run(PROBE, mode, copy, job)
                with sqlite3.connect(copy / "jobs.sqlite3") as index:
                    assert index.execute("SELECT status,error FROM jobs WHERE id=?", (job,)).fetchone() == (
                        "corrupt", "artifact_invalid"
                    )
        decision = result.get(report or "", {}).get("policy_v1", {}).get("decision")
        print(f"{label}: {name}{' / ' + decision if decision else ''}: restored; rejected {', '.join(mutations)}", flush=True)


SUITES = {
    "core": (),
    "extended": ("settings_probe", "stoichiometry_probe", "solution_path_probe", "solution_probe", "rate_probe", "refinement_probe"),
    "mace": ("mace_probe",),
}


def parse_suite(description, configure=None, *, allow_all=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("suite", choices=(*SUITES, "all") if allow_all else SUITES, nargs="?", default="core")
    if configure is not None:
        configure(parser)
    args = parser.parse_args()
    if args.suite in ("mace", "all") and any(not os.environ.get(key) for key in (
        "REACTQM_MACE_PYTHON", "REACTQM_MACE_MODEL", "REACTQM_MACE_MEDIUM_MODEL"
    )):
        parser.error("mace requires REACTQM_MACE_PYTHON, REACTQM_MACE_MODEL and REACTQM_MACE_MEDIUM_MODEL")
    return args


def build_probes(suite, only_probe=None):
    if only_probe:
        examples = (only_probe,)
    else:
        examples = tuple(name for items in SUITES.values() for name in items) if suite == "all" else SUITES[suite]
    targets = ("history_restore_probe", *examples)
    run("cargo", "build", "--locked", "--manifest-path", "src-tauri/Cargo.toml",
        *(flag for name in targets for flag in ("--example", name)))


def fixture_workspaces(suite, *, neb_only=False, only_probe=None):
    if suite == "core":
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            for job in base_requests():
                if neb_only and "neb" not in job:
                    continue
                request_file = path / "request.json"
                request_file.write_text(json.dumps(job), encoding="utf-8")
                name = job["document"]["name"]
                workspace = path / "workspaces" / name
                try:
                    run(PROBE, "calculate", workspace, request_file)
                    if job.get("optimize"):
                        run(PROBE, "vibrations", workspace, job["job_id"])
                except subprocess.CalledProcessError:
                    keep_fixture_worker_logs(workspace, name)
                    raise
                yield workspace, "core"
    else:
        for name in SUITES[suite]:
            if only_probe and name != only_probe:
                continue
            with tempfile.TemporaryDirectory() as temporary:
                args = ("--screening",) if name == "settings_probe" else ()
                yield probe_workspace(name, temporary, *args), name


def main():
    suite = parse_suite(__doc__).suite
    build_probes(suite)
    for workspace, label in fixture_workspaces(suite):
        check_workspace(workspace, label)


if __name__ == "__main__":
    main()
