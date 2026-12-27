from __future__ import annotations

import shutil
import threading
import time
from dataclasses import replace
from contextlib import ExitStack
from pathlib import Path

from Utils.diagnostics.crash_reports import (
    Failure, built_in_component, mark_reporting_stage, record_reporting_warning,
    operation_details, report_failure, reporting_log, reporting_operation,
)
from Utils.diagnostics.performance import InstallerTrace
from Utils.operations import OperationBusy, OperationCancelled
from Utils.downloads.install import InstallCallbacks, InstallControl, consume_pipeline
from Utils.deployment.locking import coordinated_game_mutation
from .acquire import Acquisition, _CombinedStop
from .archive_cache import ArchiveBudget
from .diagnostics import bind, emit, emit_exception, log_request
from .extraction import LARGE_BYTES
from .hashes import package_hash, file_hash
from .hosts import download_priority
from .models import InstallResult
from .paths import WabbajackError
from .preflight import preflight
from .profiles import prepare_profiles, publish_links, validate_links, refresh_profiles, referenced_profiles
from .reconstruct import Reconstruction
from .store import Store
from .verification import VerificationCache, bind_verification, verification_scope

_install_lock = threading.Lock()
_INSTALL_PHASES = {
    "Reconstructing archives": "archive_reconstruction",
    "Preparing profiles": "profile_preparation",
    "Preparing runtime components": "runtime_setup",
    "Linking profiles": "profile_publication",
    "Cleaning temporary files": "cleanup",
}


@reporting_operation("wabbajack_install")
def run_install(request, *, callbacks=None, control=None, report=None):
    supplied_callbacks = callbacks or InstallCallbacks()
    cb = replace(supplied_callbacks,
                 on_log=bind(reporting_log(supplied_callbacks.on_log), request.diagnostic_id))
    ctl = control or InstallControl()
    started = time.monotonic()
    log_request(cb.on_log, request, "install.request")
    emit(cb.on_log, "install.started", diagnostic_id=request.diagnostic_id,
         supplied_preflight=report is not None)
    if not _install_lock.acquire(blocking=False):
        emit(cb.on_log, "install.lock.rejected", diagnostic_id=request.diagnostic_id)
        raise WabbajackError("Another Wabbajack installation is running")
    emit(cb.on_log, "install.lock.acquired", diagnostic_id=request.diagnostic_id)
    store = None
    reconstruction = None
    installing = False
    contexts = ExitStack()
    last_phase, last_emit, phase_started = "", 0.0, 0.0
    def progress(phase, current, total, detail=""):
        nonlocal last_phase, last_emit, phase_started
        now = time.monotonic()
        if phase != last_phase:
            if code := _INSTALL_PHASES.get(phase):
                mark_reporting_stage(code)
            if last_phase:
                cb.on_log(f"{last_phase} finished in {now - phase_started:.2f}s")
                emit(cb.on_log, "install.phase.completed", dev_only=True, phase=last_phase,
                     elapsed_seconds=round(now - phase_started, 3))
            cb.on_log(phase)
            emit(cb.on_log, "install.phase.started", dev_only=True, phase=phase, detail=detail)
            phase_started = now
        if phase != last_phase or now - last_emit >= 0.1 or (total and current == total):
            cb.on_phase(phase, current, total, detail)
            last_phase, last_emit = phase, now

    def report_install_failure(exc):
        if getattr(exc, "_amethyst_dependency_reported", False):
            return
        stage = _INSTALL_PHASES.get(last_phase, "installation")
        record_reporting_warning("Wabbajack install failed", exc)
        report_failure(Failure.WABBAJACK_INSTALL, component=built_in_component(request.game, "Games"),
                       reason=stage, error=exc, wabbajack={
                           "name": request.package.name, "version": request.package.version,
                           "gallery_id": request.gallery_id, "mode": request.mode,
                       })

    try:
        mark_reporting_stage("verify_package")
        if request.game.get_deploy_active():
            raise WabbajackError("Restore the deployed game before installing or updating a modlist")
        cache = VerificationCache(directory=request.downloads / ".wabbajack-checks")
        contexts.enter_context(verification_scope(cache, ctl.stop, log=cb.on_log))
        actual_identity = package_hash(request.package.path)
        emit(cb.on_log, "install.package.verified", path=request.package.path,
             expected_identity=request.package.identity, actual_identity=actual_identity,
             matched=actual_identity == request.package.identity)
        if actual_identity != request.package.identity:
            raise WabbajackError("Modlist package changed after inspection")
        if request.game.get_deploy_active():
            raise WabbajackError("Restore the deployed game before installing or updating a modlist")
        cb.on_status("Checking installation requirements…")
        mark_reporting_stage("preflight")
        report = report or preflight(request, ctl.stop, log=cb.on_log)
        emit(cb.on_log, "install.preflight.result", ok=report.ok,
             checks=len(report.checks), blocking=sum(c.status == "error" for c in report.checks),
             warnings=sum(c.status == "warning" for c in report.checks),
             required_archives=len(report.required_archives or []),
             cached_archives=len(report.cached), game_file_archives=len(report.game_files),
             prepared_game_files=len(report.prepared_game_files),
             download_bytes=report.download_bytes, install_bytes=report.install_bytes)
        if not report.ok:
            raise WabbajackError("\n".join(f"{c.name}: {c.detail}" for c in report.checks if c.status == "error"))
        store = Store(request.directory, Path(request.game.get_profile_root()), log=cb.on_log)
        emit(cb.on_log, "install.game_lock.waiting", game=request.package.game)
        with (coordinated_game_mutation(request.game, "wabbajack.install"),
              store.exclusive(progress=progress)):
            mark_reporting_stage("prepare_installation")
            emit(cb.on_log, "install.game_lock.acquired", game=request.package.game)
            if request.game.get_deploy_active():
                raise WabbajackError("Restore the deployed game before modifying this installation")
            installing = True
            clear_overwrite = request.mode == "update" or (
                request.mode == "resume"
                and store.get("pending_overwrite_cleanup") == request.package.identity)
            store.set("pending_overwrite_cleanup", request.package.identity if clear_overwrite else None)
            store.set("status", "installing")
            store.set("pending_package", request.package.identity)
            store.set("name", request.package.name)
            store.set("gallery_id", request.gallery_id)
            if request.gallery_metadata:
                store.set("gallery_metadata", request.gallery_metadata)
            store.set("game", request.package.game)
            store.set("selected_profiles", request.profiles)
            store.set("setup_options", request.setup_options)
            store.set("skip_game_files", request.skip_game_files)
            store.set("pending_authored_profiles", request.package.profiles)
            saved = store.directory / (request.package.identity + ".wabbajack")
            package_xxhash = None
            if request.package.path.resolve() != saved.resolve():
                emit(cb.on_log, "install.package.persisting", source=request.package.path,
                     target=saved)
                from .gallery import cache_root
                from .hashes import persist_package
                gallery_root = cache_root().resolve()
                source = request.package.path
                owned = (request.gallery_id and not source.is_symlink()
                         and source.parent.resolve() == gallery_root)
                package_xxhash, method = persist_package(
                    source, saved, request.package.identity, ctl.stop,
                    allow_hardlink=bool(owned))
                emit(cb.on_log, "install.package.persisted", source=source,
                     target=saved, method=method)
            store.set("package_path", str(saved))
            store.set("pending_package_xxhash",
                      package_xxhash or file_hash(saved, ctl.stop))
            request.package.path = saved
            budget = (ArchiveBudget(report.archive_budget_bytes, ctl.stop, cb.on_log)
                      if request.clear_archives else None)
            pipeline_control = (replace(ctl, stop=_CombinedStop(ctl.stop, budget.failed))
                                if budget else ctl)
            reconstruction = Reconstruction(request, store, cb, pipeline_control)
            needed = reconstruction.needed_archives(progress=progress)
            store.set("downloads", str(request.downloads))
            store.set("source_roots", {k: str(v) for k, v in request.game_roots.items()})
            cb.on_display_total(report.download_bytes)
            with Acquisition(
                    request, report, cb, pipeline_control, archives=needed, budget=budget) as acquire:
                if budget:
                    needed_keys = {archive.key for archive in needed}
                    for archive in request.package.archives.values():
                        if archive.key in needed_keys or archive.kind == "GameFileSource":
                            continue
                        path = acquire.owned.target(archive)
                        if acquire.owned.owns(archive, path):
                            reconstruction.sync_archive_outputs(archive)
                            acquire.clear_archive(archive, path, required=True)
                automatic = [a for a in needed if acquire.automatic(a)]
                manual = [a for a in needed if not acquire.automatic(a)]
                download_plan = [a for a in needed
                    if a.key not in report.cached
                    and a.key not in report.game_files
                    and a.key not in report.prepared_game_files
                    and a.kind != "GameFileSource"]
                cb.on_mod_plan([(acquire.ids[a.key], a.size) for a in download_plan])
                from Utils.ui.config import (
                    load_collection_settings, _MAX_EXTRACT_WORKERS_CEILING)
                from Utils.archives.budget import ExtractionMemoryBudget
                settings = load_collection_settings()
                download_order = settings.get("download_order", "balanced")
                ctl.extract_workers.set_default(settings["max_extract_workers"])
                memory = ExtractionMemoryBudget(
                    max_workers=_MAX_EXTRACT_WORKERS_CEILING, max_large_workers=2)
                reconstruction.extraction_memory = memory
                priorities = reconstruction.archive_priorities()
                from .scheduling import InstallResources
                from .archive_cache import ready_budget
                scheduler_trace = InstallerTrace("wabbajack")
                scheduler_trace.configure(
                    download_workers=settings["max_concurrent"],
                    install_workers=_MAX_EXTRACT_WORKERS_CEILING)
                resources = contexts.enter_context(InstallResources(
                    ctl.extract_workers, request, acquire, priorities, log=cb.on_log,
                    on_state=cb.on_extract_state,
                    on_system_stats=cb.on_system_stats, trace=scheduler_trace))
                reconstruction.worker_limit = resources
                update_extraction = cb.on_extract_update
                def extraction_progress(row, current, total):
                    resources.progress(row, current, total)
                    update_extraction(row, current, total)
                reconstruction.cb = replace(cb, on_extract_update=extraction_progress)
                queue_budget = ready_budget(download_plan)
                planned_downloads = {a.key for a in download_plan}
                def ready_cost(archive):
                    return max(1, archive.size) if archive.key in planned_downloads else 0
                large_archives = {
                    archive.key for archive in needed
                    if max(archive.size, sum(
                        d.output_size for d in reconstruction.by_archive.get(archive.key, ())
                        if d.path not in reconstruction._skipped_dependencies)) >= LARGE_BYTES}
                emit(cb.on_log, "install.pipeline.configured", archives=len(needed),
                     download_first=False, adaptive_overlap=True,
                     clear_archives=request.clear_archives,
                     archive_budget_bytes=report.archive_budget_bytes,
                     automatic=len(automatic), manual=len(manual),
                     download_workers=settings["max_concurrent"],
                     large_download_workers=(min(2, max(0, settings["max_concurrent"] - 1))
                                             if download_order == "balanced" else 0),
                     download_order=download_order,
                     extraction_workers=settings["max_extract_workers"],
                     cpu_threads_per_extractor=resources.cpu_threads,
                     cpu_threads_policy="adaptive-shared-budget",
                     ready_archive_budget_bytes=queue_budget,
                     extraction_order="dependencies-by-downstream-impact-then-smallest-estimated-work",
                     extraction_queue_capacity=max(
                         settings["max_concurrent"] + _MAX_EXTRACT_WORKERS_CEILING + 8,
                         32, len(needed) + _MAX_EXTRACT_WORKERS_CEILING),
                     extraction_memory_budget_bytes=memory.budget,
                     extraction_memory_estimate="decoder-working-set",
                     large_extraction_workers=2,
                     large_extraction_workers_with_small_work=1,
                     extraction_capacity_claim="before-queue-removal",
                     extraction_spike_factor=memory.SPIKE_FACTOR,
                     automatic_sample=[a.name for a in automatic[:20]],
                     automatic_sample_truncated=len(automatic) > 20,
                     manual_sample=[a.name for a in manual[:20]],
                     manual_sample_truncated=len(manual) > 20)
                counts = [0, 0]
                downloads_complete = False
                download_stage = "Downloading and reconstructing archives"
                count_lock = threading.Lock()
                def update_status():
                    if downloads_complete:
                        progress("Reconstructing archives", counts[1], len(needed),
                                 f"Installed {counts[1]:,}/{len(needed):,} archives")
                    else:
                        cb.on_status(f"{download_stage} · Ready {counts[0]:,}/{len(needed):,} · Installed {counts[1]:,}/{len(needed):,}")
                def start_download_group(priority):
                    source = ("Google Drive", "other sources", "Nexus")[priority]
                    emit(cb.on_log, "install.download_group.started", source=source)
                    update_status()
                def ready(archive):
                    emit(cb.on_log, "install.archive.ready", dev_only=True, archive=archive.name,
                         archive_hash=archive.key, row=acquire.ids[archive.key])
                    with count_lock:
                        counts[0] += 1
                        update_status()
                    cb.on_extract_queue(acquire.ids[archive.key], archive.name)
                def downloads_finished():
                    nonlocal downloads_complete
                    resources.downloads_complete()
                    if pipeline_control.stop.is_set():
                        return
                    acquire.finish_progress()
                    downloads_complete = True
                    update_status()
                def install(archive, path):
                    archive_started = time.monotonic()
                    try:
                        cleanup = bool(budget) and acquire.owned.owns(archive, path)
                        with resources.work(acquire.ids[archive.key], pipeline_control.stop,
                                            name=archive.name) as work:
                            waited = reconstruction.install_archive(archive, path, durable=cleanup)
                            with work.phase("archive_cleanup"):
                                acquire.clear_archive(archive, path, required=cleanup)
                        resources.completed(acquire.ids[archive.key])
                        cb.on_row_installed(acquire.ids[archive.key])
                        emit(cb.on_log, "install.archive.extraction_completed", dev_only=True,
                             archive=archive.name,
                             capacity_wait_seconds=round(waited, 3),
                             active_seconds=round(time.monotonic() - archive_started - waited, 3),
                             elapsed_seconds=round(time.monotonic() - archive_started, 3))
                    except BaseException as exc:
                        emit_exception(cb.on_log, "install.archive.extraction_failed", exc,
                                       archive=archive.name, path=path,
                                       elapsed_seconds=round(time.monotonic() - archive_started, 3))
                        raise
                    finally:
                        cb.on_extract_remove(acquire.ids[archive.key])
                    with count_lock:
                        counts[1] += 1
                        update_status()
                mark_reporting_stage("acquire_archives")
                progress(download_stage, 0, len(needed),
                         "Reconstruction adjusts to available CPU, memory and storage capacity")
                cb.on_agg_download(0, report.download_bytes, 0.0)
                update_status()
                def pipeline_error(item, exc):
                    if budget:
                        budget.fail()
                    cb.on_log(f"{item.name}: {exc}")
                    emit_exception(cb.on_log, "install.pipeline.item_failed", exc,
                                   archive=item.name, archive_hash=item.key)
                reconstruction.start_builds()
                try:
                    errors = consume_pipeline(automatic, bind_verification(acquire), bind_verification(install), pipeline_control, manual_items=manual,
                        download_workers=settings["max_concurrent"],
                        download_order=download_order,
                        install_workers=_MAX_EXTRACT_WORKERS_CEILING,
                        on_ready=ready, on_discard=lambda a: cb.on_extract_remove(acquire.ids[a.key]),
                        on_error=pipeline_error, prefetch=acquire.prefetch,
                        manual_acquire=bind_verification(acquire.manual),
                        worker_limit=resources, defer_large=False,
                        is_large=lambda archive: archive.key in large_archives,
                        on_downloads_complete=downloads_finished,
                        download_group=download_priority, on_download_group=start_download_group,
                        interleave_groups=True, install_key=lambda archive: priorities[archive.key],
                        ready_budget_bytes=queue_budget, ready_cost=ready_cost,
                        on_queue_changed=resources.queue_changed,
                        trace=scheduler_trace if scheduler_trace.enabled else None)
                except BaseException:
                    scheduler_trace.finish("failed")
                    raise
                else:
                    scheduler_trace.finish(
                        "stopped" if pipeline_control.stop.is_set()
                        else "errors" if errors else "complete")
                emit(cb.on_log, "install.pipeline.completed", errors=len(errors),
                     archives_ready=counts[0], archives_installed=counts[1],
                     stopped=ctl.stop.is_set(), paused=ctl.pause.is_set(),
                     cancelled=ctl.cancel.is_set())
            if ctl.stop.is_set():
                status = "paused" if ctl.pause.is_set() else "cancelled"
                store.set("status", status)
                emit(cb.on_log, "install.stopped", status=status,
                     elapsed_seconds=round(time.monotonic() - started, 3))
                return InstallResult(status, message="Verified downloads and completed work were retained.")
            if errors:
                operation_details(failed_archives=len(errors), archives_ready=counts[0],
                                  installed_archives=counts[1])
                actionable = [(a, e) for a, e in errors if not isinstance(e, InterruptedError)]
                for archive, error in (actionable or errors)[:20]:
                    detail = " ".join(str(error).splitlines())
                    record_reporting_warning(f"Wabbajack archive failed ({archive.name}): {detail}")
                message = "\n".join(f"{a.name}: {e}" for a, e in errors[:20])
                raise WabbajackError("Required files failed:\n" + message) from (actionable or errors)[0][1]
            desired = reconstruction.finish(progress=progress)
            from .post_install import prepare_stock, prepare_smapi, apply_adjustments
            task_records, generated_mods, priority_mods = {}, [], []
            if request.skip_game_files:
                from .manifest import stock_folder
                from .paths import within
                stock = stock_folder(request.package)
                if stock:
                    within(reconstruction.output, stock).mkdir(parents=True, exist_ok=True)
                emit(cb.on_log, "install.game_setup.skipped", development_inspection=True)
            else:
                prepare_stock(request, store, desired, ctl.stop, progress, log=cb.on_log)
                from .setup_tasks import run_tasks
                task_records = run_tasks(request, store, desired, ctl.stop, progress,
                                         log=cb.on_log)
                from .bsa_setup import run_setup
                generated_mods = run_setup(request, store, desired, ctl.stop, progress,
                                           log=cb.on_log)
                priority_mods = prepare_smapi(request, store, desired, ctl.stop, progress,
                                             log=cb.on_log)
            progress("Preparing profiles", 0, 0, "Applying authored profiles, INIs and launch settings")
            profiles = prepare_profiles(request, store, reconstruction, desired,
                                        generated_mods=generated_mods,
                                        priority_mods=priority_mods,
                                        progress=progress, log=cb.on_log)
            apply_adjustments(request, store, desired, ctl.stop, progress,
                              log=cb.on_log, adapter=reconstruction.adapter)
            validate_links(store, profiles, log=cb.on_log)
            overwrite_profiles = [profile.name for profile in profiles] if clear_overwrite else None
            current, conflicts = store.preview(
                desired, repair=request.mode == "repair", overwrite_profiles=overwrite_profiles,
                stop=ctl.stop, progress=progress)
            choices = {}
            if conflicts:
                emit(cb.on_log, "install.conflicts.waiting", count=len(conflicts),
                     paths=[conflict.path for conflict in conflicts[:50]],
                     paths_truncated=len(conflicts) > 50)
                if not request.resolve_conflicts:
                    raise WabbajackError(f"{len(conflicts)} local changes require update review")
                choices = request.resolve_conflicts(conflicts)
                if choices is None or ctl.stop.is_set():
                    store.set("status", "paused")
                    emit(cb.on_log, "install.conflicts.deferred", count=len(conflicts))
                    return InstallResult("paused", message="Update review was deferred.")
                if any(c.path not in choices or choices[c.path] not in {"keep", "author"} for c in conflicts):
                    raise WabbajackError("Every update conflict must be reviewed")
                emit(cb.on_log, "install.conflicts.resolved", count=len(conflicts),
                     choices=choices)
            from .runtime import ensure_runtime
            progress("Preparing runtime components", 0, 0, "Installing accepted runtime requirements")
            if not request.skip_game_files:
                ensure_runtime(request, ctl.stop, cb.on_log)
            if ctl.stop.is_set():
                store.set("status", "paused")
                emit(cb.on_log, "install.publication.deferred")
                return InstallResult("paused", message="Publication was deferred.")
            if request.game.get_deploy_active():
                raise WabbajackError("Restore the game before publishing the installation")
            store.publish(desired, choices, current, {"version": request.package.version,
                "pending_overwrite_cleanup": None,
                "package_identity": request.package.identity, "gallery_id": request.gallery_id,
                "package_xxhash": store.get("pending_package_xxhash"),
                "authored_profiles": request.package.profiles,
                "setup_tasks": task_records, "setup_options": request.setup_options,
                "bsa_setup": store.get("pending_bsa_setup", {}) if generated_mods else {},
                "fixes": request.fixes, "readme": request.package.metadata.get("Readme", ""),
                "remaining_instructions": [c.detail for c in report.checks if c.name in {"Author instructions", "Linux compatibility", "Tool output configuration", "Development inspection", "Skipped game outputs"}]},
                stop=ctl.stop, progress=progress, overwrite_profiles=overwrite_profiles)
            progress("Linking profiles", 0, 0, "Connecting profiles to the shared mods directory")
            publish_links(store, profiles, log=cb.on_log)
            all_profiles = referenced_profiles(store.directory, store.profile_root,
                                               cb.on_log)
            all_profiles = list(dict.fromkeys([*all_profiles, *profiles]))
            names = store.get("profile_names", {})
            selected = names.get(request.package.selected_profile, profiles[0].name)
            profile_by_name = {profile.name: profile for profile in profiles}
            if selected not in profile_by_name:
                selected = profiles[0].name
            refresh_profiles(request, all_profiles, cb.on_log, progress=progress,
                             stop=ctl.stop, foreground=[profile_by_name[selected]])
            store.set("status", "complete")
            store.flush_completed()
            progress("Cleaning temporary files", 0, 0,
                     "Removing completed temporary work" if request.clear_archives else
                     "Keeping downloaded archives and removing completed temporary work")
            shutil.rmtree(store.work)
            with store.db:
                store.db.execute("DELETE FROM completed")
            progress("Installation complete", 1, 1, "Selected profile is ready")
            result = InstallResult("complete", profiles, selected, len(desired),
                                   "Development inspection complete. Game files and dependent outputs were omitted; this installation is incomplete."
                                   if request.skip_game_files else
                                   "Installation complete. Review the author's remaining instructions.")
            emit(cb.on_log, "install.completed", diagnostic_id=request.diagnostic_id,
                 profiles=profiles, selected_profile=selected, outputs=len(desired),
                 elapsed_seconds=round(time.monotonic() - started, 3))
            return result
    except InterruptedError as exc:
        emit_exception(cb.on_log, "install.interrupted", exc,
                       diagnostic_id=request.diagnostic_id,
                       stopped=ctl.stop.is_set(), paused=ctl.pause.is_set(),
                       cancelled=ctl.cancel.is_set(),
                       elapsed_seconds=round(time.monotonic() - started, 3))
        if not ctl.stop.is_set():
            if installing:
                report_install_failure(exc)
            if store:
                store.set("status", "interrupted")
            raise
        status = "paused" if ctl.pause.is_set() else "cancelled"
        if store:
            store.set("status", status)
        return InstallResult(status, message="Verified downloads and completed work were retained.")
    except BaseException as exc:
        emit_exception(cb.on_log, "install.failed", exc,
                       diagnostic_id=request.diagnostic_id,
                       phase=last_phase,
                       elapsed_seconds=round(time.monotonic() - started, 3))
        if (installing and not ctl.stop.is_set() and isinstance(exc, Exception)
                and not isinstance(exc, (OperationBusy, OperationCancelled))):
            report_install_failure(exc)
        if store and store.get("status") != "committing":
            store.set("status", "interrupted")
        raise
    finally:
        if reconstruction:
            reconstruction.close_builds()
        if store:
            store.close()
        contexts.close()
        _install_lock.release()
        emit(cb.on_log, "install.lock.released", diagnostic_id=request.diagnostic_id,
             elapsed_seconds=round(time.monotonic() - started, 3))
