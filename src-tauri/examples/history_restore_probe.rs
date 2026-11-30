//! Exercise the same checked catalog restore used by the desktop command.
use reactqm_lib::{
    catalog::{Catalog, Claim},
    jobs::{JobRequest, WorkerConfig},
    scheduler::run_claimed,
};
use std::{
    path::Path,
    sync::{atomic::AtomicBool, Arc},
};

fn main() -> Result<(), String> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [mode, workspace, argument] = args.as_slice() else {
        return Err(
            "Usage: history_restore_probe calculate|restore|reject WORKSPACE REQUEST_OR_ID".into(),
        );
    };
    let catalog = Catalog::open(Path::new(workspace))?;
    match mode.as_str() {
        "calculate" => {
            let bytes = std::fs::read(argument).map_err(|error| error.to_string())?;
            let mut request: JobRequest =
                serde_json::from_slice(&bytes).map_err(|error| error.to_string())?;
            request.input_hash = request.document.fingerprint();
            catalog.enqueue(&request, None)?;
            catalog.set_queue_paused(false)?;
            let Claim::Ready { request, directory } = catalog.claim_next()? else {
                return Err("No calculation was claimed".into());
            };
            run_claimed(
                &catalog,
                &request,
                &directory,
                &WorkerConfig::development(),
                Arc::new(AtomicBool::new(false)),
                |_| {},
            )?;
        }
        "restore" => {
            let result = catalog
                .restore_checked(argument)?
                .calculation
                .ok_or("Missing calculation")?;
            assert_eq!(result.job_id, *argument);
        }
        "reject" => {
            // Prove the modified data still passes receipt and checksum validation.
            catalog.restore(argument)?;
            assert_eq!(
                catalog.restore_checked(argument).unwrap_err(),
                "artifact_invalid"
            );
            assert_eq!(
                catalog.restore_checked(argument).unwrap_err(),
                "job_not_succeeded"
            );
        }
        _ => return Err("Unknown probe mode".into()),
    }
    Ok(())
}
