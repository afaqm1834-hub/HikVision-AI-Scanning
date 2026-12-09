import json
import logging
import shutil
import unittest
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from app.sync_service import EnrollmentSyncService
from app.utils.enroll_embeddings import write_json_atomically
from app.utils.logging_utils import DailyLogFileHandler


@contextmanager
def working_directory():
    root = Path(__file__).resolve().parent / "__pycache__"
    folder = root / f"enrollment-test-{uuid4().hex}"
    folder.mkdir(parents=True)
    try:
        yield folder
    finally:
        if folder.resolve().parent == root.resolve():
            shutil.rmtree(folder)


def employee(employee_id, *photo_ids, status="enrolled"):
    return {
        "employee_id": employee_id, "name": f"Sample {employee_id}", "enrollment_status": status,
        "images": [{"image_id": photo, "image_path": f"sample/{photo}.jpg", "url": f"https://example.invalid/{photo}.jpg"} for photo in photo_ids],
    }


def sample_records(folders, *_):
    records = []
    for folder in folders:
        employee_id, name = folder.name.split("_", 1)
        records.append({"employee_id": int(employee_id), "name": name, "embeddings": [[1]] * len(list(folder.glob("*.jpg")))})
    return records


class EnrollmentSyncTests(unittest.TestCase):
    def setUp(self):
        self.app_dir = self.enterContext(working_directory())
        self.config = SimpleNamespace(api=SimpleNamespace(enrollment_dataset_dir="dataset"), logging=SimpleNamespace(log_dir="logs", level="INFO"))
        api = patch("app.sync_service.AttendanceApiClient", return_value=Mock())
        log = patch("app.sync_service.setup_logger", return_value=Mock())
        generate = patch("app.sync_service.collect_embeddings", side_effect=sample_records)
        self.api = api.start().return_value
        log.start()
        self.generate = generate.start()
        self.addCleanup(api.stop)
        self.addCleanup(log.stop)
        self.addCleanup(generate.stop)
        self.service = EnrollmentSyncService(self.config, self.app_dir)
        self.api.download_file.side_effect = lambda url, target: bool(target.write_bytes(b"sample image"))
        self.api.report_enrollment_sync_status.return_value = True

    def sync(self, *employees):
        self.api.fetch_enrollment_sync_data.return_value = {"employees": list(employees)}
        self.assertTrue(self.service.run_once())

    def test_unchanged_polls_and_restarts_skip_generation_and_new_photos_only_rebuild_one_employee(self):
        self.sync(employee(1, 10), employee(2, 20))
        output_mtime = self.service.output_file.stat().st_mtime_ns
        self.service = EnrollmentSyncService(self.config, self.app_dir)
        self.sync({**employee(2, 20), "last_enrolled_at": "different report time"}, employee(1, 10))
        self.assertEqual(self.generate.call_count, 1)
        self.assertEqual(self.api.report_enrollment_sync_status.call_count, 1)
        self.assertEqual(self.service.output_file.stat().st_mtime_ns, output_mtime)

        self.sync(employee(1, 10, 11), employee(2, 20))
        self.assertEqual([folder.name for folder in self.generate.call_args.args[0]], ["1_Sample_1"])
        self.sync(employee(1, 10, 11))
        self.assertEqual(self.generate.call_count, 2)
        self.assertEqual([item["employee_id"] for item in json.loads(self.service.output_file.read_text())], [1])
        self.assertFalse((self.service.dataset_dir / "2_Sample_2").exists())

    def test_missing_photo_retries_without_overwriting_previous_and_failed_report_retries_without_rebuilding(self):
        self.sync(employee(1, 10))
        self.api.download_file.side_effect = None
        self.api.download_file.return_value = False
        self.sync(employee(1, 10, 11, status="pending"))
        self.assertEqual(self.generate.call_count, 1)
        self.assertEqual(len(json.loads(self.service.output_file.read_text())[0]["embeddings"]), 1)

        self.api.download_file.side_effect = lambda url, target: bool(target.write_bytes(b"sample image"))
        self.api.report_enrollment_sync_status.return_value = False
        self.sync(employee(1, 10, 11, status="pending"))
        self.service = EnrollmentSyncService(self.config, self.app_dir)
        self.api.report_enrollment_sync_status.return_value = True
        self.sync(employee(1, 10, 11, status="pending"))
        self.assertEqual(self.generate.call_count, 2)
        self.assertEqual(self.api.report_enrollment_sync_status.call_count, 3)

    def test_existing_scanner_adopts_previously_generated_unchanged_files(self):
        folder = self.service.dataset_dir / "1_Sample_1"
        folder.mkdir(parents=True)
        (folder / "10.jpg").write_bytes(b"sample image")
        write_json_atomically(self.service.output_file, sample_records([folder]))
        self.sync(employee(1, 10))
        self.generate.assert_not_called()
        self.api.download_file.assert_not_called()
        self.sync(employee(1, 10, status="pending"))
        self.generate.assert_called_once()

    def test_invalid_response_does_not_remove_embeddings(self):
        self.sync(employee(1, 10))
        self.api.fetch_enrollment_sync_data.return_value = {"message": "unavailable"}
        self.assertFalse(self.service.run_once())
        self.assertEqual(len(json.loads(self.service.output_file.read_text())), 1)


class DailyLogTests(unittest.TestCase):
    def test_rollover_leaves_the_previous_file_open_for_another_writer(self):
        with working_directory() as path:
            today = date.today()
            tomorrow = today + timedelta(days=1)
            with (path / f"enroll.{today}.log").open("a", encoding="utf-8") as other_writer:
                handler = DailyLogFileHandler(path, "enroll")
                try:
                    for day, message in ((today, "before midnight"), (tomorrow, "after midnight")):
                        record = logging.LogRecord("enroll", logging.INFO, __file__, 1, message, (), None)
                        record.created = datetime.combine(day, time(12)).timestamp()
                        handler.handle(record)
                    other_writer.write("other process\n")
                finally:
                    handler.close()
            self.assertEqual((path / f"enroll.{today}.log").read_text().splitlines(), ["before midnight", "other process"])
            self.assertEqual((path / f"enroll.{tomorrow}.log").read_text().strip(), "after midnight")
