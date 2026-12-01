//! One bounded local job at a time; process ownership never moves into a window.
use crate::{
    document::Document,
    project::{atomic_json, Calculation},
};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File},
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Arc,
    },
    time::{Duration, Instant},
};

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct JobRequest {
    pub schema_version: u32,
    pub job_id: String,
    pub document_revision: u64,
    pub input_hash: String,
    pub document: Document,
    pub method: String,
    pub basis: String,
    pub max_cycle: u32,
    pub conv_tol: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub remote_port: Option<u16>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub settings: Option<crate::settings::CalculationSettings>,
    #[serde(default, skip_serializing_if = "is_false")]
    pub optimize: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub vibration_source: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub neb: Option<crate::neb::NebInput>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub transition: Option<crate::transition::TransitionInput>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thermochemistry: Option<crate::thermochemistry::Input>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refinement: Option<crate::refinement::Input>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dynamics: Option<crate::dynamics::Input>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub solution: Option<crate::thermochemistry::Solvent>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub solution_path: Option<crate::solution_path::Input>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stoichiometry: Option<crate::stoichiometry::Input>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mace_reference: Option<crate::mace_reference::Selection>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub escalation: Option<crate::escalation::Input>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub xtb_followup: Option<crate::xtb_followup::Policy>,
}
fn is_false(value: &bool) -> bool {
    !value
}
impl JobRequest {
    fn is_single_point(&self) -> bool {
        !self.optimize
            && self.vibration_source.is_none()
            && self.neb.is_none()
            && self.transition.is_none()
            && self.thermochemistry.is_none()
            && self.refinement.is_none()
            && self.dynamics.is_none()
            && self.solution.is_none()
            && self.solution_path.is_none()
            && self.stoichiometry.is_none()
            && self.mace_reference.is_none()
            && self.escalation.is_none()
            && self.xtb_followup.is_none()
    }

    pub fn is_grid_candidate(&self) -> bool {
        matches!(self.method.as_str(), "RKS" | "UKS") && self.is_single_point()
    }

    pub fn validate(&self) -> Result<(), String> {
        self.document.validate()?;
        if let Some(source) = &self.vibration_source {
            if uuid::Uuid::parse_str(source).is_err()
                || !(2..=16).contains(&self.document.atoms.len())
                || !matches!(self.method.as_str(), "RHF" | "UHF" | "RKS" | "UKS")
                || self.optimize
                || self.remote_port.is_some()
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
                || self.mace_reference.is_some()
                || self.escalation.is_some()
                || self.xtb_followup.is_some()
            {
                return Err("vibration_source".into());
            }
        }
        if let Some(port) = self.remote_port {
            if port == 0
                || !(1..=16).contains(&self.document.atoms.len())
                || !matches!(self.method.as_str(), "RHF" | "UHF" | "RKS" | "UKS")
                || !self.is_single_point()
            {
                return Err("remote_scope".into());
            }
        }
        if let Some(policy) = &self.xtb_followup {
            if !policy.valid(&self.document)
                || self.effective_settings() != policy.settings()
                || self.optimize
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
                || self.mace_reference.is_some()
                || self.escalation.is_some()
            {
                return Err("xtb_followup_source".into());
            }
        }
        if let Some(input) = &self.escalation {
            if !input.valid(&self.document)
                || self.effective_settings() != crate::escalation::settings()
                || self.optimize
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
                || self.mace_reference.is_some()
            {
                return Err("escalation_source".into());
            }
        }
        if let Some(reference) = &self.mace_reference {
            if !reference.valid()
                || crate::mace::validate_scope(&self.document).is_err()
                || self.effective_settings() != crate::mace_reference::settings()
                || self.optimize
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
            {
                return Err("mace_reference_selection".into());
            }
        }
        if self.method == crate::mace::METHOD {
            crate::mace::validate_scope(&self.document)?;
            if self.schema_version != 1
                || uuid::Uuid::parse_str(&self.job_id).is_err()
                || self.input_hash != self.document.fingerprint()
                || self.basis != crate::mace::MODEL
                || self.max_cycle != 0
                || self.conv_tol != 0.0
                || self.settings.is_some()
                || self.optimize
                || self.neb.is_some()
                || self.transition.is_some()
                || self.thermochemistry.is_some()
                || self.refinement.is_some()
                || self.dynamics.is_some()
                || self.solution.is_some()
                || self.solution_path.is_some()
                || self.stoichiometry.is_some()
            {
                return Err("job_invalid".into());
            }
            return Ok(());
        }
        if let Some(input) = &self.stoichiometry {
            input.validate(self)?;
        }
        if let Some(input) = &self.solution_path {
            if self.solution.is_some() {
                return Err("solution_path_source".into());
            }
            input.validate(self)?;
        }
        if self.solution.is_some() {
            crate::solution::validate(self)?;
        }
        if self.optimize && self.document.atoms.len() < 2 {
            return Err("optimization_atoms".into());
        }
        if let Some(neb) = &self.neb {
            neb.validate(self)?;
        }
        if let Some(transition) = &self.transition {
            transition.validate(self)?;
        }
        if let Some(thermo) = &self.thermochemistry {
            thermo.validate(self)?;
        }
        if let Some(refinement) = &self.refinement {
            refinement.validate(self)?;
        }
        if let Some(input) = &self.dynamics {
            input.validate(self)?;
        }
        let settings = self.effective_settings();
        settings.validate()?;
        if settings.method == crate::settings::SCREENING {
            settings.validate_screening_input(&self.document)?;
            if self.optimize {
                return Err("screening_single_point".into());
            }
        } else {
            if self.document.spin != 0 && !settings.is_unrestricted() {
                return Err("rhf_spin".into());
            }
            if self.document.atoms.iter().any(|a| a.atomic_number > 10) {
                return Err("rhf_elements".into());
            }
        }
        if self.schema_version != 1
            || uuid::Uuid::parse_str(&self.job_id)
                .map_err(|_| "job_invalid")?
                .to_string()
                != self.job_id
            || self.input_hash != self.document.fingerprint()
        {
            return Err("job_invalid".into());
        }
        if settings.method != self.method
            || settings.basis != self.basis
            || settings.max_cycle != self.max_cycle
            || settings.conv_tol != self.conv_tol
        {
            return Err("job_invalid".into());
        }
        if self.settings.is_none() && (self.method != "RHF" || self.basis != "sto-3g") {
            return Err("job_invalid".into());
        }
        Ok(())
    }
    pub fn validate_result(&self, result: &Calculation) -> Result<(), String> {
        match (&self.neb, &result.neb) {
            (Some(input), Some(output)) if input.climb == output.climb => {
                input.validate_frames(self, &output.positions)?
            }
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        match (&self.transition, &result.transition) {
            (Some(input), Some(output))
                if input.source_job == output.source_job
                    && input.seed_image == output.seed_image => {}
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        match (&self.thermochemistry, &result.thermochemistry) {
            (Some(input), Some(report))
                if input.source_job == report.source_job
                    && input.temperature_kelvin == report.temperature_kelvin
                    && input.standard_state == report.standard_state
                    && input.solvent == report.solvent
                    && input.quasi_rrho == report.quasi_rrho => {}
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        match (&self.refinement, &result.refinement) {
            (Some(input), Some(report))
                if input.method == report.method && input.baseline == report.baseline => {}
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        match (&self.dynamics, &result.dynamics) {
            (Some(input), Some(report)) if input == &report.input && report.valid() => {}
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        if self.solution != result.solution.as_ref().map(|report| report.solvent) {
            return Err("result_invalid".into());
        }
        match (&self.solution_path, &result.solution_path) {
            (Some(input), Some(report))
                if input.solvent == report.solvent
                    && input.baseline == report.baseline
                    && input.seed_image == report.saddle.seed_image => {}
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        match (&self.stoichiometry, &result.stoichiometry) {
            (Some(input), Some(output)) if output.matches(input) => {}
            (None, None) => {}
            _ => return Err("result_invalid".into()),
        }
        if self.mace_reference.as_ref()
            != result
                .mace_reference
                .as_ref()
                .map(|report| &report.selection)
        {
            return Err("result_invalid".into());
        }
        if self.escalation.as_ref() != result.escalation.as_ref().map(|report| &report.policy_v1) {
            return Err("result_invalid".into());
        }
        if self.xtb_followup.as_ref()
            != result.xtb_followup.as_ref().map(|report| &report.policy_v1)
        {
            return Err("result_invalid".into());
        }
        let document = self.result_document(result)?;
        result.validate(&document)?;
        if result.input_hash != self.input_hash
            || result.vibrations.as_ref().map(|r| &r.source_job) != self.vibration_source.as_ref()
            || result.optimization.is_some() != self.optimize
            || result.job_id != self.job_id
            || result.method != self.method
            || result.basis != self.basis
            || result.settings != self.settings
        {
            return Err("result_invalid".into());
        }
        Ok(())
    }
    pub fn document_at(&self, positions: &[[f64; 3]]) -> Result<Document, String> {
        if positions.len() != self.document.atoms.len() {
            return Err("result_invalid".into());
        }
        let mut document = self.document.clone();
        document.source = None;
        for (atom, position) in document.atoms.iter_mut().zip(positions) {
            atom.position_angstrom = *position;
        }
        document.validate()?;
        Ok(document)
    }

    pub fn result_document(&self, result: &Calculation) -> Result<Document, String> {
        if let Some(report) = &result.solution_path {
            return crate::neb::frame(&self.document, &report.saddle.positions_angstrom);
        }
        if let Some(report) = &result.solution {
            return self.document_at(&report.positions_angstrom);
        }
        if let Some(output) = &result.transition {
            return crate::neb::frame(&self.document, &output.positions_angstrom);
        }
        match &result.optimization {
            Some(output) => self.document_at(&output.positions_angstrom),
            None => Ok(self.document.clone()),
        }
    }
    pub fn effective_settings(&self) -> crate::settings::CalculationSettings {
        if self.method == crate::mace::METHOD {
            return Default::default();
        }
        self.settings
            .clone()
            .unwrap_or_else(|| crate::settings::CalculationSettings {
                method: self.method.clone(),
                basis: self.basis.clone(),
                max_cycle: self.max_cycle,
                conv_tol: self.conv_tol,
                ..Default::default()
            })
    }
    pub fn with_settings(
        document: Document,
        revision: u64,
        settings: crate::settings::CalculationSettings,
    ) -> Result<Self, String> {
        settings.validate()?;
        let mut request = Self::base(document, revision);
        request.method = settings.method.clone();
        request.basis = settings.basis.clone();
        request.max_cycle = settings.max_cycle;
        request.conv_tol = settings.conv_tol;
        request.settings = Some(settings);
        request.validate()?;
        Ok(request)
    }
    pub fn retry(&self, revision: u64) -> Result<Self, String> {
        self.validate()?;
        let mut next = self.clone();
        next.job_id = uuid::Uuid::new_v4().to_string();
        next.document_revision = revision;
        Ok(next)
    }
    pub fn mace(document: Document, revision: u64) -> Result<Self, String> {
        crate::mace::validate_scope(&document)?;
        document.validate()?;
        let mut request = Self::base(document, revision);
        request.method = crate::mace::METHOD.into();
        request.basis = crate::mace::MODEL.into();
        request.max_cycle = 0;
        request.conv_tol = 0.0;
        request.validate()?;
        Ok(request)
    }
    pub fn new(document: Document, document_revision: u64) -> Result<Self, String> {
        let request = Self::base(document, document_revision);
        request.validate()?;
        Ok(request)
    }
    fn base(document: Document, document_revision: u64) -> Self {
        Self {
            schema_version: 1,
            job_id: uuid::Uuid::new_v4().to_string(),
            document_revision,
            input_hash: document.fingerprint(),
            document,
            method: "RHF".into(),
            basis: "sto-3g".into(),
            max_cycle: 50,
            conv_tol: 1e-9,
            remote_port: None,
            settings: None,
            optimize: false,
            vibration_source: None,
            neb: None,
            transition: None,
            thermochemistry: None,
            refinement: None,
            dynamics: None,
            solution: None,
            solution_path: None,
            stoichiometry: None,
            mace_reference: None,
            escalation: None,
            xtb_followup: None,
        }
    }
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum WorkerEvent {
    Progress {
        schema_version: u32,
        job_id: String,
        cycle: u32,
    },
    Result {
        schema_version: u32,
        calculation: Box<Calculation>,
    },
    Error {
        schema_version: u32,
        job_id: String,
        code: String,
    },
}

pub struct WorkerConfig {
    pub python: PathBuf,
    pub root: PathBuf,
}
impl WorkerConfig {
    pub fn development() -> Self {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../worker");
        let python = std::env::var_os("REACTQM_PYTHON")
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                root.join(if cfg!(windows) {
                    ".venv/Scripts/python.exe"
                } else {
                    ".venv/bin/python"
                })
            });
        Self { python, root }
    }
}

pub(crate) struct OwnedChild(pub(crate) Child);
impl Drop for OwnedChild {
    fn drop(&mut self) {
        // The Unix group is created exclusively for this job, including future subprocesses.
        #[cfg(unix)]
        unsafe {
            libc::kill(-(self.0.id() as i32), libc::SIGKILL);
        }
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

pub fn execute(
    request: &JobRequest,
    directory: &Path,
    config: &WorkerConfig,
    cancel: Arc<AtomicBool>,
    timeout: Duration,
    mut progress: impl FnMut(u32),
) -> Result<Calculation, String> {
    request.validate()?;
    fs::create_dir_all(directory).map_err(|e| format!("storage: {e}"))?;
    atomic_json(&directory.join("input.json"), request)?;
    if let Some(port) = request.remote_port {
        return crate::remote_worker::execute(request, directory, config, &cancel, port, progress);
    }
    let python = if request.method == crate::mace::METHOD {
        std::env::var_os("REACTQM_MACE_PYTHON")
            .map(PathBuf::from)
            .unwrap_or_else(|| config.python.clone())
    } else {
        config.python.clone()
    };
    if !python.is_file() {
        return Err("worker_missing".into());
    }
    let log = File::create(directory.join("worker.log")).map_err(|e| format!("storage: {e}"))?;
    let mut command = Command::new(&python);
    command
        .args(["-m", "reactqm_worker", "calculate", "--output-dir"])
        .arg(directory)
        .current_dir(&config.root)
        .env("PYTHONPATH", config.root.join("src"))
        .env("OMP_NUM_THREADS", "1")
        .env("OPENBLAS_NUM_THREADS", "1")
        .env("MKL_NUM_THREADS", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(log));
    if request.transition.is_some() {
        command.env("JAX_COMPILATION_CACHE_DIR", directory.join("jax-cache"));
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    let mut child = OwnedChild(command.spawn().map_err(|e| format!("worker_start: {e}"))?);
    let mut input = serde_json::to_vec(request).map_err(|e| e.to_string())?;
    input.push(b'\n');
    child
        .0
        .stdin
        .take()
        .ok_or("worker_protocol")?
        .write_all(&input)
        .map_err(|e| format!("worker_protocol: {e}"))?;
    let stdout = child.0.stdout.take().ok_or("worker_protocol")?;
    let (sender, receiver) = mpsc::sync_channel(16);
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        loop {
            let mut bytes = Vec::new();
            let result = reader.by_ref().take(8193).read_until(b'\n', &mut bytes);
            if matches!(result, Ok(0)) {
                break;
            }
            let event = match result {
                Ok(_) if bytes.len() <= 8192 => serde_json::from_slice::<WorkerEvent>(&bytes)
                    .map_err(|_| "worker_protocol".to_string()),
                _ => Err("worker_protocol".to_string()),
            };
            let invalid = event.is_err();
            if sender.send(event).is_err() || invalid {
                break;
            }
        }
    });
    let started = Instant::now();
    let mut result = None;
    let mut worker_error = None;
    let mut exited = None;
    let mut disconnected = false;
    loop {
        if cancel.load(Ordering::SeqCst) {
            return Err("cancelled".into());
        }
        if started.elapsed() > timeout {
            return Err("timed_out".into());
        }
        // Bounded draining prevents a noisy child from starving timeout/cancellation.
        for _ in 0..32 {
            match receiver.try_recv() {
                Ok(event) => match event? {
                    WorkerEvent::Progress {
                        schema_version: 1,
                        job_id,
                        cycle,
                    } if job_id == request.job_id
                        && cycle
                            <= if let Some(input) = &request.dynamics {
                                input.steps
                            } else if request.stoichiometry.is_some() {
                                17
                            } else if request.solution_path.is_some() {
                                5
                            } else if request.solution.is_some() {
                                crate::solution::STEPS + 1
                            } else if request.optimize || request.neb.is_some() {
                                50
                            } else {
                                request.max_cycle + 1
                            } =>
                    {
                        progress(cycle)
                    }
                    WorkerEvent::Result {
                        schema_version: 1,
                        calculation,
                    } if calculation.job_id == request.job_id && result.is_none() => {
                        request.validate_result(&calculation)?;
                        result = Some(*calculation);
                    }
                    WorkerEvent::Error {
                        schema_version: 1,
                        job_id,
                        code,
                    } if job_id == request.job_id => {
                        worker_error = Some(
                            if matches!(
                                code.as_str(),
                                "not_converged"
                                    | "optimization_limit"
                                    | "screening_missing"
                                    | "screening_not_converged"
                                    | "neb_limit"
                                    | "transition_limit"
                                    | "transition_missing"
                                    | "solvent_not_converged"
                                    | "solution_limit"
                                    | "stoichiometry_stationary"
                                    | "mace_runtime_missing"
                                    | "mace_checkpoint_missing"
                                    | "mace_checkpoint_hash_mismatch"
                                    | "refinement_scope"
                                    | "refinement_not_converged"
                            ) {
                                code
                            } else {
                                "calculation_failed".into()
                            },
                        );
                    }
                    _ => return Err("worker_protocol".into()),
                },
                Err(mpsc::TryRecvError::Empty) => break,
                Err(mpsc::TryRecvError::Disconnected) => {
                    disconnected = true;
                    break;
                }
            }
        }
        if exited.is_none() {
            exited = child
                .0
                .try_wait()
                .map_err(|e| format!("worker_exit: {e}"))?;
        }
        if let Some(status) = exited {
            if disconnected {
                if let Some(error) = worker_error {
                    return Err(error);
                }
                if !status.success() {
                    return Err("worker_exit".into());
                }
                return result.ok_or_else(|| "worker_protocol".into());
            }
        }
        std::thread::sleep(Duration::from_millis(40));
    }
}
