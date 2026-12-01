"""Validate the scientific payload of a checksum-verified desktop result."""
import hashlib
import json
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


def validate(directory, coordinates, *, grid=False):
    import h5py
    import numpy as np

    result = json.loads((directory / "result.json").read_bytes())
    request = json.loads((directory / "input.json").read_bytes())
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

        if request["method"] in ("RHF", "UHF", "RKS", "UKS"):
            attrs = artifact.attrs
            if request.get("settings") is not None and json.loads(attrs["settings_json"]) != request["settings"]:
                raise ValueError("calculation settings")
            spin = request["document"]["spin"]
            expected = {"method": request["method"], "basis": request["basis"]}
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
            read("forces", geometry, "eV/angstrom", mace["forces_ev_per_angstrom"])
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
        for name in ("escalation", "xtb_followup"):
            if name in result:
                group = artifact.get(name, getlink=True)
                if (not isinstance(group, h5py.HardLink)
                        or json.loads(artifact[name].attrs["report_json"]) != result[name]):
                    raise ValueError(name)
        if summary := result.get("stoichiometry"):
            if not isinstance(artifact.get("stoichiometry", getlink=True), h5py.HardLink):
                raise ValueError("stoichiometry")
            group = artifact["stoichiometry"]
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
            for role in ("reactants", "products"):
                terms = [{key: item[key] for key in ("job_id", "coefficient", "name")}
                         for item in report[role]]
                if terms != summary[role] or report["species_counts"][role] != summary[role[:-1] + "_count"]:
                    raise ValueError(f"stoichiometry/{role}")
            saddle = report["saddle"]
            if (saddle["job_id"] if saddle else None) != summary["saddle"]:
                raise ValueError("stoichiometry/saddle")
        if "mace_reference" in result:
            read("mace_reference/forces", geometry, "eV/angstrom",
                 result["mace_reference"]["forces_ev_per_angstrom"])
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
            from ase.data import atomic_masses
            import pyscf
            from pyscf import gto
            from pyscf.hessian import thermo
            from .transition import aligned_rmsd, path_digest

            modes = report["frequencies_cm1"]
            read("transition/frequencies", (len(modes),), "cm^-1", modes)
            force_constants = read("transition/hessian", hessian, "hartree/bohr^2")
            metadata = artifact["transition"].attrs
            if (any(metadata[key] != report[key] for key in
                    ("source_job", "seed_image", "imaginary_count", "steps", "sella_version"))
                    or json.loads(metadata["branches_json"]) != report["branches"]):
                raise ValueError("transition report metadata")
            # Reproject with the producing PySCF version to preserve older results across upgrades.
            if pyscf.__version__ == result["engine_version"]:
                numbers = [atom["atomic_number"] for atom in atoms]
                doc = request["document"]
                mol = gto.M(atom=list(zip(numbers, coordinates, strict=True)), unit="Angstrom",
                            basis=request["basis"], charge=doc["charge"], spin=doc["spin"], verbose=0)
                derived = thermo.harmonic_analysis(mol, force_constants, imaginary_freq=False,
                                                   mass=atomic_masses[numbers])["freq_wavenumber"]
                if derived.shape != (len(modes),) or not np.allclose(derived, modes, atol=1e-4, rtol=1e-8):
                    raise ValueError("transition Hessian frequencies")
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
            for species in ("reactant", "product", "saddle"):
                modes = report[species]["frequencies_cm1"]
                read(f"thermochemistry/{species}/frequencies", (len(modes),), "cm^-1", modes)
        if report := result.get("refinement"):
            for key in ("energies_hartree", "reference_hartree", "triples_hartree"):
                read(f"refinement/{key}", (3,), "hartree", report[key])
            params = request["refinement"]
            read("refinement/geometries", (3, *geometry), "angstrom",
                 [params["reactant"], params["product"], coordinates])
        if report := result.get("solution"):
            modes = report["frequencies_cm1"]
            read("solution/positions", geometry, "angstrom", coordinates)
            read("solution/hessian", hessian, "hartree/bohr^2")
            read("solution/frequencies", (len(modes),), "cm^-1", modes)
        if report := result.get("solution_path"):
            for species in ("reactant", "product", "saddle"):
                prefix = f"solution_path/{species}"
                saddle = report["saddle"] if species == "saddle" else None
                modes = saddle["frequencies_cm1"] if saddle else None
                read(f"{prefix}/positions", geometry, "angstrom", coordinates if saddle else None)
                frequencies = read(f"{prefix}/frequencies", (len(modes) if modes is not None else None,),
                                   "cm^-1", modes)
                if frequencies.size > 3 * count:
                    raise ValueError(prefix)
                read(f"{prefix}/hessian", hessian, "hartree/bohr^2")
            trajectory = hashlib.sha256()
            for direction, length in zip(("forward", "reverse"), report["lengths"]):
                if length:
                    frames = read(f"solution_path/saddle/irc_{direction}", (length, *geometry), "angstrom")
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
            if artifact.attrs["pyscf_version"] != result["engine_version"]:
                raise ValueError("PySCF version")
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
