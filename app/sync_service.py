from __future__ import annotations

import json
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from app.api_client import AttendanceApiClient
from app.utils.config import AppConfig
from app.utils.enroll_embeddings import collect_embeddings, write_json_atomically
from app.utils.logging_utils import setup_logger


def _safe_name(value: str) -> str:
    cleaned = "".join(ch for ch in value if ch.isalnum() or ch in {"_", "-", " "}).strip()
    return "_".join(cleaned.split()) or "employee"


def _read_json(path: Path):
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


_sync_lock = threading.Lock()


class EnrollmentSyncService:
    def __init__(self, config: AppConfig, app_dir: Path) -> None:
        self.config = config
        self.app_dir = app_dir
        self.logger = setup_logger(
            name="enrollment_sync",
            log_dir=str(self.app_dir / self.config.logging.log_dir),
            level=self.config.logging.level,
        )
        self.api_client = AttendanceApiClient(config=self.config.api, logger=self.logger)
        self.dataset_dir = self.app_dir / self.config.api.enrollment_dataset_dir
        self.output_file = self.app_dir / "employees.json"
        self.state_file = self.app_dir / ".enrollment-sync.json"

    def run_once(self) -> bool:
        with _sync_lock:
            payload = self.api_client.fetch_enrollment_sync_data()
            if not isinstance(payload, dict) or not isinstance(payload.get("employees"), list):
                return False
            self._apply_enrollments(payload["employees"])
            return True

    def _apply_enrollments(self, employees: list[dict]) -> None:
        state = _read_json(self.state_file)
        if not isinstance(state, dict):
            state = {}
        previous = state.get("enrollments", {})
        pending = state.get("reports", {})
        records = _read_json(self.output_file)
        output_mtime = self.output_file.stat().st_mtime_ns if isinstance(records, list) else None
        existing = {str(item["employee_id"]): item for item in records} if output_mtime is not None else {}
        enrollments = {}
        reports = {}
        regenerate = {}
        wanted_folders = set()
        self.dataset_dir.mkdir(parents=True, exist_ok=True)

        for employee in employees:
            if not employee.get("images"):
                continue
            employee_id = str(int(employee["employee_id"]))
            folder_name = f"{employee_id}_{_safe_name(str(employee.get('name') or 'employee'))}"
            wanted_folders.add(folder_name)
            old = previous.get(employee_id)
            if old:
                wanted_folders.add(old["folder"])
            folder = self.dataset_dir / folder_name
            images = {}
            for image in employee["images"]:
                suffix = Path(image.get("original_name") or "").suffix
                if not suffix[1:].isascii() or not suffix[1:].isalnum():
                    suffix = ".jpg"
                images[f"{int(image['image_id'])}{suffix}"] = image
            version = {
                "folder": folder_name,
                "images": {
                    name: [image.get("image_path") or urlsplit(image.get("url") or "").path, image.get("created_at")]
                    for name, image in images.items()
                },
            }
            complete, files_changed = self._sync_employee_images(folder, images, version, old)
            if not complete:
                enrollments[employee_id] = old
                continue

            enrollments[employee_id] = version
            images_newer = output_mtime is None or any((folder / name).stat().st_mtime_ns > output_mtime for name in images)
            manual_retry = employee.get("enrollment_status") == "pending" and employee_id not in pending
            # An existing scanner can adopt unchanged pre-upgrade files and embeddings.
            legacy_match = not state and employee_id in existing and existing[employee_id]["name"] == folder_name.split("_", 1)[1]
            if files_changed or images_newer or manual_retry or (version != old and not legacy_match):
                regenerate[employee_id] = folder
            elif employee_id in pending:
                reports[employee_id] = pending[employee_id]

        updated = {employee_id: record for employee_id, record in existing.items() if employee_id in enrollments}
        if regenerate:
            generated = {str(item["employee_id"]): item for item in collect_embeddings(regenerate.values(), self.config, self.app_dir, self.logger)}
            now = datetime.now(timezone.utc).isoformat()
            for employee_id in regenerate:
                record = generated.get(employee_id)
                if record:
                    updated[employee_id] = record
                else:
                    updated.pop(employee_id, None)
                reports[employee_id] = {
                    "employee_id": int(employee_id),
                    "status": "enrolled" if record else "failed",
                    "embeddings_count": len(record["embeddings"]) if record else 0,
                    "error_message": None if record else "No embeddings generated from synced enrollment images",
                    "last_enrolled_at": now if record else None,
                }

        if output_mtime is None or regenerate or updated != existing:
            write_json_atomically(self.output_file, sorted(updated.values(), key=lambda item: int(item["employee_id"])))
        new_state = {"enrollments": enrollments, "reports": reports}
        if new_state != state:
            write_json_atomically(self.state_file, new_state)
        if reports and self.api_client.report_enrollment_sync_status(list(reports.values())):
            write_json_atomically(self.state_file, {"enrollments": enrollments, "reports": {}})

        self._prune_folders(wanted_folders)
        if regenerate or updated != existing:
            self.logger.info("enrollment_sync_completed regenerated=%s enrolled=%s", len(regenerate), len(updated))

    def run_forever(self, should_stop: threading.Event) -> None:
        self.logger.info(
            "enrollment_sync_started interval_seconds=%s dataset_dir=%s",
            self.config.api.sync_poll_interval_seconds,
            self.dataset_dir,
        )

        # The parent performs the first sync before it starts these timed checks.
        while not should_stop.wait(self.config.api.sync_poll_interval_seconds):
            try:
                self.run_once()
            except Exception:
                self.logger.exception("enrollment_sync_cycle_failed")

        self.logger.info("enrollment_sync_stopped")

    def _sync_employee_images(self, folder: Path, images: dict, version: dict, old: dict | None) -> tuple[bool, bool]:
        if folder.resolve() != self.dataset_dir.resolve() / folder.name:
            raise ValueError("Enrollment folder points outside the dataset")
        folder.mkdir(parents=True, exist_ok=True)
        previous_images = old["images"] if old and old["folder"] == folder.name else {}
        complete = True
        files_changed = False
        for name, image in images.items():
            destination = folder / name
            old_image = previous_images.get(name)
            if destination.is_file() and destination.stat().st_size and (old_image is None or old_image == version["images"][name]):
                continue
            source_url = image.get("url")
            temporary = folder / f".{name}.{uuid4().hex}.tmp"
            try:
                if source_url and self.api_client.download_file(source_url, temporary) and temporary.stat().st_size:
                    temporary.replace(destination)
                    files_changed = True
                else:
                    complete = False
            finally:
                temporary.unlink(missing_ok=True)

        if complete:
            for file in folder.iterdir():
                if file.is_file() and file.name not in images:
                    file.unlink(missing_ok=True)
                    files_changed = True
        return complete, files_changed

    def _prune_folders(self, wanted_folders: set[str]) -> None:
        root = self.dataset_dir.resolve()
        for folder in root.iterdir():
            employee_id, separator, _ = folder.name.partition("_")
            if not (separator and employee_id.isascii() and employee_id.isdecimal()) or folder.name in wanted_folders:
                continue
            if folder.is_dir() and folder.resolve() == folder:
                shutil.rmtree(folder)
