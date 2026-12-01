"""Gas-phase projected harmonic modes and illustrative Cartesian playback."""
import hashlib

import numpy as np
from scipy.constants import Avogadro, atomic_mass, c, elementary_charge, epsilon_0

FRAMES_PER_MODE = 24
AMPLITUDE_ANGSTROM = 0.15
IR_STEP = 0.001  # bohr * sqrt(amu), in the mass-normalized mode coordinate
IR_CONV_TOL = 1e-12
IR_KM_PER_MOL = Avogadro * elementary_charge**2 / (12 * epsilon_0 * c**2 * atomic_mass * 1000)


def playback_frames(coordinates, modes):
    amplitude = np.linalg.norm(modes, axis=2).max(axis=1)
    if not np.all(np.isfinite(amplitude) & (amplitude > 0)):
        raise ValueError("Invalid normal mode")
    displacement = modes * (AMPLITUDE_ANGSTROM / amplitude[:, None, None])
    phase = np.sin(2 * np.pi * np.arange(FRAMES_PER_MODE) / FRAMES_PER_MODE)
    return (coordinates + phase[None, :, None, None] * displacement[:, None]).astype("<f8")


def modes_digest(hessian, modes):
    digest = hashlib.sha256(hessian.astype("<f8").tobytes())
    digest.update(modes.astype("<f8").tobytes())
    return digest.hexdigest()


def gradient_difference(request, coordinates, step_bohr):
    from pyscf.lib import param
    from .calculation import evaluate

    document = request["document"]

    def gradient_at(positions):
        atoms = [{**atom, "position_angstrom": xyz.tolist()}
                 for atom, xyz in zip(document["atoms"], positions, strict=True)]
        displaced = {**request, "document": {**document, "atoms": atoms}}
        return evaluate(displaced, lambda _: None)[1]

    count = len(coordinates)
    hessian = np.empty((count, count, 3, 3))
    for atom in range(count):
        for axis in range(3):
            delta = np.zeros_like(coordinates)
            delta[atom, axis] = step_bohr * param.BOHR
            hessian[atom, :, axis, :] = (
                gradient_at(coordinates + delta) - gradient_at(coordinates - delta)
            ) / (2 * step_bohr)
    return (hessian + hessian.transpose(1, 0, 3, 2)) / 2


def infrared(group, solver, modes):
    molecule = solver.mol
    equilibrium = molecule.atom_coords()  # bohr
    density = solver.make_rdm1()
    scanner = solver.as_scanner()
    scanner.conv_tol = min(solver.conv_tol, IR_CONV_TOL)
    scanner.chkfile = None
    scanner.callback = None
    ir = group.create_group("infrared")
    ir.create_dataset("scf_tolerance", data=scanner.conv_tol).attrs["unit"] = "hartree"
    ir.create_dataset("step", data=IR_STEP).attrs["unit"] = "bohr*sqrt(amu)"
    dipoles = np.empty((len(modes), 2, 3))
    for index, mode in enumerate(modes):
        for side, sign in enumerate((-1, 1)):
            displaced = molecule.set_geom_(equilibrium + sign * IR_STEP * mode, unit="Bohr", inplace=False)
            energy = scanner(displaced, dm0=density)
            if not scanner.converged or not np.isfinite(energy):
                ir.attrs["error"] = "not_converged"
                return {"ir_error": "not_converged"}
            dipoles[index, side] = scanner.dip_moment(unit="AU", origin=(0, 0, 0), verbose=0)
    derivatives = (dipoles[:, 1] - dipoles[:, 0]) / (2 * IR_STEP)
    intensities = IR_KM_PER_MOL * np.sum(derivatives**2, axis=1)
    if not np.isfinite(intensities).all():
        raise ValueError("Non-finite IR intensity")
    ir.create_dataset("dipoles_minus_plus", data=dipoles).attrs["unit"] = "e*bohr"
    ir.create_dataset("intensities", data=intensities).attrs["unit"] = "km/mol"
    return {"ir_intensities_km_mol": intensities.tolist()}


def write(artifact, solver, coordinates, directory, request):
    from pyscf.hessian import thermo

    # PySCF's unrestricted response solver requires occupied beta orbitals.
    step_bohr = 0.001 if solver.mol.nelec[1] == 0 else None
    hessian = (solver.Hessian().kernel() if step_bohr is None
               else gradient_difference(request, coordinates, step_bohr))
    analysis = thermo.harmonic_analysis(solver.mol, hessian, imaginary_freq=False)
    frequencies = analysis["freq_wavenumber"]
    modes = analysis["norm_mode"]
    frames = playback_frames(coordinates, modes)
    group = artifact.create_group("vibrations")
    group.attrs["source_job"] = request["vibration_source"]
    if step_bohr is not None:
        group.attrs["gradient_difference_step_bohr"] = step_bohr
    group.create_dataset("hessian", data=hessian).attrs["unit"] = "hartree/bohr^2"
    group.create_dataset("frequencies", data=frequencies).attrs["unit"] = "cm^-1"
    group.create_dataset("modes", data=modes).attrs["unit"] = "amu^-1/2"
    # Store playback positions alongside the modes. The desktop verifies their
    # digest against trajectory.bin before it renders any frame.
    group.create_dataset("playback", data=frames, compression="gzip").attrs["unit"] = "angstrom"
    with (directory / "trajectory.bin").open("xb") as stream:
        stream.write(frames.tobytes())
    report = {
        "source_job": request["vibration_source"],
        "frequencies_cm1": frequencies.tolist(),
        **infrared(group, solver, modes),
        "modes_sha256": modes_digest(hessian, modes),
        "frames_per_mode": FRAMES_PER_MODE,
        "frames_sha256": hashlib.sha256(frames.tobytes()).hexdigest(),
    }
    if step_bohr is not None:
        report["gradient_difference_step_bohr"] = step_bohr
    return report
