import logging
import unittest
from collections import deque
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from app.api_client import AttendanceApiClient
from app.camera_worker import CameraWorker, TrackState
from app.utils.config import load_config


class CheckInAudioTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(Path(__file__).resolve().parent.parent / "app" / "config.yaml")

    def test_scanner_selects_regular_or_birthday_audio_from_the_punch_result(self):
        worker = CameraWorker.__new__(CameraWorker)
        worker.camera = SimpleNamespace(id="sample")
        worker.logger = Mock()
        worker._face_bbox = Mock(return_value=(0, 0, 1, 1))
        worker._get_or_create_track = Mock()
        worker._attendance_face_base64 = Mock(return_value=None)
        worker._can_emit_event = Mock(return_value=True)
        worker.audio_player = Mock()
        worker.api_client = Mock()
        result = SimpleNamespace(accepted=True, employee_id=7, employee_name="Sample Employee", score=0.9)
        cutoff = self.config.recognition.min_frames
        scenarios = (
            ({"punch_type": "IN", "attendance_created": True, "birthday": False}, True, "success"),
            ({"punch_type": "IN", "attendance_created": True, "birthday": False}, False, None),
            ({"punch_type": "IN", "attendance_created": False, "birthday": False}, True, None),
            ({"punch_type": "OUT", "attendance_created": False, "birthday": False}, True, None),
            ({"punch_type": "OUT", "attendance_created": True, "birthday": False}, True, None),
            ({"punch_type": "IN", "attendance_created": True, "birthday": True}, True, "birthday"),
            ({"punch_type": "IN", "attendance_created": True, "birthday": True}, False, "birthday"),
            ({"punch_type": "OUT", "attendance_created": False, "birthday": True}, True, None),
            ({}, True, None),
            (None, True, None),
        )
        for attendance, regular_enabled, sound in scenarios:
            with self.subTest(attendance=attendance, regular_enabled=regular_enabled):
                worker.config = replace(self.config, audio=replace(self.config.audio, success_sound_enabled=regular_enabled))
                track = TrackState("test", deque([7] * (cutoff - 1), maxlen=cutoff), deque(), 0, (0, 0, 1, 1))
                worker._get_or_create_track.return_value = track
                worker.api_client.send_attendance.return_value = attendance
                worker.audio_player.reset_mock()
                worker._handle_face_result({}, None, result)
                if sound:
                    worker.audio_player.play.assert_called_once_with(sound)
                else:
                    worker.audio_player.play.assert_not_called()
                self.assertEqual(track.emitted_employee_id, None if attendance is None else 7)

    def test_attendance_response_is_parsed_without_retrying_successful_punches(self):
        client = AttendanceApiClient(self.config.api, logging.getLogger(__name__))
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 201
        with patch("app.api_client.request.urlopen", return_value=response) as urlopen:
            response.read.return_value = b'{"attendance_created":true,"birthday":true}'
            self.assertEqual(client.send_attendance(7, "sample"), {"attendance_created": True, "birthday": True})
            response.read.return_value = b""
            self.assertEqual(client.send_attendance(7, "sample"), {})
            self.assertEqual(urlopen.call_count, 2)
