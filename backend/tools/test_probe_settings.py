"""Regression tests for per-field schedule changes; database access is mocked."""
import unittest
from unittest.mock import MagicMock, patch

from app import settings


class ProbeSettingsUpdateTests(unittest.TestCase):
    def test_only_changed_fields_are_written_even_for_a_different_operator(self):
        baseline = {"pve_sync_minutes": 10, "probe_interval_seconds": 600, "probe_timeout_seconds": 10}
        cases = [({}, {}), ({"pve_sync_minutes": 20}, {"pve_sync_minutes": 20}),
                 ({"probe_interval_seconds": 900}, {"probe_interval_seconds": 900}),
                 ({"probe_timeout_seconds": 15}, {"probe_timeout_seconds": 15}),
                 ({"pve_sync_minutes": 20, "probe_interval_seconds": 900},
                  {"pve_sync_minutes": 20, "probe_interval_seconds": 900})]
        for change, expected in cases:
            with self.subTest(change=change):
                connection = MagicMock()
                cursor = connection.cursor.return_value.__enter__.return_value
                before = {settings.PROBE_KEYS[key]: value for key, value in baseline.items()}
                with (patch.object(settings, "session") as session,
                      patch.object(settings.jobs, "int_settings", return_value=before),
                      patch.object(settings.jobs, "put_settings") as write,
                      patch.object(settings, "_probe_payload", return_value={}),
                      patch.object(settings, "_log_setting") as audit,
                      patch.object(settings, "log")):
                    session.return_value.__enter__.return_value = connection
                    settings.put_probe_settings(settings.ProbeSettingsIn(**(baseline | change)),
                                                {"username": "another-editor"})
                    write.assert_called_once_with(cursor,
                        {settings.PROBE_KEYS[key]: value for key, value in expected.items()}, "another-editor")
                    self.assertEqual(audit.call_count, len(expected))
                    connection.commit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
