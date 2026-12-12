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
    if let [mode, workspace, first, second] = args.as_slice() {
        if mode == "barriers" {
            let result = reactqm_lib::barriers::compare(
                &Catalog::open(Path::new(workspace))?,
                &[first.clone(), second.clone()],
            )?;
            println!(
                "{}",
                serde_json::to_string(&result).map_err(|e| e.to_string())?
            );
            return Ok(());
        }
        if mode == "grids" {
            let result = reactqm_lib::grid::compare(
                &Catalog::open(Path::new(workspace))?,
                &[first.clone(), second.clone()],
            )?;
            println!(
                "{}",
                serde_json::to_string(&result).map_err(|e| e.to_string())?
            );
            return Ok(());
        }
    }
    if let [mode, workspace, format, output, ids @ ..] = args.as_slice() {
        if mode == "export" {
            use reactqm_lib::history_export::{save, Format};
            let format = match format.as_str() {
                "xyz" => Format::Xyz,
                "csv" => Format::Csv,
                "trajectory" => Format::Trajectory,
                _ => return Err("Unknown export format".into()),
            };
            return save(
                &Catalog::open(Path::new(workspace))?,
                ids,
                format,
                Path::new(output),
            );
        }
    }
    let [mode, workspace, argument] = args.as_slice() else {
        return Err(
            "Usage: history_restore_probe calculate|vibrations|restore|reject WORKSPACE REQUEST_OR_ID".into(),
        );
    };
    let catalog = Catalog::open(Path::new(workspace))?;
    match mode.as_str() {
        "calculate" | "vibrations" | "other-grid" | "transition" => {
            let request = if mode == "transition" {
                reactqm_lib::transition::from_path(&catalog, argument, 1)?
            } else if mode == "other-grid" {
                reactqm_lib::grid::counterpart(&catalog, argument, 1)?
            } else if mode == "vibrations" {
                reactqm_lib::vibrations::from_optimization(&catalog, argument, 1)?
            } else {
                let bytes = std::fs::read(argument).map_err(|error| error.to_string())?;
                let mut request: JobRequest =
                    serde_json::from_slice(&bytes).map_err(|error| error.to_string())?;
                request.input_hash = request.document.fingerprint();
                request
            };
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
        "reject" | "reject-species" | "reject-field" => {
            // Prove the modified data still passes receipt and checksum validation.
            catalog.verify_receipt(argument)?;
            let rejected = match mode.as_str() {
                "reject-species" => {
                    use reactqm_lib::stoichiometry::{from_history, Selection};
                    let term = Selection {
                        job_id: argument.clone(),
                        coefficient: 1,
                    };
                    from_history(
                        &catalog,
                        1,
                        298.15,
                        false,
                        vec![term.clone()],
                        vec![term],
                        None,
                    )
                    .err()
                }
                "reject-field" => {
                    use reactqm_lib::fields::{load, Field};
                    load(
                        &catalog,
                        argument,
                        Field::Density,
                        &WorkerConfig::development(),
                    )
                    .err()
                }
                _ => catalog.restore_checked(argument).err(),
            };
            assert_eq!(rejected.as_deref(), Some("artifact_invalid"));
            assert_eq!(
                catalog.restore_checked(argument).unwrap_err(),
                "job_not_succeeded"
            );
        }
        _ => return Err("Unknown probe mode".into()),
    }
    Ok(())
}
