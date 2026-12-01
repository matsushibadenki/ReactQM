use crate::{document::Document, settings::CalculationSettings};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::Path,
};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct OptimizationResult {
    pub steps: u32,
    pub max_force_ev_per_angstrom: f64,
    pub ase_version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gradient_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub positions_angstrom: Vec<[f64; 3]>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct DftGradient {
    pub sha256: String,
    pub libxc_version: String,
    pub grid_response: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Calculation {
    pub job_id: String,
    pub input_hash: String,
    pub method: String,
    pub basis: String,
    pub energy_hartree: f64,
    pub converged: bool,
    pub engine_version: String,
    pub elapsed_seconds: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub settings: Option<CalculationSettings>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub optimization: Option<OptimizationResult>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub vibrations: Option<crate::vibrations::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub spin_squared: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dft_gradient: Option<DftGradient>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub fields: Vec<crate::fields::Field>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub neb: Option<crate::neb::NebResult>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub transition: Option<crate::transition::TransitionResult>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thermochemistry: Option<crate::thermochemistry::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refinement: Option<crate::refinement::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dynamics: Option<crate::dynamics::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub solution: Option<crate::solution::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub solution_path: Option<crate::solution_path::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stoichiometry: Option<crate::stoichiometry::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mace: Option<crate::mace::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mace_reference: Option<crate::mace_reference::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub escalation: Option<crate::escalation::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub xtb_followup: Option<crate::xtb_followup::Report>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub xtb_max_force: Option<f64>,
}

impl Calculation {
    fn has_other_result_kind(&self) -> bool {
        !self.fields.is_empty()
            || self.mace.is_some()
            || self.optimization.is_some()
            || self.neb.is_some()
            || self.transition.is_some()
            || self.thermochemistry.is_some()
            || self.refinement.is_some()
            || self.dynamics.is_some()
            || self.solution.is_some()
            || self.solution_path.is_some()
            || self.stoichiometry.is_some()
            || self.mace_reference.is_some()
    }

    pub fn validate(&self, document: &Document) -> Result<(), String> {
        if let Some(gradient) = &self.dft_gradient {
            if !matches!(self.method.as_str(), "RKS" | "UKS")
                || gradient.sha256.len() != 64
                || !gradient.sha256.bytes().all(|byte| byte.is_ascii_hexdigit())
                || gradient.libxc_version.is_empty()
                || gradient.libxc_version.len() > 64
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.vibrations {
            if !report.valid(document)
                || self.has_other_result_kind()
                || self.escalation.is_some()
                || self.xtb_followup.is_some()
                || !matches!(self.method.as_str(), "RHF" | "UHF" | "RKS" | "UKS")
            {
                return Err("result_invalid".into());
            }
        }
        if self.xtb_max_force.is_some_and(|force| {
            self.method != crate::settings::SCREENING
                || self.xtb_followup.is_some()
                || !force.is_finite()
                || force < 0.0
        }) {
            return Err("result_invalid".into());
        }
        if let Some(report) = &self.xtb_followup {
            if !report.valid(document, self.energy_hartree)
                || self.settings.as_ref() != Some(&report.policy_v1.settings())
                || self.has_other_result_kind()
                || self.escalation.is_some()
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.escalation {
            if !report.valid(document, self.energy_hartree)
                || self.settings.as_ref() != Some(&crate::escalation::settings())
                || self.has_other_result_kind()
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.mace_reference {
            if !report.selection.valid()
                || self.settings.as_ref() != Some(&crate::mace_reference::settings())
                || report.forces_ev_per_angstrom.len() != document.atoms.len()
                || report
                    .forces_ev_per_angstrom
                    .iter()
                    .flatten()
                    .any(|value| !value.is_finite())
                || !self.fields.is_empty()
                || self.mace.is_some()
                || self.optimization.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
            {
                return Err("result_invalid".into());
            }
        }
        if self.method == crate::mace::METHOD || self.mace.is_some() {
            if self.method != crate::mace::METHOD
                || self.basis != crate::mace::MODEL
                || self.settings.is_some()
                || self.spin_squared.is_some()
                || !self.fields.is_empty()
                || self.optimization.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
                || uuid::Uuid::parse_str(&self.job_id).is_err()
                || self.input_hash != document.fingerprint()
                || !self.converged
                || !self.elapsed_seconds.is_finite()
                || self.elapsed_seconds < 0.0
                || self.engine_version.is_empty()
                || self.engine_version.len() > 64
                || !self
                    .mace
                    .as_ref()
                    .is_some_and(|report| report.valid(document, self.energy_hartree))
            {
                return Err("result_invalid".into());
            }
            return Ok(());
        }
        if let Some(report) = &self.stoichiometry {
            if !report.valid()
                || self.optimization.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.dynamics.is_some()
                || !self.fields.is_empty()
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.solution_path {
            report.validate(document, self.energy_hartree)?;
            if self.method != "RHF"
                || document.spin != 0
                || self.solution.is_some()
                || self.optimization.is_some()
                || self.dynamics.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || !self.fields.is_empty()
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.solution {
            if !report.valid(document)
                || self.method != "RHF"
                || document.spin != 0
                || self.optimization.is_some()
                || self.dynamics.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || !self.fields.is_empty()
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.dynamics {
            if !report.valid()
                || !(2..=10).contains(&document.atoms.len())
                || self.optimization.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || !self.fields.is_empty()
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(report) = &self.refinement {
            if self.optimization.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.method != "RHF"
                || !self.fields.is_empty()
                || self.spin_squared.is_some()
            {
                return Err("result_invalid".into());
            }
            report.validate(document, self.energy_hartree)?;
        }
        if let Some(report) = &self.thermochemistry {
            if self.optimization.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || !self.fields.is_empty()
                || self.method == crate::settings::SCREENING
            {
                return Err("result_invalid".into());
            }
            report.validate(document, self.energy_hartree)?;
        }
        if let Some(path) = &self.transition {
            path.validate(document)?;
            if self.neb.is_some()
                || self.optimization.is_some()
                || !self.fields.is_empty()
                || self.method == crate::settings::SCREENING
            {
                return Err("result_invalid".into());
            }
        }
        if let Some(path) = &self.neb {
            path.validate(document, true)?;
            if self.optimization.is_some()
                || !self.fields.is_empty()
                || self.spin_squared.is_some()
                || self.method == crate::settings::SCREENING
                || self.energy_hartree != path.images[0].energy_hartree
            {
                return Err("result_invalid".into());
            }
        }
        if uuid::Uuid::parse_str(&self.job_id).is_err()
            || match &self.optimization {
                None => {
                    self.transition.is_none()
                        && self.solution.is_none()
                        && self.solution_path.is_none()
                        && self.input_hash != document.fingerprint()
                }
                Some(output) => {
                    output.steps > 50
                        || output.gradient_sha256.as_ref().is_some_and(|digest| {
                            digest.len() != 64
                                || !digest.bytes().all(|byte| byte.is_ascii_hexdigit())
                        })
                        || !(0.0..0.05).contains(&output.max_force_ev_per_angstrom)
                        || output.ase_version.is_empty()
                        || output.ase_version.len() > 64
                        || !output
                            .positions_angstrom
                            .iter()
                            .copied()
                            .eq(document.atoms.iter().map(|atom| atom.position_angstrom))
                }
            }
            || !self.converged
            || !self.energy_hartree.is_finite()
            || !self.elapsed_seconds.is_finite()
            || self.elapsed_seconds < 0.0
            || self.engine_version.len() > 64
            || match self.spin_squared {
                Some(value) => {
                    !matches!(self.method.as_str(), "UHF" | "UKS")
                        || !value.is_finite()
                        || value < 0.0
                }
                None => {
                    self.neb.is_none()
                        && self.stoichiometry.is_none()
                        && (document.spin != 0 || matches!(self.method.as_str(), "UHF" | "UKS"))
                }
            }
        {
            return Err("result_invalid".into());
        }
        let unique = self.fields.iter().collect::<std::collections::HashSet<_>>();
        if unique.len() != self.fields.len()
            || (self.method == crate::settings::SCREENING && !self.fields.is_empty())
        {
            return Err("result_invalid".into());
        }
        if let Some(settings) = &self.settings {
            settings.validate().map_err(|_| "result_invalid")?;
            if settings.method == crate::settings::SCREENING {
                settings
                    .validate_screening_input(document)
                    .map_err(|_| "result_invalid")?;
                if self.optimization.is_some() || self.engine_version.trim().is_empty() {
                    return Err("result_invalid".into());
                }
            }
            if settings.method != self.method || settings.basis != self.basis {
                return Err("result_invalid".into());
            }
        } else if self.method != "RHF" || self.basis != "sto-3g" {
            return Err("result_invalid".into());
        }
        Ok(())
    }
}

#[derive(Clone, Default, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Project {
    pub document: Option<Document>,
    pub calculation: Option<Calculation>,
    #[serde(default, skip_serializing_if = "CalculationSettings::is_default")]
    pub settings: CalculationSettings,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SavedProject {
    schema_version: u32,
    project: Project,
}

impl Project {
    pub fn validate(&self) -> Result<(), String> {
        self.settings.validate()?;
        if let Some(doc) = &self.document {
            doc.validate()?;
            if let Some(result) = &self.calculation {
                result.validate(doc)?;
            }
        } else if self.calculation.is_some() {
            return Err("result_invalid".into());
        }
        Ok(())
    }
    pub fn save(&self, path: &Path) -> Result<(), String> {
        self.validate()?;
        atomic_json(
            path,
            &SavedProject {
                schema_version: 2,
                project: self.clone(),
            },
        )
    }
    pub fn load(path: &Path) -> Result<Self, String> {
        let mut bytes = Vec::new();
        File::open(path)
            .map_err(|e| format!("storage: {e}"))?
            .take(131_073)
            .read_to_end(&mut bytes)
            .map_err(|e| format!("storage: {e}"))?;
        if bytes.len() > 131_072 {
            return Err("project_size".into());
        }
        let saved: SavedProject =
            serde_json::from_slice(&bytes).map_err(|e| format!("project_invalid: {e}"))?;
        if ![1, 2].contains(&saved.schema_version) {
            return Err("document_version".into());
        }
        saved.project.validate()?;
        Ok(saved.project)
    }
}

pub fn atomic_json(path: &Path, value: &impl Serialize) -> Result<(), String> {
    atomic_write(
        path,
        &serde_json::to_vec_pretty(value).map_err(|e| format!("storage: {e}"))?,
    )
}

pub(crate) fn atomic_write(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path.parent().ok_or("storage")?;
    fs::create_dir_all(parent).map_err(|e| format!("storage: {e}"))?;
    let temporary = parent.join(format!(".{}.tmp", uuid::Uuid::new_v4()));
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temporary)?;
        file.write_all(bytes)?;
        file.sync_all()?;
        fs::rename(&temporary, path)?;
        #[cfg(unix)]
        File::open(parent)?.sync_all()?;
        Ok::<_, std::io::Error>(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result.map_err(|e| format!("storage: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn results_cannot_attach_to_other_inputs_or_nonconverged_states() {
        let doc = Document::from_xyz("2\nH2\nH 0 0 0\nH 0 0 .74", 0, 0).unwrap();
        let mut result = Calculation {
            settings: None,
            optimization: None,
            vibrations: None,
            dft_gradient: None,
            spin_squared: None,
            fields: Vec::new(),
            neb: None,
            transition: None,
            thermochemistry: None,
            refinement: None,
            dynamics: None,
            solution: None,
            solution_path: None,
            stoichiometry: None,
            mace: None,
            mace_reference: None,
            escalation: None,
            xtb_followup: None,
            xtb_max_force: None,
            job_id: uuid::Uuid::new_v4().to_string(),
            input_hash: doc.fingerprint(),
            method: "RHF".into(),
            basis: "sto-3g".into(),
            energy_hartree: -1.1167593074,
            converged: true,
            engine_version: "2.15.0".into(),
            elapsed_seconds: 1.0,
        };
        assert!(result.validate(&doc).is_ok());
        let mut changed = doc.clone();
        changed.atoms[1].position_angstrom[2] = 1.0;
        assert!(result.validate(&changed).is_err());
        result.converged = false;
        assert!(result.validate(&doc).is_err());
        result.converged = true;
        result.energy_hartree = f64::NAN;
        assert!(result.validate(&doc).is_err());
    }
    #[test]
    fn save_reload_and_invalid_input_preserve_existing_save() {
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        let path = dir.join("workspace.json");
        let project = Project {
            settings: Default::default(),
            document: Some(Document::from_xyz("2\nH2\nH 0 0 0\nH 0 0 .74", 0, 0).unwrap()),
            calculation: None,
        };
        project.save(&path).unwrap();
        assert_eq!(Project::load(&path).unwrap(), project);
        let mut invalid = project.clone();
        invalid.document.as_mut().unwrap().atoms.clear();
        assert!(invalid.save(&path).is_err());
        assert_eq!(Project::load(&path).unwrap(), project);
        fs::write(&path, b"{broken").unwrap();
        assert!(Project::load(&path).is_err());
        fs::remove_dir_all(dir).unwrap();
    }
}
