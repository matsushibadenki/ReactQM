"""Validate the scientific payload of a checksum-verified desktop result."""
import hashlib
import json
from pathlib import Path
import sys


def validate(directory, coordinates):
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
        if gradient_required or "gradient" in artifact:
            read("gradient", geometry, "hartree/bohr")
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
            read("neb/forces", shape, "eV/angstrom")
            read("neb/energies", (len(images),), "hartree", [image["energy_hartree"] for image in images])
        if report := result.get("transition"):
            modes = report["frequencies_cm1"]
            read("transition/frequencies", (len(modes),), "cm^-1", modes)
            read("transition/hessian", hessian, "hartree/bohr^2")
            for direction, branch in zip(("forward", "reverse"), report["branches"]):
                read(f"transition/{direction}", (branch["steps"] + 1, *geometry), "angstrom")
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


def serve():
    # A missing dependency or worker failure must not mark the history as corrupt.
    import h5py  # noqa: F401
    import numpy  # noqa: F401

    request = json.loads(sys.stdin.buffer.read(65537))
    try:
        validate(Path(request["directory"]), request["coordinates"])
    except (ValueError, OSError, TypeError, KeyError, IndexError, RuntimeError):
        print('{"valid":false}')
    else:
        print('{"valid":true}')
