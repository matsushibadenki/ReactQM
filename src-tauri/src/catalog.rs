//! Durable calculation records. Only this service owns SQLite and the workspace lease.
use crate::{
    jobs::JobRequest,
    project::{atomic_json, Calculation, Project},
    state::JobSnapshot,
};
use rusqlite::{params, Connection, OptionalExtension, TransactionBehavior};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::Read,
    path::{Path, PathBuf},
    sync::Mutex,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

mod legacy;

const PAGE_SIZE: usize = 20;
const MAX_ARTIFACT: u64 = 64 * 1024 * 1024;
const FILES: [&str; 3] = ["input.json", "result.json", "result.h5"];

pub struct CatalogState(pub Result<Catalog, String>);
impl CatalogState {
    pub fn get(&self) -> Result<&Catalog, String> {
        self.0.as_ref().map_err(Clone::clone)
    }
}
struct CheckedPayload {
    project: Project,
    hdf5_digest: String,
    grid: Option<crate::grid::GridData>,
}

pub struct Catalog {
    root: PathBuf,
    connection: Mutex<Connection>,
    _lease: File,
}
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct JobRecord {
    #[serde(flatten)]
    pub job: QueueItem,
    pub resumable: bool,
    pub created_at: i64,
    pub error: Option<String>,
    pub energy_hartree: Option<f64>,
    pub retry_of: Option<String>,
    pub legacy: bool,
}

impl std::ops::Deref for JobRecord {
    type Target = QueueItem;

    fn deref(&self) -> &QueueItem {
        &self.job
    }
}
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct JobPage {
    pub items: Vec<JobRecord>,
    pub next_cursor: Option<i64>,
}
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct QueueItem {
    pub remote_port: Option<u16>,
    pub optimize: bool,
    pub vibrations: bool,
    pub can_analyze_vibrations: bool,
    pub grid_candidate: bool,
    pub neb: Option<bool>,
    pub transition: bool,
    pub thermochemistry: bool,
    pub thermal_conditions: Option<crate::thermochemistry::Conditions>,
    pub refinement: Option<crate::refinement::Method>,
    pub dynamics: Option<crate::dynamics::Input>,
    pub solution: Option<crate::thermochemistry::Solvent>,
    pub solution_path: Option<crate::thermochemistry::Solvent>,
    pub stoichiometry: bool,
    pub mace: bool,
    pub mace_reference: Option<crate::mace_reference::Selection>,
    pub escalation: Option<crate::escalation::Input>,
    pub xtb_followup: Option<crate::xtb_followup::Policy>,
    pub multiplicity: Option<u32>,
    pub settings: Option<crate::settings::CalculationSettings>,
    pub sequence: i64,
    pub id: String,
    pub name: String,
    pub formula: String,
    pub status: String,
}
impl QueueItem {
    fn from_row(row: &rusqlite::Row<'_>, json: &str) -> rusqlite::Result<Self> {
        let request = saved_request(json);
        let optimize = request
            .as_ref()
            .map_or_else(|| is_optimization(json), |job| job.optimize);
        let request = request.as_ref();
        Ok(Self {
            remote_port: request.and_then(|job| job.remote_port),
            sequence: row.get(0)?,
            id: row.get(1)?,
            name: row.get(2)?,
            formula: row.get(3)?,
            status: row.get(4)?,
            settings: request
                .filter(|job| job.method != crate::mace::METHOD)
                .map(JobRequest::effective_settings),
            neb: request.and_then(|job| job.neb.as_ref().map(|path| path.climb)),
            dynamics: request.and_then(|job| job.dynamics.clone()),
            solution: request.and_then(|job| job.solution),
            xtb_followup: request.and_then(|job| job.xtb_followup.clone()),
            escalation: request.and_then(|job| job.escalation.clone()),
            mace_reference: request.and_then(|job| job.mace_reference.clone()),
            mace: request.is_some_and(|job| job.method == crate::mace::METHOD),
            stoichiometry: request.is_some_and(|job| job.stoichiometry.is_some()),
            solution_path: request
                .and_then(|job| job.solution_path.as_ref().map(|path| path.solvent)),
            refinement: request.and_then(|job| job.refinement.as_ref().map(|path| path.method)),
            thermal_conditions: request
                .and_then(|job| job.thermochemistry.as_ref())
                .map(Into::into),
            thermochemistry: request.is_some_and(|job| job.thermochemistry.is_some()),
            transition: request.is_some_and(|job| job.transition.is_some()),
            multiplicity: request.map(|job| job.document.spin + 1),
            vibrations: request.is_some_and(|job| job.vibration_source.is_some()),
            grid_candidate: request.is_some_and(JobRequest::is_grid_candidate),
            can_analyze_vibrations: request
                .is_some_and(|job| job.optimize && (2..=16).contains(&job.document.atoms.len())),
            optimize,
        })
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct QueuePage {
    pub paused: bool,
    pub waiting: usize,
    pub active: Option<QueueItem>,
    pub items: Vec<QueueItem>,
    pub next_cursor: Option<i64>,
}
pub enum Claim {
    Empty,
    Rejected {
        id: String,
        error: String,
    },
    Ready {
        request: Box<JobRequest>,
        directory: PathBuf,
    },
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    schema_version: u32,
    job_id: String,
    input_hash: String,
    artifacts: Vec<Artifact>,
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Artifact {
    name: String,
    bytes: u64,
    sha256: String,
}
fn storage(error: impl std::fmt::Display) -> String {
    format!("storage: {error}")
}
fn timestamp() -> Result<i64, String> {
    i64::try_from(
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(storage)?
            .as_millis(),
    )
    .map_err(storage)
}
fn check_id(id: &str) -> Result<(), String> {
    if uuid::Uuid::parse_str(id)
        .map_err(|_| "job_invalid")?
        .to_string()
        != id
    {
        return Err("job_invalid".into());
    }
    Ok(())
}
fn read_json<T: serde::de::DeserializeOwned>(path: &Path) -> Result<T, String> {
    serde_json::from_slice(&read_json_bytes(path)?).map_err(|_| "artifact_invalid".into())
}
fn read_json_bytes(path: &Path) -> Result<Vec<u8>, String> {
    let metadata = fs::symlink_metadata(path).map_err(storage)?;
    if !metadata.is_file() || metadata.len() > 131072 {
        return Err("artifact_invalid".into());
    }
    let bytes = fs::read(path).map_err(storage)?;
    if bytes.len() > 131072 {
        return Err("artifact_invalid".into());
    }
    Ok(bytes)
}
pub(crate) fn digest(path: &Path) -> Result<(u64, String), String> {
    let metadata = fs::symlink_metadata(path).map_err(storage)?;
    if !metadata.is_file() || metadata.len() > MAX_ARTIFACT {
        return Err("artifact_invalid".into());
    }
    let mut file = File::open(path).map_err(storage)?.take(MAX_ARTIFACT + 1);
    let mut hash = Sha256::new();
    let mut bytes = 0;
    let mut buffer = [0u8; 65536];
    loop {
        let read = file.read(&mut buffer).map_err(storage)?;
        if read == 0 {
            break;
        }
        bytes += read as u64;
        hash.update(&buffer[..read]);
    }
    if bytes > MAX_ARTIFACT {
        return Err("artifact_invalid".into());
    }
    Ok((bytes, format!("{:x}", hash.finalize())))
}
#[derive(Deserialize)]
struct OptimizationCheckpoint {
    identity: CheckpointIdentity,
    steps: u32,
    positions_angstrom: Vec<[f64; 3]>,
    energy_hartree: f64,
    max_force_ev_per_angstrom: f64,
}

#[derive(Deserialize)]
struct CheckpointIdentity {
    schema_version: u32,
    job_id: String,
    input_hash: String,
    fmax_ev_per_angstrom: f64,
    input_file_sha256: String,
}

const CHECKPOINT: &str = "optimization-checkpoint.json";
fn can_resume(status: &str) -> bool {
    matches!(status, "cancelled" | "failed" | "timed_out" | "interrupted")
}

fn is_optimization(json: &str) -> bool {
    #[derive(Deserialize)]
    struct Mode {
        #[serde(default)]
        optimize: bool,
    }
    serde_json::from_str::<Mode>(json).is_ok_and(|mode| mode.optimize)
}

fn saved_request(json: &str) -> Option<JobRequest> {
    if json.len() > 65536 {
        return None;
    }
    let request: JobRequest = serde_json::from_str(json).ok()?;
    request.validate().ok()?;
    Some(request)
}
impl Catalog {
    pub fn open(root: &Path) -> Result<Self, String> {
        fs::create_dir_all(root.join("jobs")).map_err(storage)?;
        let lease = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(root.join("workspace.lock"))
            .map_err(storage)?;
        lease.try_lock().map_err(|error| match error {
            fs::TryLockError::WouldBlock => "workspace_in_use".into(),
            other => storage(other),
        })?;
        let connection = Connection::open(root.join("jobs.sqlite3")).map_err(storage)?;
        connection
            .busy_timeout(Duration::from_secs(3))
            .map_err(storage)?;
        let version: i64 = connection
            .pragma_query_value(None, "user_version", |row| row.get(0))
            .map_err(storage)?;
        if version > 2 {
            return Err("catalog_version".into());
        }
        connection.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS jobs (
              sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
              request_json TEXT NOT NULL, name TEXT NOT NULL, formula TEXT NOT NULL,
              status TEXT NOT NULL, created_at INTEGER NOT NULL, error TEXT,
              energy_hartree REAL, retry_of TEXT, receipt_sha256 TEXT, legacy INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS catalog_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS queue_status_sequence ON jobs(status,sequence);
            PRAGMA user_version=2; COMMIT;").map_err(storage)?;
        let catalog = Self {
            root: root.to_path_buf(),
            connection: Mutex::new(connection),
            _lease: lease,
        };
        catalog.import_legacy()?;
        catalog.recover()?;
        // Every application start requires an explicit resume; queued UUIDs and order survive.
        catalog.set_queue_paused(true)?;
        Ok(catalog)
    }
    pub(crate) fn directory(&self, id: &str) -> Result<PathBuf, String> {
        check_id(id)?;
        let directory = self.root.join("jobs").join(id);
        if let Ok(metadata) = fs::symlink_metadata(&directory) {
            if !metadata.is_dir() {
                return Err("artifact_invalid".into());
            }
        }
        Ok(directory)
    }
    fn insert(
        &self,
        request: &JobRequest,
        status: &str,
        retry_of: Option<&str>,
        legacy: bool,
        created: i64,
    ) -> Result<(), String> {
        request.validate()?;
        self.connection.lock().map_err(storage)?.execute(
            "INSERT INTO jobs (id,request_json,name,formula,status,created_at,retry_of,legacy) VALUES (?1,?2,?3,?4,?5,?6,?7,?8)",
            params![request.job_id,serde_json::to_string(request).map_err(storage)?,request.document.name,request.document.formula(),status,created,retry_of,legacy]
        ).map_err(storage)?;
        Ok(())
    }
    /// Persist a running attempt before any child process can be launched.
    pub fn begin(&self, request: &JobRequest, retry_of: Option<&str>) -> Result<PathBuf, String> {
        request.validate()?;
        let directory = self.directory(&request.job_id)?;
        fs::create_dir(&directory).map_err(storage)?;
        atomic_json(&directory.join("input.json"), request)?;
        self.insert(request, "running", retry_of, false, timestamp()?)?;
        Ok(directory)
    }
    /// An immutable input file and a durable queued row; no process is started here.
    pub fn enqueue(&self, request: &JobRequest, retry_of: Option<&str>) -> Result<(), String> {
        request.validate()?;
        let directory = self.directory(&request.job_id)?;
        fs::create_dir(&directory).map_err(storage)?;
        atomic_json(&directory.join("input.json"), request)?;
        let changed=self.connection.lock().map_err(storage)?.execute(
            "INSERT INTO jobs (id,request_json,name,formula,status,created_at,retry_of,legacy) SELECT ?1,?2,?3,?4,'queued',?5,?6,0 WHERE (SELECT COUNT(*) FROM jobs WHERE status='queued')<100",
            params![request.job_id,serde_json::to_string(request).map_err(storage)?,request.document.name,request.document.formula(),timestamp()?,retry_of]
        ).map_err(storage)?;
        if changed != 1 {
            let _ = fs::remove_file(directory.join("input.json"));
            let _ = fs::remove_dir(&directory);
            return Err("queue_full".into());
        }
        Ok(())
    }
    pub fn enqueue_reference_batch(&self, requests: &[JobRequest]) -> Result<(), String> {
        let mut connection = self.connection.lock().map_err(storage)?;
        let tx = connection.transaction().map_err(storage)?;
        let queued: usize = tx
            .query_row(
                "SELECT COUNT(*) FROM jobs WHERE status='queued'",
                [],
                |row| row.get(0),
            )
            .map_err(storage)?;
        if queued + requests.len() > 100 {
            return Err("queue_full".into());
        }
        let mut created = Vec::new();
        let result = (|| {
            for request in requests {
                request.validate()?;
                if request.mace_reference.is_none() {
                    return Err("mace_reference_selection".into());
                }
                let directory = self.directory(&request.job_id)?;
                fs::create_dir(&directory).map_err(storage)?;
                created.push(directory.clone());
                atomic_json(&directory.join("input.json"), request)?;
                tx.execute("INSERT INTO jobs (id,request_json,name,formula,status,created_at,legacy) VALUES (?1,?2,?3,?4,'queued',?5,0)",
                    params![request.job_id,serde_json::to_string(request).map_err(storage)?,request.document.name,request.document.formula(),timestamp()?])
                    .map_err(storage)?;
            }
            tx.commit().map_err(storage)
        })();
        if result.is_err() {
            for directory in created {
                let _ = fs::remove_file(directory.join("input.json"));
                let _ = fs::remove_dir(directory);
            }
        }
        result
    }
    pub fn set_queue_paused(&self, paused: bool) -> Result<(), String> {
        self.connection.lock().map_err(storage)?.execute("INSERT INTO catalog_meta (key,value) VALUES ('queue_paused',?1) ON CONFLICT(key) DO UPDATE SET value=excluded.value",[if paused { "1" } else { "0" }]).map_err(storage)?;
        Ok(())
    }
    pub(crate) fn pending_remote_cancel(&self) -> Result<Option<(String, u16)>, String> {
        let row: Option<(String, String)> = self.connection.lock().map_err(storage)?
            .query_row(
                "SELECT id,request_json FROM jobs
                 WHERE status='failed' AND error='remote_cancel_unconfirmed'
                   AND NOT EXISTS (SELECT 1 FROM catalog_meta WHERE key='queue_paused' AND value='1')
                 ORDER BY sequence LIMIT 1",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional().map_err(storage)?;
        let Some((id, json)) = row else {
            return Ok(None);
        };
        let request = saved_request(&json).ok_or("job_invalid")?;
        if id != request.job_id {
            return Err("job_invalid".into());
        }
        Ok(Some((id, request.remote_port.ok_or("job_invalid")?)))
    }

    pub fn queue_page(&self, after: Option<i64>) -> Result<QueuePage, String> {
        let mut connection = self.connection.lock().map_err(storage)?;
        let transaction = connection.transaction().map_err(storage)?;
        let paused = transaction
            .query_row(
                "SELECT value='1' FROM catalog_meta WHERE key='queue_paused'",
                [],
                |row| row.get(0),
            )
            .map_err(storage)?;
        let waiting = transaction
            .query_row(
                "SELECT COUNT(*) FROM jobs WHERE status='queued'",
                [],
                |row| row.get::<_, usize>(0),
            )
            .map_err(storage)?;
        let map = |row: &rusqlite::Row<'_>| {
            let json: String = row.get(5)?;
            QueueItem::from_row(row, &json)
        };
        let active=transaction.query_row("SELECT sequence,id,name,formula,status,request_json FROM jobs WHERE status IN ('running','cancelling') ORDER BY sequence LIMIT 1",[],map).optional().map_err(storage)?;
        let mut items = {
            let mut statement=transaction.prepare("SELECT sequence,id,name,formula,status,request_json FROM jobs WHERE status='queued' AND (?1 IS NULL OR sequence>?1) ORDER BY sequence LIMIT ?2").map_err(storage)?;
            let rows = statement
                .query_map(params![after, (PAGE_SIZE + 1) as i64], map)
                .map_err(storage)?
                .collect::<Result<Vec<_>, _>>()
                .map_err(storage)?;
            rows
        };
        let next_cursor = if items.len() > PAGE_SIZE {
            items.truncate(PAGE_SIZE);
            items.last().map(|item| item.sequence)
        } else {
            None
        };
        transaction.commit().map_err(storage)?;
        Ok(QueuePage {
            paused,
            waiting,
            active,
            items,
            next_cursor,
        })
    }
    /// Claim and queued cancellation serialize through the same SQLite transaction boundary.
    pub fn claim_next(&self) -> Result<Claim, String> {
        let mut connection = self.connection.lock().map_err(storage)?;
        let transaction = connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(storage)?;
        let blocked:bool=transaction.query_row("SELECT EXISTS(SELECT 1 FROM catalog_meta WHERE key='queue_paused' AND value='1') OR EXISTS(SELECT 1 FROM jobs WHERE status IN ('running','cancelling'))",[],|r|r.get(0)).map_err(storage)?;
        if blocked {
            return Ok(Claim::Empty);
        }
        let next: Option<(String, String)> = transaction
            .query_row(
                "SELECT id,request_json FROM jobs WHERE status='queued' ORDER BY sequence LIMIT 1",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(storage)?;
        let Some((id, json)) = next else {
            return Ok(Claim::Empty);
        };
        let verified = (|| {
            let request: JobRequest = serde_json::from_str(&json).map_err(|_| "job_invalid")?;
            request.validate()?;
            if request.job_id != id {
                return Err("job_invalid".into());
            }
            let directory = self.directory(&id)?;
            let saved: JobRequest = read_json(&directory.join("input.json"))?;
            if serde_json::to_vec(&saved).map_err(storage)?
                != serde_json::to_vec(&request).map_err(storage)?
            {
                return Err("artifact_invalid".into());
            }
            Ok((request, directory))
        })();
        let result = match verified {
            Ok((request, directory)) => {
                transaction
                    .execute(
                        "UPDATE jobs SET status='running',error=NULL WHERE id=?1 AND status='queued'",
                        [&id],
                    )
                    .map_err(storage)?;
                Claim::Ready {
                    request: Box::new(request),
                    directory,
                }
            }
            Err(error) => {
                transaction
                    .execute(
                        "UPDATE jobs SET status='failed',error=?2 WHERE id=?1 AND status='queued'",
                        params![id, error],
                    )
                    .map_err(storage)?;
                Claim::Rejected { id, error }
            }
        };
        transaction.commit().map_err(storage)?;
        Ok(result)
    }
    pub fn cancel_queued(&self, id: &str) -> Result<(), String> {
        check_id(id)?;
        // A recovered remote job may still be running even though it is queued locally.
        let (status, error): (String, Option<String>) = self
            .connection
            .lock()
            .map_err(storage)?
            .query_row(
                "UPDATE jobs SET
                    status=CASE WHEN error='remote_reconnect' THEN 'failed' ELSE 'cancelled' END,
                    error=CASE WHEN error='remote_reconnect' THEN 'remote_cancel_unconfirmed' ELSE NULL END
                 WHERE id=?1 AND status='queued' RETURNING status,error",
                [id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(storage)?
            .ok_or("job_not_queued")?;
        let _ = atomic_json(
            &self.directory(id)?.join("status.json"),
            &JobSnapshot {
                id: id.into(),
                status,
                cycle: 0,
                error,
            },
        );
        Ok(())
    }
    pub fn page(&self, before: Option<i64>) -> Result<JobPage, String> {
        let connection = self.connection.lock().map_err(storage)?;
        let mut statement=connection.prepare("SELECT sequence,id,name,formula,status,created_at,error,energy_hartree,retry_of,legacy,request_json FROM jobs WHERE (?1 IS NULL OR sequence < ?1) ORDER BY sequence DESC LIMIT ?2").map_err(storage)?;
        let mut items = statement
            .query_map(params![before, (PAGE_SIZE + 1) as i64], |row| {
                let json: String = row.get(10)?;
                let job = QueueItem::from_row(row, &json)?;
                let resumable = (job.optimize || job.neb.is_some())
                    && can_resume(&job.status)
                    && self.directory(&job.id).is_ok_and(|dir| {
                        dir.join(if job.neb.is_some() {
                            "neb-checkpoint.json"
                        } else {
                            CHECKPOINT
                        })
                        .is_file()
                    });
                Ok(JobRecord {
                    job,
                    resumable,
                    created_at: row.get(5)?,
                    error: row.get(6)?,
                    energy_hartree: row.get(7)?,
                    retry_of: row.get(8)?,
                    legacy: row.get(9)?,
                })
            })
            .map_err(storage)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(storage)?;
        let next_cursor = if items.len() > PAGE_SIZE {
            items.truncate(PAGE_SIZE);
            items.last().map(|row| row.sequence)
        } else {
            None
        };
        Ok(JobPage { items, next_cursor })
    }
    fn row(&self, id: &str) -> Result<(JobRequest, String, Option<String>), String> {
        check_id(id)?;
        let row: Option<(String, String, Option<String>)> = self
            .connection
            .lock()
            .map_err(storage)?
            .query_row(
                "SELECT request_json,status,receipt_sha256 FROM jobs WHERE id=?1",
                [id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()
            .map_err(storage)?;
        let (json, status, receipt) = row.ok_or("job_missing")?;
        let request: JobRequest = serde_json::from_str(&json).map_err(|_| "job_invalid")?;
        request.validate()?;
        if request.job_id != id {
            return Err("job_invalid".into());
        }
        Ok((request, status, receipt))
    }
    pub fn retry_source(&self, id: &str) -> Result<JobRequest, String> {
        let (request, status, _) = self.row(id)?;
        if ["queued", "running", "cancelling"].contains(&status.as_str()) {
            return Err("busy".into());
        }
        Ok(request)
    }
    pub fn resume_source(&self, id: &str) -> Result<JobRequest, String> {
        let (mut request, status, _) = self.row(id)?;
        if (!request.optimize && request.neb.is_none()) || !can_resume(&status) {
            return Err("optimization_checkpoint".into());
        }
        let directory = self.directory(id)?;
        let input_path = directory.join("input.json");
        let stored: JobRequest = read_json(&input_path).map_err(|_| "optimization_checkpoint")?;
        if serde_json::to_vec(&stored).map_err(storage)?
            != serde_json::to_vec(&request).map_err(storage)?
        {
            return Err("optimization_checkpoint".into());
        }
        if let Some(path) = &request.neb {
            #[derive(Deserialize)]
            struct Checkpoint {
                input_sha256: String,
                summary: crate::neb::NebResult,
            }
            let saved: Checkpoint =
                read_json(&directory.join("neb-checkpoint.json")).map_err(|_| "neb_checkpoint")?;
            if saved.input_sha256 != digest(&input_path)?.1 || saved.summary.climb != path.climb {
                return Err("neb_checkpoint".into());
            }
            saved.summary.validate(&request.document, false)?;
            path.validate_frames(&request, &saved.summary.positions)?;
            request.neb.as_mut().unwrap().restart = Some(saved.summary.positions);
            return Ok(request);
        }
        let checkpoint: OptimizationCheckpoint =
            read_json(&directory.join(CHECKPOINT)).map_err(|_| "optimization_checkpoint")?;
        if checkpoint.identity.schema_version != 1
            || checkpoint.identity.job_id != request.job_id
            || checkpoint.identity.input_hash != request.input_hash
            || checkpoint.identity.fmax_ev_per_angstrom != 0.05
            || checkpoint.identity.input_file_sha256 != digest(&input_path)?.1
            || checkpoint.steps > 50
            || !checkpoint.energy_hartree.is_finite()
            || !checkpoint.max_force_ev_per_angstrom.is_finite()
            || checkpoint.max_force_ev_per_angstrom < 0.0
        {
            return Err("optimization_checkpoint".into());
        }
        request.document = request
            .document_at(&checkpoint.positions_angstrom)
            .map_err(|_| "optimization_checkpoint")?;
        request.input_hash = request.document.fingerprint();
        Ok(request)
    }

    fn make_receipt(
        &self,
        request: &JobRequest,
        calculation: &Calculation,
    ) -> Result<String, String> {
        let directory = self.directory(&request.job_id)?;
        let input: JobRequest = read_json(&directory.join("input.json"))?;
        if serde_json::to_vec(&input).map_err(storage)?
            != serde_json::to_vec(request).map_err(storage)?
        {
            return Err("artifact_invalid".into());
        }
        let result: Calculation = read_json(&directory.join("result.json"))?;
        request.validate_result(&result)?;
        if &result != calculation || result.job_id != request.job_id {
            return Err("artifact_invalid".into());
        }
        if let Some(report) = &result.solution_path {
            report.verify_frames(&directory, &request.document)?;
        }
        if let Some(report) = &result.vibrations {
            crate::dynamics::read_frames(
                &directory,
                &request.document,
                report.frame_count(),
                &report.frames_sha256,
            )?;
        }
        if let Some(report) = &result.dynamics {
            report.read_frames(&directory, &request.document)?;
        }
        let mut header = [0u8; 8];
        File::open(directory.join("result.h5"))
            .map_err(storage)?
            .read_exact(&mut header)
            .map_err(storage)?;
        if header != *b"\x89HDF\r\n\x1a\n" {
            return Err("artifact_invalid".into());
        }
        let artifacts = FILES
            .iter()
            .map(|name| {
                let (bytes, sha256) = digest(&directory.join(name))?;
                Ok(Artifact {
                    name: (*name).into(),
                    bytes,
                    sha256,
                })
            })
            .collect::<Result<Vec<_>, String>>()?;
        atomic_json(
            &directory.join("completion.json"),
            &Receipt {
                schema_version: 1,
                job_id: request.job_id.clone(),
                input_hash: request.input_hash.clone(),
                artifacts,
            },
        )?;
        Ok(digest(&directory.join("completion.json"))?.1)
    }
    fn verify(
        &self,
        request: &JobRequest,
        expected_receipt: Option<&str>,
    ) -> Result<Calculation, String> {
        self.verify_with_field_digest(request, expected_receipt)
            .map(|(result, _)| result)
    }
    fn verify_with_field_digest(
        &self,
        request: &JobRequest,
        expected_receipt: Option<&str>,
    ) -> Result<(Calculation, String), String> {
        let directory = self.directory(&request.job_id)?;
        let receipt_path = directory.join("completion.json");
        let receipt_bytes = read_json_bytes(&receipt_path)?;
        if expected_receipt
            .is_some_and(|expected| format!("{:x}", Sha256::digest(&receipt_bytes)) != expected)
        {
            return Err("artifact_invalid".into());
        }
        let receipt: Receipt =
            serde_json::from_slice(&receipt_bytes).map_err(|_| "artifact_invalid")?;
        if receipt.schema_version != 1
            || receipt.job_id != request.job_id
            || receipt.input_hash != request.input_hash
            || receipt.artifacts.len() != FILES.len()
        {
            return Err("artifact_invalid".into());
        }
        for (artifact, name) in receipt.artifacts.iter().zip(FILES) {
            if artifact.name != name
                || digest(&directory.join(name))? != (artifact.bytes, artifact.sha256.clone())
            {
                return Err("artifact_invalid".into());
            }
        }
        let input: JobRequest = read_json(&directory.join("input.json"))?;
        if serde_json::to_vec(&input).map_err(storage)?
            != serde_json::to_vec(request).map_err(storage)?
        {
            return Err("artifact_invalid".into());
        }
        let result: Calculation = read_json(&directory.join("result.json"))?;
        request.validate_result(&result)?;
        if result.job_id != request.job_id {
            return Err("artifact_invalid".into());
        }
        if let Some(report) = &result.solution_path {
            report.verify_frames(&directory, &request.document)?;
        }
        if let Some(report) = &result.vibrations {
            crate::dynamics::read_frames(
                &directory,
                &request.document,
                report.frame_count(),
                &report.frames_sha256,
            )?;
        }
        if let Some(report) = &result.dynamics {
            report.read_frames(&directory, &request.document)?;
        }
        Ok((result, receipt.artifacts[2].sha256.clone()))
    }
    pub fn complete(&self, request: &JobRequest, calculation: &Calculation) -> Result<(), String> {
        let status = self.row(&request.job_id)?.1;
        if status == "cancelling" {
            return Err("cancelled".into());
        }
        if status != "running" {
            return Err("job_invalid".into());
        }
        let receipt = match self.make_receipt(request, calculation) {
            Ok(receipt) => receipt,
            Err(error) => {
                if self.row(&request.job_id)?.1 == "cancelling" {
                    return Err("cancelled".into());
                }
                self.fail(&request.job_id, "failed", Some("artifact_invalid"))?;
                return Err(error);
            }
        };
        let changed=self.connection.lock().map_err(storage)?.execute("UPDATE jobs SET status='succeeded',error=NULL,energy_hartree=?2,receipt_sha256=?3 WHERE id=?1 AND status='running'",params![request.job_id,calculation.energy_hartree,receipt]).map_err(storage)?;
        if changed != 1 {
            return Err("cancelled".into());
        }
        // SQLite and the receipt are authoritative; this compatibility file is best effort.
        let _ = atomic_json(
            &self.directory(&request.job_id)?.join("status.json"),
            &JobSnapshot {
                id: request.job_id.clone(),
                status: "succeeded".into(),
                cycle: 0,
                error: None,
            },
        );
        Ok(())
    }
    pub fn request_cancel(&self, id: &str) -> Result<(), String> {
        let changed = self
            .connection
            .lock()
            .map_err(storage)?
            .execute(
                "UPDATE jobs SET status='cancelling' WHERE id=?1 AND status='running'",
                [id],
            )
            .map_err(storage)?;
        if changed != 1 {
            return Err("no_job".into());
        }
        Ok(())
    }
    pub fn fail(&self, id: &str, status: &str, error: Option<&str>) -> Result<(), String> {
        if !["failed", "cancelled", "timed_out", "interrupted", "corrupt"].contains(&status) {
            return Err("job_invalid".into());
        }
        self.update(id, status, error, None, None)?;
        let _ = atomic_json(
            &self.directory(id)?.join("status.json"),
            &JobSnapshot {
                id: id.into(),
                status: status.into(),
                cycle: 0,
                error: error.map(str::to_owned),
            },
        );
        Ok(())
    }
    fn update(
        &self,
        id: &str,
        status: &str,
        error: Option<&str>,
        energy: Option<f64>,
        receipt: Option<&str>,
    ) -> Result<(), String> {
        let changed=self.connection.lock().map_err(storage)?.execute("UPDATE jobs SET status=?2,error=?3,energy_hartree=?4,receipt_sha256=?5 WHERE id=?1",params![id,status,error,energy,receipt]).map_err(storage)?;
        if changed != 1 {
            return Err("job_missing".into());
        }
        Ok(())
    }
    /// Receipt-only verification for diagnostics. Never expose a reusable project here.
    pub fn verify_receipt(&self, id: &str) -> Result<(), String> {
        self.restore_with_field_digest(id).map(|_| ())
    }

    pub fn restore_checked(&self, id: &str) -> Result<Project, String> {
        self.checked_payload(id, false)
            .map(|payload| payload.project)
    }

    pub(crate) fn checked_grid(
        &self,
        id: &str,
    ) -> Result<(Project, crate::grid::GridData), String> {
        if !self.retry_source(id)?.is_grid_candidate() {
            return Err("grid_source".into());
        }
        let payload = self.checked_payload(id, true)?;
        Ok((payload.project, payload.grid.ok_or("grid_provenance")?))
    }

    fn checked_payload(&self, id: &str, grid: bool) -> Result<CheckedPayload, String> {
        let (project, checksum) = self.restore_with_field_digest(id)?;
        let directory = self.directory(id)?;
        let coordinates: Vec<_> = project
            .document
            .as_ref()
            .ok_or("artifact_invalid")?
            .atoms
            .iter()
            .map(|atom| atom.position_angstrom)
            .collect();
        let payload = serde_json::to_vec(&serde_json::json!({
            "directory": directory, "coordinates": coordinates, "grid": grid,
        }))
        .map_err(storage)?;
        let response = crate::valence::worker_response(
            &crate::jobs::WorkerConfig::development(),
            &std::sync::atomic::AtomicBool::new(false),
            Duration::from_secs(30),
            "validate-hdf5",
            payload,
        )
        .map_err(|_| "artifact_validation_unavailable")?;
        #[derive(Deserialize)]
        struct Checked {
            valid: bool,
            grid: Option<crate::grid::GridData>,
        }
        let checked: Checked =
            serde_json::from_slice(&response).map_err(|_| "artifact_validation_unavailable")?;
        if !checked.valid || digest(&directory.join("result.h5"))?.1 != checksum {
            self.update(id, "corrupt", Some("artifact_invalid"), None, None)?;
            return Err("artifact_invalid".into());
        }
        Ok(CheckedPayload {
            project,
            hdf5_digest: checksum,
            grid: checked.grid,
        })
    }

    fn restore_with_field_digest(&self, id: &str) -> Result<(Project, String), String> {
        let (request, status, receipt) = self.row(id)?;
        if status != "succeeded" {
            return Err("job_not_succeeded".into());
        }
        let result = self.verify_with_field_digest(
            &request,
            Some(receipt.as_deref().ok_or("artifact_invalid")?),
        );
        match result {
            Ok((calculation, digest)) => Ok((
                Project {
                    settings: request.effective_settings(),
                    document: Some(request.result_document(&calculation)?),
                    calculation: Some(calculation),
                },
                digest,
            )),
            Err(_) => {
                self.update(id, "corrupt", Some("artifact_invalid"), None, None)?;
                Err("artifact_invalid".into())
            }
        }
    }
    pub(crate) fn field_artifact(&self, id: &str) -> Result<(Project, PathBuf, String), String> {
        let payload = self.checked_payload(id, false)?;
        Ok((
            payload.project,
            self.directory(id)?.join("result.h5"),
            payload.hdf5_digest,
        ))
    }
    fn recover(&self) -> Result<(), String> {
        let ids = {
            let connection = self.connection.lock().map_err(storage)?;
            let mut statement = connection
                .prepare("SELECT id FROM jobs WHERE status IN ('running','cancelling')")
                .map_err(storage)?;
            let rows = statement
                .query_map([], |row| row.get::<_, String>(0))
                .map_err(storage)?
                .collect::<Result<Vec<_>, _>>()
                .map_err(storage)?;
            rows
        };
        for id in ids {
            let (request, status, _) = self.row(&id)?;
            if status == "cancelling" {
                if request.remote_port.is_some() {
                    self.fail(&id, "failed", Some("remote_cancel_unconfirmed"))?;
                } else {
                    self.fail(&id, "cancelled", None)?;
                }
                continue;
            }
            // Only our receipt, written after successful child exit, authorizes success recovery.
            match self.verify(&request, None) {
                Ok(calculation) => {
                    let receipt = digest(&self.directory(&id)?.join("completion.json"))?.1;
                    self.update(
                        &id,
                        "succeeded",
                        None,
                        Some(calculation.energy_hartree),
                        Some(&receipt),
                    )?;
                }
                Err(_) if request.remote_port.is_some() => {
                    // Reuse the original immutable ID and FIFO sequence after explicit resume.
                    self.update(&id, "queued", Some("remote_reconnect"), None, None)?;
                }
                Err(_) => self.fail(&id, "interrupted", Some("job_interrupted"))?,
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn root() -> PathBuf {
        std::env::temp_dir().join(format!("reactqm-catalog-{}", uuid::Uuid::new_v4()))
    }
    fn request() -> JobRequest {
        JobRequest::new(
            crate::document::Document::from_xyz("2\nH2\nH 0 0 0\nH 0 0 0.74", 0, 0).unwrap(),
            7,
        )
        .unwrap()
    }
    // Storage fixtures only. The separate catalog_probe uses real PySCF/HDF5 artifacts.
    fn outputs(root: &Path, request: &JobRequest) -> Calculation {
        let result = Calculation {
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
            job_id: request.job_id.clone(),
            input_hash: request.input_hash.clone(),
            method: request.method.clone(),
            basis: request.basis.clone(),
            energy_hartree: -1.1167593074,
            converged: true,
            engine_version: "storage-fixture".into(),
            elapsed_seconds: 0.2,
        };
        let directory = root.join("jobs").join(&request.job_id);
        atomic_json(&directory.join("result.json"), &result).unwrap();
        fs::write(directory.join("result.h5"), b"\x89HDF\r\n\x1a\nfixture").unwrap();
        result
    }
    #[test]
    fn durable_restore_and_retry_keep_input_and_settings() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let mut input = request();
        input.max_cycle = 17;
        input.conv_tol = 1e-10;
        store.begin(&input, None).unwrap();
        let calculation = outputs(&root, &input);
        store.complete(&input, &calculation).unwrap();
        drop(store);
        let store = Catalog::open(&root).unwrap();
        assert_eq!(
            store.restore_with_field_digest(&input.job_id).unwrap().0,
            Project {
                settings: input.effective_settings(),
                document: Some(input.document.clone()),
                calculation: Some(calculation)
            }
        );
        let next = store
            .retry_source(&input.job_id)
            .unwrap()
            .retry(20)
            .unwrap();
        assert_ne!(next.job_id, input.job_id);
        assert_eq!(next.max_cycle, 17);
        assert_eq!(next.conv_tol, 1e-10);
        assert_eq!(next.document_revision, 20);
        assert_eq!(next.input_hash, input.input_hash);
        store.begin(&next, Some(&input.job_id)).unwrap();
        assert_eq!(
            store.page(None).unwrap().items[0].retry_of.as_deref(),
            Some(input.job_id.as_str())
        );
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn corruption_or_missing_files_never_restore_a_result() {
        for name in [
            "input.json",
            "result.json",
            "result.h5",
            "completion.json",
            "missing",
        ] {
            let root = root();
            let store = Catalog::open(&root).unwrap();
            let input = request();
            store.begin(&input, None).unwrap();
            let calculation = outputs(&root, &input);
            store.complete(&input, &calculation).unwrap();
            let directory = root.join("jobs").join(&input.job_id);
            if name == "missing" {
                fs::remove_file(directory.join("result.h5")).unwrap();
            } else {
                fs::write(directory.join(name), b"changed").unwrap();
            }
            assert!(store.verify_receipt(&input.job_id).is_err(), "{name}");
            assert_eq!(store.page(None).unwrap().items[0].status, "corrupt");
            assert!(store.retry_source(&input.job_id).is_ok());
            drop(store);
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn cancellation_wins_over_late_outputs_and_survives_restart() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let input = request();
        store.begin(&input, None).unwrap();
        store.request_cancel(&input.job_id).unwrap();
        let calculation = outputs(&root, &input);
        assert_eq!(
            store.complete(&input, &calculation).unwrap_err(),
            "cancelled"
        );
        drop(store);
        let store = Catalog::open(&root).unwrap();
        assert_eq!(store.page(None).unwrap().items[0].status, "cancelled");
        assert!(store.verify_receipt(&input.job_id).is_err());
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn valid_receipt_recovers_completion_but_bare_outputs_do_not() {
        for receipt in [false, true] {
            let root = root();
            let store = Catalog::open(&root).unwrap();
            let input = request();
            store.begin(&input, None).unwrap();
            let calculation = outputs(&root, &input);
            if receipt {
                store.make_receipt(&input, &calculation).unwrap();
            }
            drop(store);
            let store = Catalog::open(&root).unwrap();
            assert_eq!(
                store.page(None).unwrap().items[0].status,
                if receipt { "succeeded" } else { "interrupted" }
            );
            assert_eq!(store.verify_receipt(&input.job_id).is_ok(), receipt);
            drop(store);
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn legacy_records_import_once_with_explicit_baseline() {
        let root = root();
        let input = request();
        let directory = root.join("jobs").join(&input.job_id);
        fs::create_dir_all(&directory).unwrap();
        atomic_json(&directory.join("input.json"), &input).unwrap();
        outputs(&root, &input);
        atomic_json(
            &directory.join("status.json"),
            &JobSnapshot {
                id: input.job_id.clone(),
                status: "succeeded".into(),
                cycle: 2,
                error: None,
            },
        )
        .unwrap();
        let store = Catalog::open(&root).unwrap();
        assert!(store.verify_receipt(&input.job_id).is_ok());
        assert!(store.page(None).unwrap().items[0].legacy);
        drop(store);
        fs::write(directory.join("result.h5"), b"changed after migration").unwrap();
        let store = Catalog::open(&root).unwrap();
        assert!(store.verify_receipt(&input.job_id).is_err());
        assert_eq!(store.page(None).unwrap().items.len(), 1);
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn pagination_and_exclusive_lease_are_stable() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        assert!(matches!(Catalog::open(&root),Err(error) if error=="workspace_in_use"));
        for _ in 0..45 {
            let input = request();
            store.begin(&input, None).unwrap();
            store
                .fail(&input.job_id, "failed", Some("fixture"))
                .unwrap();
        }
        let first = store.page(None).unwrap();
        let second = store.page(first.next_cursor).unwrap();
        let third = store.page(second.next_cursor).unwrap();
        assert_eq!(
            [first.items.len(), second.items.len(), third.items.len()],
            [20, 20, 5]
        );
        assert!(third.next_cursor.is_none());
        assert!(first.items.last().unwrap().sequence > second.items[0].sequence);
        assert!(store.retry_source("../../workspace.json").is_err());
        drop(store);
        let store = Catalog::open(&root).unwrap();
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn process_exit_leaves_a_recoverable_running_record() {
        const VARIABLE: &str = "REACTQM_CATALOG_CRASH_TEST";
        if let Some(root) = std::env::var_os(VARIABLE) {
            let root = PathBuf::from(root);
            let store = Catalog::open(&root).unwrap();
            store.begin(&request(), None).unwrap();
            store.enqueue(&request(), None).unwrap();
            store.enqueue(&request(), None).unwrap();
            std::process::exit(23); // Intentionally bypass destructors; OS must release the lease.
        }
        let root = root();
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "catalog::tests::process_exit_leaves_a_recoverable_running_record",
                "--nocapture",
            ])
            .env(VARIABLE, &root)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(23));
        let store = Catalog::open(&root).unwrap();
        assert!(store
            .page(None)
            .unwrap()
            .items
            .iter()
            .any(|row| row.status == "interrupted"));
        let queue = store.queue_page(None).unwrap();
        assert!(queue.paused);
        assert_eq!(queue.waiting, 2);
        assert!(queue.active.is_none());
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn saved_float_coordinates_keep_their_identity() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let input = JobRequest::new(
            crate::document::Document::from_xyz(
                "2\nH2\nH 17.301817144408927 0 0\nH 17.301817144408927 0 0.7400000000000001",
                0,
                0,
            )
            .unwrap(),
            1,
        )
        .unwrap();
        store.begin(&input, None).unwrap();
        assert_eq!(store.row(&input.job_id).unwrap().0.document, input.document);
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn reindexing_never_rebaselines_existing_receipts_or_uncancels_jobs() {
        for cancelled in [false, true] {
            let root = root();
            let store = Catalog::open(&root).unwrap();
            let input = request();
            store.begin(&input, None).unwrap();
            let result = outputs(&root, &input);
            if cancelled {
                store.make_receipt(&input, &result).unwrap();
                store.fail(&input.job_id, "cancelled", None).unwrap();
            } else {
                store.complete(&input, &result).unwrap();
            }
            drop(store);
            fs::remove_file(root.join("jobs.sqlite3")).unwrap();
            if !cancelled {
                fs::write(
                    root.join("jobs").join(&input.job_id).join("result.h5"),
                    b"\x89HDF\r\n\x1a\nchanged after completion",
                )
                .unwrap();
            }
            let store = Catalog::open(&root).unwrap();
            assert_eq!(
                store.page(None).unwrap().items[0].status,
                if cancelled { "cancelled" } else { "corrupt" }
            );
            assert!(store.verify_receipt(&input.job_id).is_err());
            drop(store);
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn incomplete_artifacts_fail_without_stranding_a_running_record() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let input = request();
        store.begin(&input, None).unwrap();
        let result = outputs(&root, &input);
        fs::remove_file(root.join("jobs").join(&input.job_id).join("result.h5")).unwrap();
        assert!(store.complete(&input, &result).is_err());
        assert_eq!(store.page(None).unwrap().items[0].status, "failed");
        assert!(store.retry_source(&input.job_id).is_ok());
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn queued_order_and_cancellation_survive_restart() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let inputs = [request(), request(), request()];
        for input in &inputs {
            store.enqueue(input, None).unwrap();
        }
        store.cancel_queued(&inputs[1].job_id).unwrap();
        store.set_queue_paused(false).unwrap();
        drop(store);
        let store = Catalog::open(&root).unwrap();
        let page = store.queue_page(None).unwrap();
        assert!(page.paused);
        assert_eq!(page.waiting, 2);
        assert_eq!(
            page.items.iter().map(|i| &i.id).collect::<Vec<_>>(),
            vec![&inputs[0].job_id, &inputs[2].job_id]
        );
        assert!(matches!(store.claim_next().unwrap(), Claim::Empty));
        store.set_queue_paused(false).unwrap();
        for input in [&inputs[0], &inputs[2]] {
            let Claim::Ready { request, .. } = store.claim_next().unwrap() else {
                panic!("missing FIFO claim")
            };
            assert_eq!(request.job_id, input.job_id);
            assert!(matches!(store.claim_next().unwrap(), Claim::Empty));
            store
                .fail(&request.job_id, "failed", Some("test-fixture"))
                .unwrap();
        }
        assert!(matches!(store.claim_next().unwrap(), Claim::Empty));
        assert_eq!(store.row(&inputs[1].job_id).unwrap().1, "cancelled");
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn pause_keeps_active_job_and_blocks_the_next_claim() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let a = request();
        let b = request();
        store.enqueue(&a, None).unwrap();
        store.enqueue(&b, None).unwrap();
        store.set_queue_paused(false).unwrap();
        assert!(matches!(store.claim_next().unwrap(), Claim::Ready { .. }));
        store.set_queue_paused(true).unwrap();
        let page = store.queue_page(None).unwrap();
        assert_eq!(page.active.unwrap().id, a.job_id);
        assert_eq!(page.waiting, 1);
        store.fail(&a.job_id, "failed", None).unwrap();
        assert!(matches!(store.claim_next().unwrap(), Claim::Empty));
        store.set_queue_paused(false).unwrap();
        let Claim::Ready { request, .. } = store.claim_next().unwrap() else {
            panic!("resume failed")
        };
        assert_eq!(request.job_id, b.job_id);
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn claim_cancel_races_never_cancel_a_different_job() {
        use std::sync::{Arc, Barrier};
        for _ in 0..12 {
            let root = root();
            let store = Arc::new(Catalog::open(&root).unwrap());
            let input = request();
            store.enqueue(&input, None).unwrap();
            store.set_queue_paused(false).unwrap();
            let barrier = Arc::new(Barrier::new(3));
            let claimant = {
                let store = store.clone();
                let barrier = barrier.clone();
                std::thread::spawn(move || {
                    barrier.wait();
                    store.claim_next().unwrap()
                })
            };
            let canceller = {
                let store = store.clone();
                let barrier = barrier.clone();
                let id = input.job_id.clone();
                std::thread::spawn(move || {
                    barrier.wait();
                    store.cancel_queued(&id)
                })
            };
            barrier.wait();
            let claim = claimant.join().unwrap();
            let cancelled = canceller.join().unwrap();
            match claim {
                Claim::Ready { request, .. } => {
                    assert_eq!(request.job_id, input.job_id);
                    assert_eq!(cancelled.unwrap_err(), "job_not_queued");
                    assert_eq!(store.row(&input.job_id).unwrap().1, "running");
                }
                Claim::Empty => {
                    cancelled.unwrap();
                    assert_eq!(store.row(&input.job_id).unwrap().1, "cancelled");
                }
                Claim::Rejected { .. } => panic!("valid input rejected"),
            }
            drop(store);
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn concurrent_claims_have_a_single_winner() {
        use std::sync::Arc;
        let root = root();
        let store = Arc::new(Catalog::open(&root).unwrap());
        for _ in 0..3 {
            store.enqueue(&request(), None).unwrap();
        }
        store.set_queue_paused(false).unwrap();
        let handles = (0..8)
            .map(|_| {
                let store = store.clone();
                std::thread::spawn(move || store.claim_next().unwrap())
            })
            .collect::<Vec<_>>();
        assert_eq!(
            handles
                .into_iter()
                .map(|h| h.join().unwrap())
                .filter(|claim| matches!(claim, Claim::Ready { .. }))
                .count(),
            1
        );
        assert_eq!(store.queue_page(None).unwrap().waiting, 2);
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn damaged_waiting_input_is_rejected_before_launch_and_next_can_run() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        let a = request();
        let b = request();
        store.enqueue(&a, None).unwrap();
        store.enqueue(&b, None).unwrap();
        fs::write(
            root.join("jobs").join(&a.job_id).join("input.json"),
            b"changed",
        )
        .unwrap();
        store.set_queue_paused(false).unwrap();
        assert!(matches!(store.claim_next().unwrap(),Claim::Rejected { id,.. } if id==a.job_id));
        assert_eq!(store.row(&a.job_id).unwrap().1, "failed");
        assert!(
            matches!(store.claim_next().unwrap(),Claim::Ready { request,.. } if request.job_id==b.job_id)
        );
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn queue_pagination_and_bound_are_enforced() {
        let root = root();
        let store = Catalog::open(&root).unwrap();
        for _ in 0..100 {
            store.enqueue(&request(), None).unwrap();
        }
        let overflow = request();
        assert_eq!(store.enqueue(&overflow, None).unwrap_err(), "queue_full");
        assert!(!root.join("jobs").join(overflow.job_id).exists());
        let first = store.queue_page(None).unwrap();
        let second = store.queue_page(first.next_cursor).unwrap();
        assert_eq!(first.items.len(), 20);
        assert_eq!(second.items.len(), 20);
        assert!(first.items[19].sequence < second.items[0].sequence);
        drop(store);
        fs::remove_dir_all(root).unwrap();
    }
}
