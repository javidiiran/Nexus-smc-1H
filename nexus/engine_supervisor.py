"""Keep all independent NEXUS engines running the current main-branch version."""
from __future__ import annotations

import base64
import gzip
import json
import os
from datetime import datetime, timezone

import requests

API = "https://api.github.com"
ACTIVE_STATUSES = {"queued", "in_progress", "pending", "requested", "waiting"}
WORKFLOWS = (
    "nexus-engine1.yml",
    "nexus-engine2.yml",
)


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _main_sha(repository: str, token: str) -> str:
    response = requests.get(
        f"{API}/repos/{repository}/commits/main",
        headers=_headers(token), timeout=25,
    )
    response.raise_for_status()
    sha = str(response.json().get("sha") or "")
    if not sha:
        raise RuntimeError("GitHub did not return the current main commit SHA.")
    return sha



def _runtime_tree(repository: str, commit_sha: str, token: str) -> dict[str, str] | None:
    response = requests.get(
        f"{API}/repos/{repository}/git/trees/{commit_sha}",
        headers=_headers(token),
        params={"recursive": "1"},
        timeout=30,
    )
    if response.status_code != 200:
        return None
    payload = response.json()
    if payload.get("truncated") or not isinstance(payload.get("tree"), list) or not payload.get("tree"):
        return None

    non_runtime_prefixes = ("data/", "tests/", "docs/", "README")
    non_runtime_files = {
        "scripts/verify_master_ready.py",
        "nexus/engine_supervisor.py",
        ".github/workflows/nexus-guardian.yml",
        ".github/workflows/nexus-master-package.yml",
        ".github/workflows/nexus-futures.yml",
    }
    return {
        str(item.get("path")): str(item.get("sha"))
        for item in payload.get("tree", [])
        if item.get("type") == "blob"
        and item.get("path")
        and not str(item.get("path")).startswith(non_runtime_prefixes)
        and str(item.get("path")) not in non_runtime_files
    }


def _same_code_version(repository: str, run_sha: str, current_sha: str, token: str) -> bool:
    """Compare runtime file trees, even when GitHub's commit comparison is truncated."""
    if run_sha == current_sha:
        return True
    for base_sha, head_sha in ((run_sha, current_sha), (current_sha, run_sha)):
        response = requests.get(
            f"{API}/repos/{repository}/compare/{base_sha}...{head_sha}",
            headers=_headers(token), params={"per_page": 100}, timeout=25,
        )
        if response.status_code != 200:
            continue
        payload = response.json()
        if payload.get("status") == "identical":
            return True
        files = payload.get("files") or []
        total_commits = int(payload.get("total_commits") or 0)
        if files and total_commits <= 250:
            non_runtime_prefixes = ("data/", "tests/", "docs/", "README")
            non_runtime_files = {
                "scripts/verify_master_ready.py",
        "nexus/engine_supervisor.py",
                ".github/workflows/nexus-guardian.yml",
                ".github/workflows/nexus-master-package.yml",
                ".github/workflows/nexus-futures.yml",
            }
            return all(
                str(item.get("filename") or "").startswith(non_runtime_prefixes)
                or str(item.get("filename") or "") in non_runtime_files
                for item in files
            )
        # The compare endpoint only returns a bounded file list. For long
        # data-commit histories, compare the actual runtime trees instead.
        if total_commits > 250 or not files:
            break

    run_tree = _runtime_tree(repository, run_sha, token)
    current_tree = _runtime_tree(repository, current_sha, token)
    return run_tree is not None and current_tree is not None and run_tree == current_tree


def _snapshot_document(repository: str, token: str, path: str) -> dict | None:
    """Read and decode one published pipeline document from the main branch."""
    response = requests.get(
        f"{API}/repos/{repository}/contents/{path}",
        headers=_headers(token), params={"ref": "main"}, timeout=25,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    payload = response.json()
    encoded = "".join(str(payload.get("content") or "").split())
    if not encoded:
        # GitHub's Contents API omits inline content for files larger than 1 MB.
        # Engine 1's compressed market snapshot is larger than that limit.
        blob_sha = payload.get("sha")
        if not blob_sha:
            return None
        blob_response = requests.get(
            f"{API}/repos/{repository}/git/blobs/{blob_sha}",
            headers=_headers(token), timeout=25,
        )
        blob_response.raise_for_status()
        blob_payload = blob_response.json()
        encoded = "".join(str(blob_payload.get("content") or "").split())
    if not encoded:
        raise RuntimeError(f"GitHub returned no blob content for {path}.")
    value = json.loads(base64.b64decode(encoded).decode("utf-8"))
    if isinstance(value, dict) and value.get("_nexus_storage_encoding") == "gzip+base64":
        packed = base64.b64decode(value.get("data") or "", validate=True)
        value = json.loads(gzip.decompress(packed).decode("utf-8"))
    return value if isinstance(value, dict) else None


def _document_timestamp_is_fresh(
    document: dict | None, timestamp_key: str = "generated_at",
    max_age_seconds: int = 15 * 60,
) -> bool:
    if not isinstance(document, dict) or not document.get(timestamp_key):
        return False
    stamp = datetime.fromisoformat(str(document[timestamp_key]).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return -5 * 60 <= age <= max_age_seconds


def _snapshot_is_fresh(
    repository: str, token: str, path: str, timestamp_key: str = "generated_at",
    max_age_seconds: int = 15 * 60,
) -> bool:
    """Check the published data, not merely whether a workflow run once succeeded."""
    return _document_timestamp_is_fresh(
        _snapshot_document(repository, token, path), timestamp_key, max_age_seconds
    )


def ensure_engine_workflow(
    repository: str, token: str, workflow: str, current_sha: str | None = None
) -> str:
    current_sha = current_sha or _main_sha(repository, token)
    url = f"{API}/repos/{repository}/actions/workflows/{workflow}/runs"
    response = requests.get(
        url, headers=_headers(token),
        params={"branch": "main", "per_page": 50}, timeout=25,
    )
    response.raise_for_status()
    runs = response.json().get("workflow_runs", [])
    active = [
        run for run in runs
        if run.get("head_branch") == "main"
        and run.get("status") in ACTIVE_STATUSES
    ]
    version_cache: dict[str, bool] = {}
    def same_version(run: dict) -> bool:
        sha = str(run.get("head_sha") or "")
        if sha not in version_cache:
            version_cache[sha] = _same_code_version(repository, sha, current_sha, token)
        return version_cache[sha]
    current_runs = [run for run in active if same_version(run)]
    stale_runs = [run for run in active if not same_version(run)]

    cancelled = []
    # An active workflow is not proof that its published market/entry report
    # is still advancing. Recover a stuck runner when its own output is stale.
    freshness_checks = {
        "nexus-engine1.yml": ("data/engine1_latest.json", "generated_at", 15 * 60, 10 * 60),
        "nexus-engine2.yml": ("data/engine2_candidates.json", "generated_at", 15 * 60, 12 * 60),
        # Legacy compatibility for existing state/report tests only; this
        # workflow is no longer in WORKFLOWS and is never dispatched by Guardian.
        "nexus-engine3.yml": ("data/engine3_status.json", "checked_at", 5 * 60, 8 * 60),
    }
    if current_runs and workflow in freshness_checks:
        snapshot_path, timestamp_key, max_age, startup_grace = freshness_checks[workflow]
        if not _snapshot_is_fresh(
            repository, token, snapshot_path,
            timestamp_key=timestamp_key, max_age_seconds=max_age,
        ):
            newest_current = max(current_runs, key=lambda x: x.get("created_at") or "")
            try:
                created = datetime.fromisoformat(
                    str(newest_current.get("created_at") or "").replace("Z", "+00:00")
                )
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                runner_age = (datetime.now(timezone.utc) - created).total_seconds()
            except (TypeError, ValueError):
                runner_age = startup_grace + 1
            if runner_age < startup_grace:
                state = newest_current.get("status")
                return (
                    f"{workflow}: current main {state} run "
                    f"#{newest_current.get('run_number')} is still within startup grace; "
                    f"waiting for {snapshot_path} to publish"
                )
            stale_runs.extend(current_runs)
            current_runs = []

    for run in stale_runs:
        run_id = run.get("id")
        if not run_id:
            continue
        cancel = requests.post(
            f"{API}/repos/{repository}/actions/runs/{run_id}/cancel",
            headers=_headers(token), timeout=25,
        )
        # A run can finish between listing and cancellation. In that case the
        # next supervisor pass will observe the final state and recover safely.
        if cancel.status_code not in (202, 409, 404):
            cancel.raise_for_status()
        cancelled.append(run.get("run_number"))

    if current_runs:
        newest = max(current_runs, key=lambda x: x.get("created_at") or "")
        state = newest.get("status")
        suffix = f"; cancelled stale runs {cancelled}" if cancelled else ""
        return (
            f"{workflow}: current main {state} run #{newest.get('run_number')}"
            f" ({current_sha[:8]}){suffix}"
        )

    # Engine 1 is a long-lived producer. Engine 2 is event-driven: the
    # published source package, not completion of the long-running Engine 1
    # workflow, determines whether a new selection pass is due.
    if workflow == "nexus-engine2.yml":
        engine1_document = _snapshot_document(
            repository, token, "data/engine1_latest.json"
        )
        if not _document_timestamp_is_fresh(engine1_document, max_age_seconds=15 * 60):
            return "nexus-engine2.yml: waiting for an Engine 1 package no older than 15 minutes"
        engine1_stamp = str(engine1_document.get("generated_at") or "")
        engine2_document = _snapshot_document(
            repository, token, "data/engine2_candidates.json"
        )
        consumed_stamp = str(
            (engine2_document or {}).get("source_engine1_generated_at") or ""
        )
        if (
            consumed_stamp == engine1_stamp
            and (engine2_document or {}).get("source_engine1_fresh") is True
        ):
            return "nexus-engine2.yml: latest Engine 1 package is already consumed"

    # Engine 1 is a continuous producer. If no current runner exists, start
    # it immediately; a recently completed session is not a reason to wait.
    # Engine 2 is recovered above by comparing the source timestamp it consumed.
    if workflow == "nexus-engine1.yml":
        if not _snapshot_is_fresh(repository, token, "data/engine1_latest.json"):
            print(
                f"{workflow}: published snapshot is stale or missing; "
                "starting a replacement continuous producer.",
                flush=True,
            )

    dispatch = requests.post(
        f"{API}/repos/{repository}/actions/workflows/{workflow}/dispatches",
        headers=_headers(token), json={"ref": "main"}, timeout=25,
    )
    if dispatch.status_code not in (201, 204):
        raise RuntimeError(
            f"Could not dispatch current {workflow}: "
            f"HTTP {dispatch.status_code} {dispatch.text[:400]}"
        )
    suffix = f"; cancelled stale runs {cancelled}" if cancelled else ""
    return f"{workflow}: dispatched current main {current_sha[:8]}{suffix}"



def ensure_telegram_listener(
    repository: str, token: str, current_sha: str | None = None
) -> str:
    """Keep exactly one current-main Telegram long-poll listener alive.

    Older listener workflow revisions used different concurrency groups, so
    GitHub can leave multiple getUpdates pollers running at once. The guardian
    compares their runtime source versions, cancels stale/duplicate pollers,
    and preserves one current poller or the newest current pending job.
    """
    workflow = "nexus-futures.yml"
    current_sha = current_sha or _main_sha(repository, token)
    url = f"{API}/repos/{repository}/actions/workflows/{workflow}/runs"
    # Do not page through every completed workflow run: a busy repository can
    # create hundreds of commits while an old long-poll listener remains active.
    # Query each active run status directly so old pollers cannot hide past page 1.
    runs_by_id: dict[int, dict[str, Any]] = {}
    for status in sorted(ACTIVE_STATUSES):
        response = requests.get(
            url, headers=_headers(token),
            params={"branch": "main", "status": status, "per_page": 100}, timeout=25,
        )
        response.raise_for_status()
        for run in response.json().get("workflow_runs", []):
            if run.get("id") is not None:
                runs_by_id[int(run["id"])] = run
    runs = list(runs_by_id.values())
    active_listener_runs: list[dict[str, Any]] = []
    pending_listener_runs: list[dict[str, Any]] = []
    preparing_listener_runs: list[dict[str, Any]] = []
    version_cache: dict[str, bool] = {}

    def same_version(run: dict[str, Any]) -> bool:
        sha = str(run.get("head_sha") or "")
        if not sha:
            return False
        if sha not in version_cache:
            version_cache[sha] = _same_code_version(repository, sha, current_sha, token)
        return version_cache[sha]

    for run in runs:
        if (run.get("head_branch") != "main"
                or run.get("status") not in ACTIVE_STATUSES):
            continue
        jobs_response = requests.get(
            f"{API}/repos/{repository}/actions/runs/{run.get('id')}/jobs",
            headers=_headers(token), params={"per_page": 100}, timeout=25,
        )
        jobs_response.raise_for_status()
        jobs = jobs_response.json().get("jobs", [])
        listener_jobs = [job for job in jobs if job.get("name") == "telegram-listener"]
        for job in listener_jobs:
            item = {
                **run, "listener_job_id": job.get("id"),
                "listener_job_status": job.get("status"),
            }
            if job.get("status") == "in_progress":
                active_listener_runs.append(item)
            elif job.get("status") in {"queued", "pending"}:
                pending_listener_runs.append(item)
        if not listener_jobs:
            test_jobs = [job for job in jobs if job.get("name") == "tests"]
            if any(
                job.get("status") == "in_progress"
                or (job.get("status") == "completed" and job.get("conclusion") == "success")
                for job in test_jobs
            ):
                preparing_listener_runs.append(run)

    now = datetime.now(timezone.utc)

    def age_seconds(run: dict[str, Any]) -> float:
        try:
            created = datetime.fromisoformat(
                str(run.get("created_at") or "").replace("Z", "+00:00")
            )
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return max(0.0, (now - created).total_seconds())
        except (TypeError, ValueError):
            return 10 * 60 + 1

    cancelled: list[int] = []

    def cancel_run(run: dict[str, Any]) -> None:
        run_id = run.get("id")
        if not run_id:
            return
        cancel_url = f"{API}/repos/{repository}/actions/runs/{run_id}"
        normal = requests.post(
            f"{cancel_url}/cancel", headers=_headers(token), timeout=25,
        )
        if normal.status_code not in (202, 204, 409, 404):
            raise RuntimeError(
                f"Could not cancel Telegram listener run {run_id}: "
                f"HTTP {normal.status_code} {normal.text[:300]}"
            )
        force_status = "not-needed"
        if normal.status_code != 404:
            # Long-poll jobs can remain stuck after SIGINT/SIGTERM. Force-cancel
            # only stale/duplicate runs; the retained current listener is untouched.
            forced = requests.post(
                f"{cancel_url}/force-cancel", headers=_headers(token), timeout=25,
            )
            force_status = str(forced.status_code)
            if forced.status_code not in (202, 204, 409, 404):
                raise RuntimeError(
                    f"Could not force-cancel Telegram listener run {run_id}: "
                    f"HTTP {forced.status_code} {forced.text[:300]}"
                )
        print(
            f"Telegram listener cleanup: run {run_id} normal_cancel="
            f"{normal.status_code} force_cancel={force_status}",
            flush=True,
        )
        cancelled.append(int(run_id))

    current_active = [run for run in active_listener_runs if same_version(run)]
    stale_active = [run for run in active_listener_runs if not same_version(run)]
    for run in stale_active:
        cancel_run(run)

    if current_active:
        keep = max(current_active, key=lambda run: run.get("created_at") or "")
        for run in current_active:
            if run.get("id") != keep.get("id"):
                cancel_run(run)
        # A queued successor would start a second poller when the kept listener
        # exits; this listener already dispatches its own successor.
        for run in pending_listener_runs + preparing_listener_runs:
            cancel_run(run)
        suffix = f"; cancelled duplicate/stale listener runs {cancelled}" if cancelled else ""
        return (
            f"telegram-listener: one current-main poller is active in run "
            f"#{keep.get('run_number')}; duplicate pollers removed{suffix}"
        )

    current_pending = [run for run in pending_listener_runs if same_version(run)]
    stale_pending = [run for run in pending_listener_runs if not same_version(run)]
    for run in stale_pending:
        cancel_run(run)
    for run in preparing_listener_runs:
        if not same_version(run) or age_seconds(run) >= 10 * 60:
            cancel_run(run)

    recent_pending = [run for run in current_pending if age_seconds(run) < 10 * 60]
    if recent_pending:
        keep = max(recent_pending, key=lambda run: run.get("created_at") or "")
        for run in current_pending:
            if run.get("id") != keep.get("id"):
                cancel_run(run)
        suffix = f"; cancelled duplicate/stale listener runs {cancelled}" if cancelled else ""
        return (
            f"telegram-listener: current job is queued in run #{keep.get('run_number')}; "
            f"waiting for GitHub concurrency slot ({int(age_seconds(keep))}s){suffix}"
        )

    for run in current_pending:
        cancel_run(run)

    recent_preparing = [
        run for run in preparing_listener_runs
        if same_version(run) and age_seconds(run) < 10 * 60
    ]
    if recent_preparing:
        newest = max(recent_preparing, key=lambda run: run.get("created_at") or "")
        suffix = f"; cancelled duplicate/stale listener runs {cancelled}" if cancelled else ""
        return (
            f"telegram-listener: workflow #{newest.get('run_number')} is preparing "
            f"the listener job after tests{suffix}"
        )

    dispatch = requests.post(
        f"{API}/repos/{repository}/actions/workflows/{workflow}/dispatches",
        headers=_headers(token), json={"ref": "main"}, timeout=25,
    )
    if dispatch.status_code not in (201, 204):
        raise RuntimeError(
            f"Could not recover Telegram listener: "
            f"HTTP {dispatch.status_code} {dispatch.text[:400]}"
        )
    suffix = f"; cancelled duplicate/stale listener runs {cancelled}" if cancelled else ""
    return "telegram-listener: no current poller active; dispatched recovery run" + suffix


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repository:
        raise RuntimeError("GITHUB_TOKEN and GITHUB_REPOSITORY are required.")
    current_sha = _main_sha(repository, token)
    results = []
    for workflow in WORKFLOWS:
        try:
            results.append(ensure_engine_workflow(repository, token, workflow, current_sha))
        except Exception as exc:
            results.append(f"{workflow}: supervisor error {type(exc).__name__}: {exc}")
    try:
        results.append(ensure_telegram_listener(repository, token, current_sha))
    except Exception as exc:
        results.append(f"telegram-listener supervisor error {type(exc).__name__}: {exc}")
    for line in results:
        print(line, flush=True)
    return 0 if all("supervisor error" not in line for line in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
