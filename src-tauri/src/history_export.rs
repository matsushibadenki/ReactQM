//! Export the same checked project that a history restore would open.
use crate::{
    catalog::{Catalog, CatalogState},
    document::Document,
    project::{atomic_write, Calculation},
    settings::CalculationSettings,
    thermochemistry::{Medium, SolventModel, StandardState},
};
use serde::{Deserialize, Serialize};
use std::{collections::HashSet, path::Path};
use tauri::{Emitter, Manager};

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Format {
    Xyz,
    Csv,
    Trajectory,
}

fn workflow(c: &Calculation) -> &'static str {
    if c.optimization.is_some() {
        "optimization"
    } else if c.vibrations.is_some() {
        "harmonic_analysis"
    } else if let Some(neb) = &c.neb {
        if neb.climb {
            "ci_neb"
        } else {
            "neb"
        }
    } else if c.transition.is_some() {
        "transition_state"
    } else if c.solution_path.is_some() {
        "solution_path"
    } else if c.solution.is_some() {
        "solution_optimization"
    } else if c.thermochemistry.is_some() {
        "thermochemistry"
    } else if c.stoichiometry.is_some() {
        "stoichiometry"
    } else if c.dynamics.is_some() {
        "molecular_dynamics"
    } else if c.refinement.is_some() {
        "refinement"
    } else if c.mace_reference.is_some() {
        "mace_reference"
    } else if c.escalation.is_some() {
        "correlation_selection"
    } else if c.xtb_followup.is_some() {
        "xtb_followup"
    } else {
        "single_point"
    }
}

#[derive(Serialize)]
struct Summary<'a> {
    job_id: &'a str,
    input_sha256: &'a str,
    name: String,
    formula: String,
    workflow: &'static str,
    charge: i32,
    multiplicity: u32,
    method: &'a str,
    basis_or_model: &'a str,
    xc: Option<&'a str>,
    grid_level: Option<u32>,
    engine_version: &'a str,
    converged: bool,
    elapsed_seconds: f64,
    optimization_steps: Option<u32>,
    max_force_ev_per_angstrom: Option<f64>,
    ensemble: Option<crate::dynamics::Ensemble>,
    timestep_fs: Option<f64>,
    steps: Option<u32>,
    frequencies_cm1: Option<String>,
    ir_intensities_km_mol: Option<String>,
    max_cycle: Option<u32>,
    scf_tolerance_hartree: Option<f64>,
    energy_hartree: Option<f64>,
    energy_role: &'static str,
    temperature_kelvin: Option<f64>,
    solvent_model: Option<SolventModel>,
    solvent: Option<Medium>,
    standard_state: Option<StandardState>,
    reaction_g_1atm_kj_mol: Option<f64>,
    reaction_g_1m_kj_mol: Option<f64>,
}

// Preserve mode order inside a single spreadsheet cell.
fn list(values: &[f64]) -> String {
    format!(
        "[{}]",
        values
            .iter()
            .map(f64::to_string)
            .collect::<Vec<_>>()
            .join(",")
    )
}

fn summary<'a>(
    doc: &Document,
    c: &'a Calculation,
    settings: &'a CalculationSettings,
) -> Summary<'a> {
    use crate::{escalation::Decision, refinement::Method, xtb_followup};
    let solvent = c
        .solution
        .as_ref()
        .map(|r| r.solvent)
        .or_else(|| c.solution_path.as_ref().map(|r| r.solvent))
        .or_else(|| c.thermochemistry.as_ref().and_then(|r| r.solvent));
    let thermal = c.thermochemistry.as_ref();
    let stoich = c.stoichiometry.as_ref();
    let correlated = c.refinement.as_ref().map(|r| r.method).or_else(|| {
        match c.escalation.as_ref()?.policy_v1.decision {
            Decision::Mp2 => Some(Method::Mp2),
            Decision::Ccsdt => Some(Method::Ccsdt),
            _ => None,
        }
    });
    let energy_role = if stoich.is_some()
        || (c.escalation.is_some() && correlated.is_none())
        || c.xtb_followup
            .as_ref()
            .is_some_and(|r| r.policy_v1.decision != xtb_followup::Decision::Dft)
    {
        "no_single_calculated_energy"
    } else if c.mace.is_some() {
        "model_potential"
    } else if thermal.is_some() {
        "gas_phase_saddle"
    } else if c.refinement.is_some() || c.transition.is_some() || c.solution_path.is_some() {
        "saddle"
    } else if c.neb.is_some() {
        "reactant"
    } else if c.dynamics.is_some() {
        "initial_potential"
    } else {
        "electronic"
    };
    let scf = matches!(c.method.as_str(), "RHF" | "UHF" | "RKS" | "UKS");
    let has_energy = energy_role != "no_single_calculated_energy";
    let name = if doc.name.trim_start().starts_with(['=', '+', '-', '@'])
        || doc.name.starts_with(['\t', '\r', '\n'])
    {
        format!("'{}", doc.name)
    } else {
        doc.name.clone()
    };
    Summary {
        job_id: &c.job_id,
        input_sha256: &c.input_hash,
        name,
        formula: doc.formula(),
        workflow: workflow(c),
        charge: doc.charge,
        multiplicity: doc.spin + 1,
        method: match correlated {
            Some(Method::Mp2) => "MP2",
            Some(Method::Ccsdt) => "CCSD(T)",
            None => &c.method,
        },
        basis_or_model: &c.basis,
        xc: settings.xc.as_deref(),
        grid_level: settings.grid_level,
        engine_version: &c.engine_version,
        converged: c.converged,
        elapsed_seconds: c.elapsed_seconds,
        optimization_steps: c.optimization.as_ref().map(|r| r.steps),
        max_force_ev_per_angstrom: c.optimization.as_ref().map(|r| r.max_force_ev_per_angstrom),
        ensemble: c.dynamics.as_ref().map(|r| r.input.ensemble),
        timestep_fs: c.dynamics.as_ref().map(|r| r.input.timestep_fs),
        steps: c.dynamics.as_ref().map(|r| r.input.steps),
        frequencies_cm1: c.vibrations.as_ref().map(|r| list(&r.frequencies_cm1)),
        ir_intensities_km_mol: c
            .vibrations
            .as_ref()
            .and_then(|r| r.ir_intensities_km_mol.as_deref())
            .map(list),
        max_cycle: (c.mace.is_none() && has_energy).then_some(settings.max_cycle),
        scf_tolerance_hartree: (scf && has_energy).then_some(settings.conv_tol),
        energy_hartree: has_energy.then_some(c.energy_hartree),
        energy_role,
        temperature_kelvin: thermal
            .map(|r| r.temperature_kelvin)
            .or_else(|| stoich.map(|r| r.temperature_kelvin))
            .or_else(|| c.dynamics.as_ref().map(|r| r.input.temperature_k)),
        solvent_model: solvent.map(|s| s.model),
        solvent: solvent.map(|s| s.medium),
        standard_state: thermal.map(|r| r.standard_state),
        reaction_g_1atm_kj_mol: stoich.map(|r| r.atmosphere_kj_mol.reaction),
        reaction_g_1m_kj_mol: stoich.map(|r| r.molar_kj_mol.reaction),
    }
}

fn export_bytes(store: &Catalog, ids: &[String], format: Format) -> Result<Vec<u8>, String> {
    if ids.is_empty()
        || ids.len() > 100
        || ids.iter().collect::<HashSet<_>>().len() != ids.len()
        || (format == Format::Trajectory && ids.len() != 1)
    {
        return Err("export_selection".into());
    }
    let mut xyz = Vec::new();
    let mut csv = csv::WriterBuilder::new()
        .terminator(csv::Terminator::CRLF)
        .from_writer(Vec::new());
    for id in ids {
        let project = store.restore_checked(id)?;
        let doc = project.document.ok_or("artifact_invalid")?;
        let c = project.calculation.ok_or("artifact_invalid")?;
        if format == Format::Csv {
            csv.serialize(summary(&doc, &c, &project.settings))
                .map_err(|_| "export_write")?;
            continue;
        }
        let comment = format!(
            "{} job_id={} charge={} multiplicity={} unit=angstrom",
            doc.formula(),
            id,
            doc.charge,
            doc.spin + 1
        );
        if format == Format::Trajectory {
            let report = c.dynamics.ok_or("export_selection")?;
            for (i, frame) in report
                .read_frames(&store.directory(id)?, &doc)?
                .iter()
                .enumerate()
            {
                frame
                    .write_xyz(
                        &mut xyz,
                        &format!(
                            "{comment} frame={i} time_fs={}",
                            i as f64 * report.input.timestep_fs
                        ),
                    )
                    .map_err(|_| "export_write")?;
            }
        } else {
            doc.write_xyz(&mut xyz, &comment)
                .map_err(|_| "export_write")?;
        }
    }
    if format == Format::Csv {
        csv.into_inner().map_err(|_| "export_write".into())
    } else {
        Ok(xyz)
    }
}

pub fn save(store: &Catalog, ids: &[String], format: Format, path: &Path) -> Result<(), String> {
    let bytes = export_bytes(store, ids, format)?;
    atomic_write(path, &bytes).map_err(|_| "export_write".into())
}

#[tauri::command]
pub async fn export_history(
    app: tauri::AppHandle,
    ids: Vec<String>,
    format: Format,
) -> Result<bool, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let (extension, stem) = match format {
            Format::Csv => ("csv", "results"),
            Format::Xyz => ("xyz", "structures"),
            Format::Trajectory => ("xyz", "trajectory"),
        };
        let path = rfd::FileDialog::new()
            .add_filter(extension.to_uppercase(), &[extension])
            .set_file_name(format!("reactqm-{stem}.{extension}"))
            .save_file();
        let Some(path) = path else { return Ok(false) };
        let result = save(app.state::<CatalogState>().get()?, &ids, format, &path);
        if result.is_err() {
            let _ = app.emit("job-history-changed", ());
        }
        result.map(|()| true)
    })
    .await
    .map_err(|e| e.to_string())?
}
