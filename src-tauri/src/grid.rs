//! Compare checked gas-phase single points at a fixed geometry.
use crate::{
    catalog::{Catalog, CatalogState},
    jobs::JobRequest,
    settings::CalculationSettings,
};
use serde::{Deserialize, Serialize};
use tauri::{Emitter, Manager};

#[derive(Deserialize)]
pub(crate) struct GridData {
    grid_response: bool,
    libxc: String,
    forces: Vec<[f64; 3]>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Comparison {
    ids: [String; 2],
    energies: [f64; 2],
    difference_hartree: f64,
    max_force_difference: f64,
    atom_number: usize,
    rms_force_difference: f64,
    settings: CalculationSettings,
    formula: String,
    charge: i32,
    multiplicity: u32,
    engine: String,
    libxc: String,
}

pub fn counterpart(store: &Catalog, id: &str, revision: u64) -> Result<JobRequest, String> {
    store.checked_grid(id)?;
    let mut next = store.retry_source(id)?.retry(revision)?;
    let settings = next.settings.as_mut().ok_or("grid_source")?;
    settings.grid_level = match settings.grid_level {
        Some(3) => Some(5),
        Some(5) => Some(3),
        _ => return Err("grid_source".into()),
    };
    next.validate()?;
    Ok(next)
}

pub fn compare(store: &Catalog, ids: &[String]) -> Result<Comparison, String> {
    let [a, b] = ids else {
        return Err("grid_pair".into());
    };
    if a == b {
        return Err("grid_pair".into());
    }
    let mut pair = [store.checked_grid(a)?, store.checked_grid(b)?];
    pair.sort_by_key(|(project, _)| project.settings.grid_level);
    let [(low, coarse), (high, fine)] = pair;
    if low.settings.grid_level != Some(3) || high.settings.grid_level != Some(5) {
        return Err("grid_pair".into());
    }
    let geometry = low.document.ok_or("artifact_invalid")?;
    let other = high.document.ok_or("artifact_invalid")?;
    if geometry.atoms != other.atoms
        || geometry.charge != other.charge
        || geometry.spin != other.spin
    {
        return Err("grid_geometry".into());
    }
    let low_result = low.calculation.ok_or("artifact_invalid")?;
    let high_result = high.calculation.ok_or("artifact_invalid")?;
    let mut equivalent = high.settings;
    equivalent.grid_level = Some(3);
    if equivalent != low.settings
        || low_result.engine_version != high_result.engine_version
        || coarse.libxc != fine.libxc
        || coarse.grid_response != fine.grid_response
    {
        return Err("grid_conditions".into());
    }
    let count = geometry.atoms.len();
    if fine.forces.len() != count || coarse.forces.len() != count {
        return Err("artifact_invalid".into());
    }
    let mut sum = 0.;
    let mut max = 0.;
    let mut atom_number = 1;
    for (i, (f5, f3)) in fine.forces.iter().zip(&coarse.forces).enumerate() {
        let squared: f64 = f5.iter().zip(f3).map(|(x, y)| (x - y).powi(2)).sum();
        sum += squared;
        if squared > max {
            max = squared;
            atom_number = i + 1;
        }
    }
    let difference_hartree = high_result.energy_hartree - low_result.energy_hartree;
    if !sum.is_finite() || !difference_hartree.is_finite() {
        return Err("artifact_invalid".into());
    }
    Ok(Comparison {
        ids: [low_result.job_id, high_result.job_id],
        energies: [low_result.energy_hartree, high_result.energy_hartree],
        difference_hartree,
        max_force_difference: max.sqrt(),
        atom_number,
        rms_force_difference: (sum / count as f64).sqrt(),
        settings: low.settings,
        formula: geometry.formula(),
        charge: geometry.charge,
        multiplicity: geometry.spin + 1,
        engine: low_result.engine_version,
        libxc: coarse.libxc,
    })
}

#[tauri::command]
pub async fn compare_dft_grids(
    app: tauri::AppHandle,
    ids: Vec<String>,
) -> Result<Comparison, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let result = compare(app.state::<CatalogState>().get()?, &ids);
        if result
            .as_ref()
            .err()
            .is_some_and(|err| err == "artifact_invalid")
        {
            let _ = app.emit("job-history-changed", ());
        }
        result
    })
    .await
    .map_err(|e| e.to_string())?
}
