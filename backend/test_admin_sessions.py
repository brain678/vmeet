import importlib
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

fake_database = ModuleType("database")
fake_database.db = SimpleNamespace(
    admins=MagicMock(),
    users=MagicMock(),
    sessions=MagicMock(),
    attendance=MagicMock(),
    schedules=MagicMock(),
)
sys.modules["database"] = fake_database

sys.modules.pop("routes.admin_sessions", None)
admin_sessions = importlib.import_module("routes.admin_sessions")

_require_admin = admin_sessions._require_admin
_session_summary = admin_sessions._session_summary
end_admin_session = admin_sessions.end_admin_session


class AdminSessionTests(unittest.TestCase):
    def setUp(self):
        for collection in vars(fake_database.db).values():
            collection.reset_mock()

    def test_requires_a_valid_admin_bearer_token(self):
        request = SimpleNamespace(headers={"Authorization": "Bearer invalid"})
        with patch.object(admin_sessions, "get_admin_session", return_value=None):
            with self.assertRaises(HTTPException) as error:
                _require_admin(request)
        self.assertEqual(error.exception.status_code, 401)

    def test_session_summary_resolves_host_name_from_user_profile(self):
        session = {"sessionId": "geo-test-2", "hostId": "lecturer-42", "status": "active"}
        fake_database.db.users.find_one.return_value = {"name": "Dr Ada"}
        summary = _session_summary(session)
        self.assertEqual(summary["hostName"], "Dr Ada")
        self.assertEqual(summary["hostId"], "lecturer-42")

    def test_admin_end_sets_completed_and_queues_absence_finalization(self):
        request = SimpleNamespace(headers={"Authorization": "Bearer valid"})
        session = {"sessionId": "geo-test-1", "status": "active", "hostId": "lecturer-1"}
        fake_database.db.sessions.find_one.return_value = session
        fake_database.db.sessions.update_one.return_value = SimpleNamespace(modified_count=1)

        with patch.object(admin_sessions, "_require_admin"), \
             patch.object(admin_sessions, "count_present_attendance", return_value=12):
            response = end_admin_session("geo-test-1", request)

        update = fake_database.db.sessions.update_one.call_args.args[1]["$set"]
        self.assertEqual(update["status"], "completed")
        self.assertEqual(update["attendeeCount"], 12)
        self.assertEqual(update["absenceFinalizationStatus"], "pending")
        self.assertEqual(response["session"]["finalizationStatus"], "pending")
        fake_database.db.attendance.update_many.assert_called_once()

    def test_cannot_end_a_nonactive_session(self):
        request = SimpleNamespace(headers={"Authorization": "Bearer valid"})
        fake_database.db.sessions.find_one.return_value = {"status": "completed"}
        with patch.object(admin_sessions, "_require_admin"):
            with self.assertRaises(HTTPException) as error:
                end_admin_session("session-1", request)
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
