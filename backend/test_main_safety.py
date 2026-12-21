import asyncio
import importlib
import io
import json
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import APIRouter, HTTPException
from PIL import Image


# Keep the test isolated from the real MongoDB and application services.
_STUBBED_MODULES = [
    "main",
    "database",
    "clerk_auth",
    "admin_auth",
    "attendance_utils",
    "face_verification",
    "routes",
    "routes.attendance",
    "routes.admin_sessions",
    "routes.courses",
    "routes.schedule",
    "routes.auth",
    "routes.auto_scheduler",
    "scheduler",
]
_PREVIOUS_MODULES = {
    name: sys.modules.get(name) for name in _STUBBED_MODULES
}


def _module(name, **attributes):
    result = ModuleType(name)
    for key, value in attributes.items():
        setattr(result, key, value)
    sys.modules[name] = result
    return result


fake_db = SimpleNamespace(
    admins=MagicMock(),
    users=MagicMock(),
    sessions=MagicMock(),
    attendance=MagicMock(),
    schedules=MagicMock(),
    courses=MagicMock(),
    fs=MagicMock(),
    retry_operation=lambda operation: operation(),
    ping=MagicMock(return_value=True),
)

_module("database", db=fake_db)
_module("clerk_auth", get_current_user_id=MagicMock())
_module("admin_auth", get_admin_session=MagicMock())
_module(
    "attendance_utils",
    count_present_attendance=MagicMock(),
    increment_session_attendee_count=MagicMock(),
    present_attendance_query=MagicMock(),
)
_module("face_verification", get_face_verifier=MagicMock())

routes_package = _module("routes")
routes_package.__path__ = []

for route_name in ("attendance", "admin_sessions", "courses", "schedule", "auth"):
    _module(f"routes.{route_name}", router=APIRouter())

_module(
    "routes.auto_scheduler",
    start_auto_scheduler=MagicMock(),
    auto_start_scheduled_sessions=MagicMock(),
    auto_complete_sessions=MagicMock(),
)

_module(
    "scheduler",
    initialize_scheduler=MagicMock(),
    SessionScheduler=MagicMock(),
)

main = importlib.import_module("main")


class FakeUpload:
    def __init__(self, content, content_type="image/png"):
        self.stream = io.BytesIO(content)
        self.content_type = content_type
        self.closed = False

    async def read(self, size=-1):
        return self.stream.read(size)

    async def close(self):
        self.closed = True


def make_image(image_format="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), "white").save(buffer, format=image_format)
    return buffer.getvalue()


class AdminDeleteSafetyTests(unittest.TestCase):
    def setUp(self):
        fake_db.users.reset_mock()
        fake_db.fs.reset_mock()
        fake_db.users.find_one.return_value = {
            "userId": "user-123",
            "clerkId": "clerk-123",
        }
        fake_db.fs.find.return_value = []

    def make_request(self):
        request = MagicMock()
        request.json = MagicMock(
            return_value=asyncio.sleep(0, result={"userId": "user-123"})
        )
        return request

    def test_clerk_deletion_failure_preserves_vmeet_data(self):
        with patch.object(main, "require_admin"), \
             patch.object(main, "delete_clerk_user", return_value=False) as delete_clerk:

            response = asyncio.run(main.delete_user(self.make_request()))

        self.assertEqual(response.status_code, 502)
        delete_clerk.assert_called_once_with("clerk-123")
        fake_db.users.find_one.assert_called_once_with({"userId": "user-123"})
        fake_db.users.delete_one.assert_not_called()
        fake_db.fs.find.assert_not_called()
        fake_db.fs.delete.assert_not_called()

    def test_successful_clerk_deletion_removes_user_and_face_files(self):
        fake_db.fs.find.return_value = [
            SimpleNamespace(_id="gridfs-id-1"),
            SimpleNamespace(_id="gridfs-id-2"),
        ]

        with patch.object(main, "require_admin"), \
             patch.object(main, "delete_clerk_user", return_value=True) as delete_clerk:

            response = asyncio.run(main.delete_user(self.make_request()))

        self.assertEqual(response.status_code, 200)
        delete_clerk.assert_called_once_with("clerk-123")
        fake_db.users.delete_one.assert_called_once_with(
            {"userId": "user-123"}
        )
        fake_db.fs.find.assert_called_once_with(
            {"filename": "ref_user-123.jpg"}
        )
        self.assertEqual(
            [call.args[0] for call in fake_db.fs.delete.call_args_list],
            ["gridfs-id-1", "gridfs-id-2"],
        )


class ImageUploadSafetyTests(unittest.TestCase):
    def test_oversized_upload_is_rejected_and_closed(self):
        upload = FakeUpload(b"x" * (main.MAX_IMAGE_UPLOAD_BYTES + 1))

        with self.assertRaises(HTTPException) as caught:
            asyncio.run(main.read_bounded_image_upload(upload))

        self.assertEqual(caught.exception.status_code, 413)
        self.assertTrue(upload.closed)

    def test_invalid_image_is_rejected_and_closed(self):
        upload = FakeUpload(b"this is not an image")

        with self.assertRaises(HTTPException) as caught:
            asyncio.run(main.read_bounded_image_upload(upload))

        self.assertEqual(caught.exception.status_code, 400)
        self.assertTrue(upload.closed)

    def test_unsupported_gif_is_rejected_and_closed(self):
        upload = FakeUpload(make_image("GIF"), "image/gif")

        with self.assertRaises(HTTPException) as caught:
            asyncio.run(main.read_bounded_image_upload(upload))

        self.assertEqual(caught.exception.status_code, 400)
        self.assertTrue(upload.closed)

    def test_valid_png_is_accepted_and_closed(self):
        image_bytes = make_image("PNG")
        upload = FakeUpload(image_bytes)

        result = asyncio.run(main.read_bounded_image_upload(upload))

        self.assertEqual(result, image_bytes)
        self.assertTrue(upload.closed)


class ManualEndSessionTests(unittest.TestCase):
    def setUp(self):
        fake_db.sessions.reset_mock()
        fake_db.attendance.reset_mock()
        fake_db.retry_operation = lambda operation: operation()
        fake_db.sessions.find_one.return_value = {
            "sessionId": "session-123",
            "hostId": "lecturer-123",
            "status": "active",
        }
        fake_db.sessions.update_one.return_value = SimpleNamespace(
            modified_count=1
        )
        fake_db.attendance.count_documents.return_value = 3

    def make_request(self):
        request = MagicMock()
        request.json = MagicMock(
            return_value=asyncio.sleep(
                0, result={"sessionId": "session-123"}
            )
        )
        return request

    def response_data(self, response):
        return json.loads(response.body.decode("utf-8"))

    def test_host_can_end_session_and_queue_finalization(self):
        response = asyncio.run(
            main.end_attendance_session(
                self.make_request(), "lecturer-123"
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.response_data(response)["absenceFinalizationStatus"],
            "pending",
        )
        update = fake_db.sessions.update_one.call_args.args[1]["$set"]
        self.assertEqual(update["status"], "completed")
        self.assertFalse(update["isActive"])
        self.assertTrue(update["completionRequestToken"])
        self.assertEqual(update["absenceFinalizationStatus"], "pending")
        fake_db.attendance.count_documents.assert_called_once_with(
            {"sessionId": "session-123"}
        )

    def test_non_host_cannot_end_session(self):
        with self.assertRaises(HTTPException) as caught:
            asyncio.run(
                main.end_attendance_session(
                    self.make_request(), "another-lecturer"
                )
            )

        self.assertEqual(caught.exception.status_code, 403)
        fake_db.sessions.update_one.assert_not_called()

    def test_competing_completion_request_returns_conflict(self):
        fake_db.sessions.update_one.return_value = SimpleNamespace(
            modified_count=0
        )
        fake_db.sessions.find_one.return_value = {
            "sessionId": "session-123",
            "hostId": "lecturer-123",
            "status": "completed",
            "completionRequestToken": "another-request-token",
        }

        response = asyncio.run(
            main.end_attendance_session(
                self.make_request(), "lecturer-123"
            )
        )

        self.assertEqual(response.status_code, 409)
        fake_db.attendance.count_documents.assert_not_called()

    def test_retry_recognizes_its_own_successful_completion(self):
        def simulate_lost_update_response(query, update):
            # Simulate MongoDB applying the update, but the caller receiving
            # a result that indicates no modification on the retry.
            completed = dict(fake_db.sessions.find_one.return_value)
            completed.update(update["$set"])
            fake_db.sessions.find_one.return_value = completed
            return SimpleNamespace(modified_count=0)

        fake_db.sessions.update_one.side_effect = simulate_lost_update_response

        response = asyncio.run(
            main.end_attendance_session(
                self.make_request(), "lecturer-123"
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.response_data(response)["absenceFinalizationStatus"],
            "pending",
        )
        self.assertEqual(fake_db.sessions.update_one.call_count, 1)
        fake_db.attendance.count_documents.assert_called_once_with(
            {"sessionId": "session-123"}
        )


def tearDownModule():
    # Restore the interpreter's module table so other tests cannot inherit
    # the fake application dependencies.
    for name in reversed(_STUBBED_MODULES):
        sys.modules.pop(name, None)
    for name, previous in _PREVIOUS_MODULES.items():
        if previous is not None:
            sys.modules[name] = previous


if __name__ == "__main__":
    unittest.main(verbosity=2)
