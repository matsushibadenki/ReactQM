"""Validate the scientific payload of a checksum-verified desktop result."""
import hashlib
import json
import math
from pathlib import Path
import sys


def validate_infrared(vibrations, read, report, source_tolerance):
    import numpy as np
    from .vibrations import IR_CONV_TOL, IR_KM_PER_MOL, IR_STEP

    has_values = "ir_intensities_km_mol" in report
    error = report.get("ir_error")
    if error not in (None, "not_converged") or (has_values and error):
        raise ValueError("IR calculation status")
    if not has_values and error is None:
        if "infrared" in vibrations:
            raise ValueError("Unexpected vibrations/infrared group")
        return  # Legacy vibration result.

    prefix = "vibrations/infrared"
    tolerance = read(f"{prefix}/scf_tolerance", (), "hartree")
    step = read(f"{prefix}/step", (), "bohr*sqrt(amu)")
    if tolerance != min(source_tolerance, IR_CONV_TOL) or step != IR_STEP:
        raise ValueError("IR calculation settings")
    group = vibrations["infrared"]
    if group.attrs.get("error") != error:
        raise ValueError("IR calculation status")
    if error:
        if "intensities" in group or "dipoles_minus_plus" in group:
            raise ValueError("Unexpected incomplete IR values")
        return
    n = len(report["frequencies_cm1"])
    dipoles = read(f"{prefix}/dipoles_minus_plus", (n, 2, 3), "e*bohr")
    slopes = (dipoles[:, 1] - dipoles[:, 0]) / (2 * step)
    intensities = read(f"{prefix}/intensities", (n,), "km/mol", report["ir_intensities_km_mol"])
    if (np.any(intensities < 0) or not np.allclose(
            intensities, IR_KM_PER_MOL * np.sum(slopes**2, axis=1), rtol=1e-10, atol=1e-10)):
        raise ValueError("Inconsistent IR intensities")


def check_hessian_frequencies(request, coordinates, hessian, frequencies, engine_version, *, ase_masses=False):
    import numpy as np
    import pyscf
    from pyscf import gto
    from pyscf.hessian import thermo

    # Use the producer's projection and mass convention when available.
    if engine_version != pyscf.__version__:
        return
    doc = request["document"]
    numbers = [atom["atomic_number"] for atom in doc["atoms"]]
    mol = gto.M(atom=list(zip(numbers, coordinates, strict=True)), unit="Angstrom",
                basis=request["basis"], charge=doc["charge"], spin=doc["spin"], verbose=0)
    mass = None
    if ase_masses:
        from ase.data import atomic_masses
        mass = atomic_masses[numbers]
    projected = thermo.harmonic_analysis(mol, hessian, imaginary_freq=False, mass=mass)["freq_wavenumber"]
    if projected.shape != (len(frequencies),) or not np.allclose(projected, frequencies, atol=1e-4, rtol=1e-8):
        raise ValueError("Hessian frequencies")


def validate_thermochemistry(artifact, read, params, report):
    import numpy as np
    from pyscf.data import nist
    from .thermochemistry import (FMAX, MODE_CUTOFF, MODELS, PCM_GRID, PCM_PROBE, PCM_SCALE,
                                  PRESSURE, QRRHO_REFERENCE_CM1, SOLVENTS, standard_shift)

    def check(attrs, expected):
        for key, value in expected.items():
            if value is None:
                if key in attrs:
                    raise ValueError(f"unexpected thermal attribute {key}")
                continue
            stored = attrs[key]
            if np.shape(stored) != ():
                raise ValueError(key)
            if isinstance(value, str):
                if stored != value:
                    raise ValueError(key)
            elif np.asarray(stored).dtype.kind not in "iuf" or not np.isclose(stored, value, atol=1e-10, rtol=1e-12):
                raise ValueError(key)

    for name in ("reactant", "product", "saddle"):
        # Read through the link-checked dataset path before accessing any group attributes.
        item = report[name]
        modes = item["frequencies_cm1"]
        read(f"thermochemistry/{name}/frequencies", (len(modes),), "cm^-1", modes)
        corrections = item["corrections"] or {}
        check(artifact[f"thermochemistry/{name}"].attrs, {
            **{k: item[k] for k in ("electronic_hartree", "max_force_ev_per_angstrom")},
            "solvated_electronic_hartree": item.get("solvated_electronic_hartree"),
            "zpe_hartree": corrections.get("zpe_hartree"), "gibbs_hartree": corrections.get("gibbs_hartree"),
        })
        if corrections:
            zpe = sum(value for value in modes if value > 0) / (2 * nist.HARTREE2WAVENUMBER)
            if not np.isclose(zpe, corrections["zpe_hartree"], atol=1e-9, rtol=1e-7):
                raise ValueError("thermochemical zero-point energy")

    state = params.get("standard_state", "atmosphere")
    solvent = params.get("solvent")
    quasi = params.get("quasi_rrho", False)
    if (report["source_job"] != params["source_job"] or report["temperature_kelvin"] != params["temperature_kelvin"]
            or report.get("standard_state", "atmosphere") != state or report.get("solvent") != solvent
            or report.get("quasi_rrho", False) != quasi):
        raise ValueError("thermal input conditions")
    attrs = artifact["thermochemistry"].attrs
    check(attrs, {
        "source_job": params["source_job"], "temperature_kelvin": params["temperature_kelvin"],
        "model": "ideal-gas RRHO, single species per structure", "pressure_pa": PRESSURE,
        "mode_cutoff_cm1": MODE_CUTOFF, "fmax_ev_per_angstrom": FMAX,
        "entropy_model": "Grimme quasi-RRHO" if quasi else None,
        "entropy_reference_cm1": QRRHO_REFERENCE_CM1 if quasi else None,
        "pcm_model": MODELS[solvent["model"]] if solvent else None,
        "pcm_solvent": solvent["medium"] if solvent else None,
        "pcm_dielectric": SOLVENTS[solvent["medium"]] if solvent else None,
        "pcm_lebedev_order": PCM_GRID if solvent else None, "pcm_vdw_scale": PCM_SCALE if solvent else None,
        "pcm_probe_radius_angstrom": PCM_PROBE if solvent else None,
    })
    # Early gas / 1 atm results predate both standard-state attributes.
    if state != "atmosphere" or solvent or "standard_state" in attrs or "standard_shift_hartree" in attrs:
        check(attrs, {"standard_state": state, "standard_shift_hartree": standard_shift(params["temperature_kelvin"], state)})


def validate_stoichiometry(group, summary):
    import h5py
    from pyscf.data import nist

    if (not isinstance(group, h5py.Group)
            or not isinstance(group.get("report_json", getlink=True), h5py.HardLink)):
        raise ValueError("stoichiometry/report_json")
    dataset = group["report_json"]
    if (not isinstance(dataset, h5py.Dataset) or dataset.shape != ()
            or dataset.is_virtual or dataset.external
            or h5py.check_string_dtype(dataset.dtype) is None):
        raise ValueError("stoichiometry/report_json")
    report = json.loads(dataset[()])
    for key in ("temperature_kelvin", "quasi_rrho", "per_species_shift_kj_mol",
                "atmosphere_kj_mol", "molar_kj_mol"):
        if report[key] != summary[key]:
            raise ValueError(f"stoichiometry/{key}")

    def gibbs(term):
        energy = term["corrections"]["gibbs_hartree"]
        if type(energy) not in (int, float) or not math.isfinite(energy):
            raise ValueError("stoichiometry/species Gibbs energy")
        return energy

    totals = {}
    for role in ("reactants", "products"):
        entries = report[role]
        terms = [{key: item[key] for key in ("job_id", "coefficient", "name")} for item in entries]
        if terms != summary[role] or report["species_counts"][role] != summary[role[:-1] + "_count"]:
            raise ValueError(f"stoichiometry/{role}")
        totals[role] = math.fsum(term["coefficient"] * gibbs(term) for term in entries)

    saddle = report["saddle"]
    if (saddle["job_id"] if saddle else None) != summary["saddle"]:
        raise ValueError("stoichiometry/saddle")
    differences = {"reaction": totals["products"] - totals["reactants"]}
    deltas = {"reaction": summary["product_count"] - summary["reactant_count"]}
    if saddle is not None:
        transition = gibbs(saddle)
        differences.update(forward=transition - totals["reactants"], reverse=transition - totals["products"])
        deltas.update(forward=1 - summary["reactant_count"], reverse=1 - summary["product_count"])
    if deltas != report["delta_species_count"]:
        raise ValueError("stoichiometry/delta_species_count")

    factor = nist.HARTREE2J * nist.AVOGADRO / 1000
    for key, difference in differences.items():
        if not math.isclose(difference * factor, summary["atmosphere_kj_mol"][key], rel_tol=0, abs_tol=1e-5):
            raise ValueError(f"stoichiometry/{key} Gibbs energy")


def validate_identity(attrs, request, result):
    """Bind every artifact to its immutable job, including decision-only results."""
    import numpy as np

    expected = {"job_id": request["job_id"]}
    if mace := result.get("mace"):
        expected.update(input_sha256=request["input_hash"], mace_version=result["engine_version"],
                        torch_version=mace["torch_version"], ase_version=mace["ase_version"])
        if np.shape(attrs["schema_version"]) != () or attrs["schema_version"] not in (1, 2):
            raise ValueError("MACE schema")
    else:
        expected.update(schema_version=1, input_hash=request["input_hash"],
                        method=request["method"], basis=request["basis"])
        if request["method"] == "GFN2-xTB":
            if followup := result.get("xtb_followup"):
                # A stopped decision reuses its source version and runs no engine.
                if followup["policy_v1"]["source_engine"] != result["engine_version"]:
                    raise ValueError("xTB source version")
            else:
                expected["tblite_version"] = result["engine_version"]
        else:
            expected["pyscf_version"] = result["engine_version"]
    if any(np.shape(attrs[key]) != () or attrs[key] != value for key, value in expected.items()):
        raise ValueError("artifact provenance")


def validate_mace(artifact, read, atoms, report):
    import numpy as np
    from .mace_potential import diagnostics

    shape = (len(atoms), 3)
    forces = read("forces", shape, "eV/angstrom", report["forces_ev_per_angstrom"])
    version = artifact.attrs["schema_version"]
    saved = report.get("diagnostics")
    if saved is None and version == 1 and "diagnostics_json" not in artifact.attrs:
        return  # Early small-only results predate diagnostics.
    if not saved or json.loads(artifact.attrs["diagnostics_json"]) != saved:
        raise ValueError("MACE candidate diagnostics")
    difference = saved.get("disagreement")
    geometry = diagnostics([atom["atomic_number"] for atom in atoms],
                           [atom["position_angstrom"] for atom in atoms], difference)
    for key in ("minimum_ratio", "connectivity_ratio"):
        if not math.isclose(geometry[key], saved[key], rel_tol=1e-12):
            raise ValueError("MACE distance ratio")
    if any(geometry[key] != saved[key] for key in ("closest_pair", "connectivity_pair")):
        raise ValueError("MACE diagnostic atom pair")
    if version == 1:
        return  # The old format recorded only aggregate disagreement.
    if bool(difference) != ("medium_forces" in artifact):
        raise ValueError("MACE medium forces")
    if difference:
        medium = read("medium_forces", shape, "eV/angstrom")
        norms = np.linalg.norm(forces - medium, axis=1)
        if (not math.isclose(norms.max(), difference["max_force_ev_per_angstrom"], rel_tol=1e-10, abs_tol=1e-12)
                or not math.isclose(norms[difference["atom"]], norms.max(), rel_tol=1e-12, abs_tol=1e-12)
                or not math.isclose(np.sqrt(np.mean(norms**2)), difference["rms_force_ev_per_angstrom"],
                                    rel_tol=1e-10, abs_tol=1e-12)):
            raise ValueError("MACE force disagreement")


def validate(directory, coordinates, *, grid=False):
    import h5py
    import numpy as np

    result = json.loads((directory / "result.json").read_bytes())
    input_bytes = (directory / "input.json").read_bytes()
    request = json.loads(input_bytes)
    atoms = request["document"]["atoms"]
    count = len(atoms)
    geometry = (count, 3)
    hessian = (count, count, 3, 3)

    with h5py.File(directory / "result.h5", "r") as artifact:
        def read(path, shape, unit, expected=None):
            obj = artifact
            for name in path.split("/"):
                if not isinstance(obj, h5py.Group) or not isinstance(obj.get(name, getlink=True), h5py.HardLink):
                    raise ValueError(path)
                obj = obj[name]
            if (not isinstance(obj, h5py.Dataset) or obj.is_virtual or obj.external
                    or obj.dtype.kind not in "iuf" or obj.attrs.get("unit") != unit
                    or len(obj.shape) != len(shape)
                    or any(actual != required if required is not None else not 1 <= actual <= 10000
                           for actual, required in zip(obj.shape, shape))
                    or obj.size > 4_000_000):
                raise ValueError(path)
            values = obj[()]
            if not np.isfinite(values).all():
                raise ValueError(path)
            if expected is not None:
                expected = np.asarray(expected)
                if values.shape != expected.shape or not np.allclose(values, expected, rtol=1e-10, atol=1e-10):
                    raise ValueError(path)
            return values

        validate_identity(artifact.attrs, request, result)
        if request["method"] in ("RHF", "UHF", "RKS", "UKS"):
            attrs = artifact.attrs
            if request.get("settings") is not None and json.loads(attrs["settings_json"]) != request["settings"]:
                raise ValueError("calculation settings")
            spin = request["document"]["spin"]
            expected = {}
            # Early closed-shell files predate explicit spin metadata.
            state = {"charge": request["document"]["charge"], "spin": spin, "multiplicity": spin + 1}
            if spin or any(key in attrs for key in state):
                expected.update(state)
            if "spin_squared" in result:
                expected["spin_squared"] = result["spin_squared"]
            if any(np.shape(attrs[key]) != () or attrs[key] != value for key, value in expected.items()):
                raise ValueError("electronic state metadata")

        mace = result.get("mace")
        read("energy", (), "eV" if mace else "hartree",
             mace["energy_ev"] if mace else result["energy_hartree"])
        read("coordinates", geometry, "angstrom", coordinates)
        if mace:
            validate_mace(artifact, read, atoms, mace)
        scalar_only = any(key in result for key in (
            "solution", "solution_path", "dynamics", "refinement",
            "stoichiometry", "escalation",
        ))
        followup = result.get("xtb_followup")
        gradient_required = not mace and not scalar_only and (
            followup["policy_v1"]["decision"] == "dft" if followup else True
        )
        gradient = None
        if gradient_required or "gradient" in artifact:
            gradient = read("gradient", geometry, "hartree/bohr")
            if metadata := result.get("dft_gradient"):
                response = artifact["gradient"].attrs.get("grid_response")
                if (not isinstance(response, (bool, np.bool_)) or bool(response) != metadata["grid_response"]
                        or artifact.attrs["libxc_version"] != metadata["libxc_version"]
                        or hashlib.sha256(gradient.astype("<f8").tobytes()).hexdigest() != metadata["sha256"]):
                    raise ValueError("DFT gradient or provenance")
            if optimization := result.get("optimization"):
                from ase import units

                max_force = np.linalg.norm(gradient, axis=1).max() * units.Hartree / units.Bohr
                reported = optimization["max_force_ev_per_angstrom"]
                if (not np.isclose(max_force, reported, rtol=1e-10, atol=1e-10)
                        or not np.isclose(artifact.attrs["max_force_ev_per_angstrom"], reported,
                                          rtol=1e-10, atol=1e-10)
                        or artifact.attrs["optimization_steps"] != optimization["steps"]
                        or artifact.attrs["ase_version"] != optimization["ase_version"]):
                    raise ValueError("optimization force or metadata")
                if ("gradient_sha256" in optimization and
                        hashlib.sha256(gradient.astype("<f8").tobytes()).hexdigest() != optimization["gradient_sha256"]):
                    raise ValueError("optimization gradient")
            screening_force = result.get("xtb_max_force")
            reported_force = followup["dft_max_force_ev_per_angstrom"] if followup else screening_force
            if reported_force is not None:
                from ase import units

                max_force = np.linalg.norm(gradient, axis=1).max() * units.Hartree / units.Bohr
                if not np.isclose(max_force, reported_force, rtol=1e-10, atol=1e-10):
                    raise ValueError("xTB decision maximum force")
                if screening_force is not None and not np.isclose(
                        artifact.attrs["max_force_ev_per_angstrom"], screening_force, rtol=1e-10, atol=1e-10):
                    raise ValueError("xTB maximum force metadata")
        for name in ("escalation", "xtb_followup"):
            if name in result:
                group = artifact.get(name, getlink=True)
                if (not isinstance(group, h5py.HardLink)
                        or json.loads(artifact[name].attrs["report_json"]) != result[name]):
                    raise ValueError(name)
        if summary := result.get("stoichiometry"):
            if not isinstance(artifact.get("stoichiometry", getlink=True), h5py.HardLink):
                raise ValueError("stoichiometry")
            try:
                validate_stoichiometry(artifact["stoichiometry"], summary)
            except OverflowError as error:
                raise ValueError("stoichiometry/Gibbs energy overflow") from error
        if "mace_reference" in result:
            from ase import units

            forces = read("mace_reference/forces", geometry, "eV/angstrom",
                          result["mace_reference"]["forces_ev_per_angstrom"])
            if not np.allclose(forces, -gradient * units.Hartree / units.Bohr, rtol=1e-10, atol=1e-10):
                raise ValueError("MACE reference forces and DFT gradient")
            if json.loads(artifact["mace_reference"].attrs["selection_json"]) != request["mace_reference"]:
                raise ValueError("MACE reference selection")
        if report := result.get("neb"):
            images = report["images"]
            shape = (len(images), *geometry)
            read("neb/positions", shape, "angstrom", report["positions"])
            forces = read("neb/forces", shape, "eV/angstrom")
            maxima = np.linalg.norm(forces, axis=2).max(axis=1)
            if not np.allclose(maxima, [img["max_force_ev_per_angstrom"] for img in images], rtol=1e-10, atol=1e-10):
                raise ValueError("neb image forces")
            read("neb/energies", (len(images),), "hartree", [image["energy_hartree"] for image in images])
        if report := result.get("vibrations"):
            from .vibrations import FRAMES_PER_MODE, modes_digest, playback_frames
            frequencies = report["frequencies_cm1"]
            n = len(frequencies)
            if not max(1, 3 * count - 6) <= n <= 3 * count - 5 or report["frames_per_mode"] != FRAMES_PER_MODE:
                raise ValueError("vibrations mode count")
            read("vibrations/frequencies", (n,), "cm^-1", frequencies)
            validate_infrared(artifact["vibrations"], read, report, request["conv_tol"])
            force_constants = read("vibrations/hessian", hessian, "hartree/bohr^2")
            modes = read("vibrations/modes", (n, *geometry), "amu^-1/2")
            if modes_digest(force_constants, modes) != report["modes_sha256"]:
                raise ValueError("vibrations modes or Hessian")
            expected = playback_frames(artifact["coordinates"][()], modes)
            frames = read("vibrations/playback", expected.shape, "angstrom", expected)
            if (artifact["vibrations"].attrs["source_job"] != request["vibration_source"]
                    or artifact["vibrations"].attrs.get("gradient_difference_step_bohr") != report.get("gradient_difference_step_bohr")
                    or hashlib.sha256(frames.astype("<f8").tobytes()).hexdigest() != report["frames_sha256"]):
                raise ValueError("vibrations playback")
        if report := result.get("transition"):
            from ase import units
            from .transition import aligned_rmsd, path_digest

            modes = report["frequencies_cm1"]
            read("transition/frequencies", (len(modes),), "cm^-1", modes)
            force_constants = read("transition/hessian", hessian, "hartree/bohr^2")
            metadata = artifact["transition"].attrs
            if (any(metadata[key] != report[key] for key in
                    ("source_job", "seed_image", "imaginary_count", "steps", "sella_version"))
                    or json.loads(metadata["branches_json"]) != report["branches"]):
                raise ValueError("transition report metadata")
            check_hessian_frequencies(request, coordinates, force_constants, modes, result["engine_version"],
                                      ase_masses=True)
            max_force = np.linalg.norm(gradient, axis=1).max() * units.Hartree / units.Bohr
            if not np.isclose(max_force, report["max_force_ev_per_angstrom"], atol=1e-7, rtol=1e-6):
                raise ValueError("transition saddle force")
            frames_by_branch = []
            source = request["transition"]
            for direction, branch in zip(("forward", "reverse"), report["branches"]):
                frames = read(f"transition/{direction}", (branch["steps"] + 1, *geometry), "angstrom")
                if not np.allclose(frames[0], coordinates, rtol=0, atol=1e-8):
                    raise ValueError("IRC start at saddle")
                for side in ("reactant", "product"):
                    rmsd = aligned_rmsd(source[side], frames[-1])
                    if not np.isclose(rmsd, branch[f"{side}_rmsd_angstrom"], rtol=1e-9, atol=1e-9):
                        raise ValueError("IRC endpoint RMSD")
                frames_by_branch.append(frames)
            if "path_sha256" in report and path_digest(force_constants, frames_by_branch) != report["path_sha256"]:
                raise ValueError("transition Hessian or IRC trajectory")
        if report := result.get("thermochemistry"):
            validate_thermochemistry(artifact, read, request["thermochemistry"], report)
        if report := result.get("refinement"):
            for key in ("energies_hartree", "reference_hartree", "triples_hartree"):
                read(f"refinement/{key}", (3,), "hartree", report[key])
            params = request["refinement"]
            read("refinement/geometries", (3, *geometry), "angstrom",
                 [params["reactant"], params["product"], coordinates])
            attrs = artifact["refinement"].attrs
            expected = {
                "method": report["method"], "orbital_count": report["orbital_count"],
                "reference": "all-electron RHF", "species_order": "reactant, product, saddle",
            }
            if any(np.shape(attrs[key]) != () or attrs[key] != value for key, value in expected.items()):
                raise ValueError("refinement metadata")
            if json.loads(attrs["baseline_json"]) != params["baseline"]:
                raise ValueError("refinement baseline")
        if report := result.get("solution"):
            from .thermochemistry import MODELS, MODE_CUTOFF, SOLVENTS

            modes = report["frequencies_cm1"]
            read("solution/positions", geometry, "angstrom", coordinates)
            force_constants = read("solution/hessian", hessian, "hartree/bohr^2")
            frequencies = read("solution/frequencies", (len(modes),), "cm^-1", modes)
            metadata = json.loads(artifact["solution"].attrs["report_json"])
            solvent = request["solution"]
            if (report["solvent"] != solvent or metadata["model"] != MODELS[solvent["model"]]
                    or metadata["medium"] != solvent["medium"] or metadata["dielectric"] != SOLVENTS[solvent["medium"]]
                    or metadata["optimizer"] != "ASE BFGS" or metadata["force_limit_ev_per_angstrom"] != 0.01
                    or metadata["pyscf_version"] != result["engine_version"]
                    or metadata["ase_version"] != report["ase_version"] or metadata["steps"] != report["steps"]
                    or metadata["input_sha256"] != hashlib.sha256(input_bytes).hexdigest()
                    or metadata["minimum_confirmed"] != report["minimum_confirmed"]
                    or report["minimum_confirmed"] != all(value > MODE_CUTOFF for value in modes)
                    or not np.isclose(metadata["electronic_hartree"], result["energy_hartree"], rtol=0, atol=1e-10)
                    or not np.isclose(metadata["max_force_ev_per_angstrom"], report["max_force_ev_per_angstrom"],
                                      rtol=1e-10, atol=1e-12)):
                raise ValueError("solution optimization report")
            stored_modes = metadata["frequencies_cm1"]
            if np.shape(stored_modes) != frequencies.shape or not np.allclose(stored_modes, frequencies, atol=1e-10, rtol=1e-10):
                raise ValueError("solution report frequencies")
            check_hessian_frequencies(request, coordinates, force_constants, modes, result["engine_version"])
        if report := result.get("solution_path"):
            from .thermochemistry import MODELS, MODE_CUTOFF
            from .transition import aligned_rmsd
            from pyscf.data import nist

            endpoints = {}
            if not isinstance(artifact.get("solution_path", getlink=True), h5py.HardLink):
                raise ValueError("solution_path")
            group = artifact["solution_path"]
            if not isinstance(group, h5py.Group):
                raise ValueError("solution_path")
            metadata = json.loads(group.attrs["report_json"])
            solvent = report["solvent"]
            if (metadata["path_verified"] != report["path_verified"]
                    or metadata["model"] != MODELS[solvent["model"]] or metadata["medium"] != solvent["medium"]):
                raise ValueError("solution_path verification")
            for index, species in enumerate(("reactant", "product", "saddle")):
                prefix = f"solution_path/{species}"
                positions = read(f"{prefix}/positions", geometry, "angstrom",
                                 coordinates if species == "saddle" else None)
                info = metadata[species]
                if species == "saddle":
                    if (not np.isclose(info["electronic_hartree"], result["energy_hartree"], rtol=0, atol=1e-10)
                            or info["branches"] != report["saddle"]["branches"]
                            or info["frequencies_cm1"] != report["saddle"]["frequencies_cm1"]):
                        raise ValueError("solution_path saddle")
                    modes = report["saddle"]["frequencies_cm1"]
                else:
                    endpoints[species] = positions
                    modes = info["frequencies_cm1"]
                    if (json.loads(artifact[prefix].attrs["report_json"]) != info
                            or info["minimum_confirmed"] != report["endpoint_minima"][index]
                            or info["minimum_confirmed"] != all(value > MODE_CUTOFF for value in modes)
                            or not np.isclose(info["electronic_hartree"], report["endpoint_energies_hartree"][index],
                                              rtol=0, atol=1e-10)):
                        raise ValueError(prefix)
                if not 1 <= len(modes) <= 3 * count:
                    raise ValueError(prefix)
                read(f"{prefix}/frequencies", (len(modes),), "cm^-1", modes)
                read(f"{prefix}/hessian", hessian, "hartree/bohr^2")
            barriers = metadata["electronic_barriers_kj_mol"]
            if report["path_verified"]:
                factor = nist.HARTREE2J * nist.AVOGADRO / 1000
                for direction, endpoint in zip(("forward", "reverse"), report["endpoint_energies_hartree"]):
                    if not np.isclose(barriers[direction], (result["energy_hartree"] - endpoint) * factor,
                                      rtol=1e-8, atol=1e-5):
                        raise ValueError("solution_path barrier")
            elif barriers is not None:
                raise ValueError("solution_path unverified barrier")
            trajectory = hashlib.sha256()
            for i, (direction, length) in enumerate(zip(("forward", "reverse"), report["lengths"])):
                if length:
                    frames = read(f"solution_path/saddle/irc_{direction}", (length, *geometry), "angstrom")
                    if not np.allclose(frames[0], coordinates, rtol=0, atol=1e-8):
                        raise ValueError("solution IRC start at saddle")
                    branch = report["saddle"]["branches"][i]
                    for side, relaxed in endpoints.items():
                        if not np.isclose(aligned_rmsd(relaxed, frames[-1]), branch[f"{side}_rmsd_angstrom"],
                                          rtol=1e-9, atol=1e-9):
                            raise ValueError("solution IRC endpoint RMSD")
                    trajectory.update(frames.astype("<f8").tobytes())
            if trajectory.hexdigest() != report["frames_sha256"]:
                raise ValueError("solution_path trajectory")
        if report := result.get("dynamics"):
            frames = report["frames"]
            shape = (frames, *geometry)
            positions = read("dynamics/positions_angstrom", shape, None)
            if (hashlib.sha256(positions.astype("<f8").tobytes()).hexdigest() != report["frames_sha256"]
                    or not np.allclose(positions[0], coordinates, rtol=0, atol=1e-10)):
                raise ValueError("dynamics/positions_angstrom")
            read("dynamics/momenta_ase", shape, "sqrt(eV * atomic mass unit)")
            read("dynamics/atomic_numbers", (count,), None, [atom["atomic_number"] for atom in atoms])
            read("dynamics/time_fs", (frames,), None, np.arange(frames) * report["input"]["timestep_fs"])
            for key in ("potential_ev", "kinetic_ev", "temperature_k"):
                values = read(f"dynamics/{key}", (frames,), None)
                if key != "potential_ev" and (values < 0).any():
                    raise ValueError(key)
        for field in result.get("fields", []):
            read(f"fields/{field}", (40, 40, 40),
                 "electron/bohr^3" if field == "density" else "bohr^-3/2")
        if grid:
            from ase import units

            if gradient is None or request["method"] not in ("RKS", "UKS"):
                return None
            # Old files do not record how PySCF differentiated the integration grid.
            response = artifact["gradient"].attrs.get("grid_response")
            libxc = artifact.attrs.get("libxc_version")
            if not isinstance(response, (bool, np.bool_)) or not isinstance(libxc, str) or not libxc:
                return None
            return {"grid_response": bool(response), "libxc": libxc,
                    "forces": (-gradient * units.Hartree / units.Bohr).tolist()}


def serve():
    # A missing dependency or worker failure must not mark the history as corrupt.
    import h5py  # noqa: F401
    import numpy  # noqa: F401

    request = json.loads(sys.stdin.buffer.read(65537))
    try:
        data = validate(Path(request["directory"]), request["coordinates"], grid=request.get("grid", False))
    except (ValueError, OSError, TypeError, KeyError, IndexError, RuntimeError):
        print('{"valid":false}')
    else:
        print(json.dumps({"valid": True, "grid": data}, allow_nan=False))
