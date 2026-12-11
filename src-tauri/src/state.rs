use crate::{
    document::Document,
    layout::PanelLayout,
    project::{Calculation, Project},
    renderer::Renderer,
};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};

#[derive(Clone, Copy, Default, Deserialize, Serialize)]
pub enum Locale {
    #[serde(rename = "en")]
    En,
    #[default]
    #[serde(rename = "ja")]
    Ja,
    #[serde(rename = "zh-CN")]
    ZhCn,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct JobSnapshot {
    pub id: String,
    pub status: String,
    pub cycle: u32,
    pub error: Option<String>,
}

pub struct ActiveJob {
    pub id: String,
    pub cancel: Arc<AtomicBool>,
}

pub struct PathPreview {
    pub revision: u64,
    pub job_id: String,
    pub document: Document,
    pub index: usize,
}

#[derive(Default)]
pub struct Workspace {
    pub path_preview: Option<PathPreview>,
    pub project: Project,
    pub renderer: Renderer,
    pub layout: PanelLayout,
    pub locale: Locale,
    pub revision: u64,
    pub document_revision: u64,
    pub undo: Vec<Project>,
    pub redo: Vec<Project>,
    pub saved_project: Option<Project>,
    pub saved_available: bool,
    pub exit_after_job: bool,
    pub job: Option<JobSnapshot>,
    pub active_job: Option<ActiveJob>,
    pub result_targets: HashMap<String, u64>,
}

#[derive(Default)]
pub struct AppState(pub Mutex<Workspace>);

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceSnapshot {
    pub revision: u64,
    pub document_revision: u64,
    pub locale: Locale,
    pub atom_count: usize,
    pub manual_bonds: bool,
    pub mace_scope_error: Option<&'static str>,
    pub xtb_scope_issue: Option<crate::xtb_followup::ScopeIssue>,
    pub escalation_ccsdt_limit: Option<crate::escalation::CcsdtLimit>,
    pub name: String,
    pub formula: String,
    pub charge: i32,
    pub spin: u32,
    pub renderer_ready: bool,
    pub can_undo: bool,
    pub can_redo: bool,
    pub dirty: bool,
    pub has_saved: bool,
    pub calculation: Option<Calculation>,
    pub job: Option<JobSnapshot>,
    pub busy: bool,
    pub structure_source: Option<StructureSummary>,
    pub settings: crate::settings::CalculationSettings,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct StructureSummary {
    pub format: String,
    pub method: String,
    pub seed: Option<u32>,
    pub engine_version: String,
    pub input_hash: String,
}
impl Workspace {
    pub(crate) fn select_neb_image(&mut self, index: usize) -> Result<(), String> {
        let result = self.project.calculation.as_ref().ok_or("result_invalid")?;
        let path = result.neb.as_ref().ok_or("result_invalid")?;
        let base = self.project.document.as_ref().ok_or("no_document")?;
        let document = crate::neb::frame(base, path.positions.get(index).ok_or("result_invalid")?)?;
        let center = crate::renderer::scene::Scene::from_document(Some(base)).center;
        let radius = path
            .positions
            .iter()
            .flatten()
            .map(|position| {
                glam::Vec3::from_array(position.map(|v| v as f32)).distance(center) + 0.8
            })
            .fold(0.5, f32::max);
        self.renderer
            .preview_path_image(&document, self.document_revision, center, radius, None);
        self.path_preview = Some(PathPreview {
            revision: self.document_revision,
            job_id: result.job_id.clone(),
            document,
            index,
        });
        Ok(())
    }

    pub fn replace_project(&mut self, project: Project) -> Result<(), String> {
        if project == self.project {
            if self.active_job.is_none() {
                self.job = None;
            }
            self.revision += 1;
            return Ok(());
        }
        self.undo.push(self.project.clone());
        if self.undo.len() > 32 {
            self.undo.remove(0);
        }
        self.redo.clear();
        self.project = project;
        self.document_revision += 1;
        self.revision += 1;
        if self.active_job.is_none() {
            self.job = None;
        }
        Ok(())
    }
    pub fn history(&mut self, redo: bool) -> Result<(), String> {
        let (from, to) = if redo {
            (&mut self.redo, &mut self.undo)
        } else {
            (&mut self.undo, &mut self.redo)
        };
        let project = from.pop().ok_or("history_empty")?;
        to.push(std::mem::replace(&mut self.project, project));
        self.document_revision += 1;
        self.revision += 1;
        if self.active_job.is_none() {
            self.job = None;
        }
        Ok(())
    }
    /// Targets are session-local; a job recovered from a previous app session writes history only.
    pub fn complete_target(&mut self, id: &str, result: Option<Calculation>) {
        let target = self.result_targets.remove(id);
        if target != Some(self.document_revision) {
            return;
        }
        if let (Some(calculation), Some(document)) = (result, self.project.document.as_ref()) {
            if calculation.job_id == id && calculation.validate(document).is_ok() {
                self.project.calculation = Some(calculation);
            }
        }
    }
    pub fn cancel(&mut self) -> Result<(), String> {
        let active = self.active_job.as_ref().ok_or("no_job")?;
        active.cancel.store(true, Ordering::SeqCst);
        if let Some(job) = self.job.as_mut() {
            job.status = "cancelling".into();
        }
        self.revision += 1;
        Ok(())
    }
    pub fn snapshot(&self) -> WorkspaceSnapshot {
        let doc = self.project.document.as_ref();
        WorkspaceSnapshot {
            revision: self.revision,
            document_revision: self.document_revision,
            locale: self.locale,
            settings: self.project.settings.clone(),
            structure_source: doc
                .and_then(|d| d.source.as_ref())
                .map(|s| StructureSummary {
                    format: s.format.clone(),
                    method: s.method.clone(),
                    seed: s.seed,
                    engine_version: s.engine_version.clone(),
                    input_hash: s.input_hash.clone(),
                }),
            manual_bonds: doc.is_some_and(|doc| doc.bonds.is_some()),
            mace_scope_error: doc.and_then(|document| crate::mace::validate_scope(document).err()),
            xtb_scope_issue: doc.and_then(crate::xtb_followup::scope_issue),
            escalation_ccsdt_limit: self
                .project
                .calculation
                .as_ref()
                .and_then(|result| result.escalation.as_ref())
                .and_then(|report| report.policy_v1.ccsdt_limit()),
            atom_count: doc.map_or(0, |doc| doc.atoms.len()),
            name: doc.map_or_else(String::new, |doc| doc.name.clone()),
            formula: doc.map_or_else(String::new, |doc| doc.formula()),
            charge: doc.map_or(0, |doc| doc.charge),
            spin: doc.map_or(0, |doc| doc.spin),
            renderer_ready: self.renderer.ready(),
            can_undo: !self.undo.is_empty(),
            can_redo: !self.redo.is_empty(),
            dirty: self
                .saved_project
                .as_ref()
                .map_or(doc.is_some(), |saved| saved != &self.project),
            has_saved: self.saved_available,
            calculation: self.project.calculation.clone().map(|mut result| {
                if let Some(report) = &mut result.mace_reference {
                    report.forces_ev_per_angstrom.clear();
                }
                if let Some(report) = &mut result.mace {
                    report.forces_ev_per_angstrom.clear();
                }
                if let Some(path) = &mut result.solution_path {
                    path.saddle.positions_angstrom.clear();
                }
                if let Some(solution) = &mut result.solution {
                    solution.positions_angstrom.clear();
                }
                if let Some(optimization) = &mut result.optimization {
                    optimization.positions_angstrom.clear();
                }
                if let Some(path) = &mut result.neb {
                    path.positions.clear();
                }
                if let Some(path) = &mut result.transition {
                    path.positions_angstrom.clear();
                }
                result
            }),
            job: self.job.clone(),
            busy: self.active_job.is_some(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::document::Document;
    fn project(distance: f64) -> Project {
        Project {
            settings: Default::default(),
            document: Some(
                Document::from_xyz(&format!("2\nH2\nH 0 0 0\nH 0 0 {distance}"), 0, 0).unwrap(),
            ),
            calculation: None,
        }
    }
    #[test]
    fn history_restores_documents_and_invalidates_redo_branch() {
        let mut state = Workspace::default();
        state.replace_project(project(0.74)).unwrap();
        state.replace_project(project(1.0)).unwrap();
        let revision = state.revision;
        state.history(false).unwrap();
        assert_eq!(state.project, project(0.74));
        assert!(state.revision > revision);
        state.history(true).unwrap();
        assert_eq!(state.project, project(1.0));
        state.history(false).unwrap();
        state.replace_project(project(1.2)).unwrap();
        assert!(!state.snapshot().can_redo);
    }
    #[test]
    fn edits_are_independent_of_running_jobs_and_cancel_sets_signal() {
        let mut state = Workspace {
            active_job: Some(ActiveJob {
                id: "job".into(),
                cancel: Arc::new(AtomicBool::new(false)),
            }),
            ..Default::default()
        };
        assert!(state.replace_project(project(0.74)).is_ok());
        state.cancel().unwrap();
        assert!(state.active_job.unwrap().cancel.load(Ordering::SeqCst));
    }
    #[test]
    fn queued_results_cannot_overwrite_edits_or_a_new_session() {
        let mut state = Workspace::default();
        state.replace_project(project(0.74)).unwrap();
        let document = state.project.document.clone().unwrap();
        let id = uuid::Uuid::new_v4().to_string();
        let calculation = Calculation {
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
            settings: None,
            job_id: id.clone(),
            input_hash: document.fingerprint(),
            method: "RHF".into(),
            basis: "sto-3g".into(),
            energy_hartree: -1.1167593074,
            converged: true,
            engine_version: "fixture".into(),
            elapsed_seconds: 0.1,
        };
        state.complete_target(&id, Some(calculation.clone()));
        assert!(state.project.calculation.is_none());
        state
            .result_targets
            .insert(id.clone(), state.document_revision);
        state.replace_project(project(1.0)).unwrap();
        state.complete_target(&id, Some(calculation.clone()));
        assert!(state.project.calculation.is_none());
        state.replace_project(project(0.74)).unwrap();
        state
            .result_targets
            .insert(id.clone(), state.document_revision);
        state.complete_target(&id, Some(calculation));
        assert!(state.project.calculation.is_some());
        assert!(state.result_targets.is_empty());
    }
}
