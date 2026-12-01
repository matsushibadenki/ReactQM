use crate::{catalog::Catalog, document::Document, jobs::JobRequest};
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Report {
    pub source_job: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gradient_difference_step_bohr: Option<f64>,
    pub frequencies_cm1: Vec<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ir_intensities_km_mol: Option<Vec<f64>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ir_error: Option<String>,
    pub frames_per_mode: usize,
    pub modes_sha256: String,
    pub frames_sha256: String,
}
impl Report {
    pub fn frame_count(&self) -> usize {
        self.frames_per_mode * self.frequencies_cm1.len()
    }

    pub fn valid(&self, document: &Document) -> bool {
        let count = document.atoms.len();
        let electrons = document
            .atoms
            .iter()
            .map(|atom| i32::from(atom.atomic_number))
            .sum::<i32>()
            - document.charge;
        let difference_step = (electrons == document.spin as i32).then_some(0.001);
        self.gradient_difference_step_bohr == difference_step
            && (2..=16).contains(&count)
            && ((3 * count - 6).max(1)..=3 * count - 5).contains(&self.frequencies_cm1.len())
            && self.ir_error.as_ref().is_none_or(|error| {
                error == "not_converged" && self.ir_intensities_km_mol.is_none()
            })
            && self.ir_intensities_km_mol.as_ref().is_none_or(|values| {
                values.len() == self.frequencies_cm1.len()
                    && values
                        .iter()
                        .all(|value| value.is_finite() && *value >= 0.0)
            })
            && self.frames_per_mode == 24
            && self.frequencies_cm1.iter().all(|value| value.is_finite())
            && self.modes_sha256.len() == 64
            && self.modes_sha256.bytes().all(|b| b.is_ascii_hexdigit())
            && self.frames_sha256.len() == 64
            && self.frames_sha256.bytes().all(|b| b.is_ascii_hexdigit())
            && uuid::Uuid::parse_str(&self.source_job).is_ok()
    }
}

pub fn from_optimization(store: &Catalog, id: &str, revision: u64) -> Result<JobRequest, String> {
    let project = store.restore_checked(id)?;
    let result = project.calculation.ok_or("vibration_source")?;
    result.optimization.ok_or("vibration_source")?;
    let mut job = JobRequest::with_settings(
        project.document.ok_or("no_document")?,
        revision,
        project.settings,
    )?;
    job.vibration_source = Some(id.into());
    job.validate()?;
    Ok(job)
}
