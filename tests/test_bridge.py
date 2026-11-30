import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from apple_sync.bridge import AppleCalendarBridge


class BridgeTests(unittest.TestCase):
    def test_status_works_after_the_cached_temp_directory_disappears(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = root / 'Test.app'
        executable = app / 'Contents/MacOS/AlcorCalendarBridge'
        executable.parent.mkdir(parents=True)
        executable.touch()
        session_temp = root / 'session-temp'
        session_temp.mkdir()
        bridge = AppleCalendarBridge(helper_path=app, platform='darwin')
        exchanges = []

        def launch(command, **kwargs):
            request = Path(command[command.index('--stdin') + 1])
            response = Path(command[command.index('--stdout') + 1])
            self.assertEqual(stat.S_IMODE(request.parent.stat().st_mode), 0o700)
            exchanges.append((request.parent, json.loads(request.read_text())['op']))
            response.write_text('{"ok":true,"supported":true,"authorization":"full_access"}')
            return Mock(communicate=Mock(return_value=('', '')), poll=Mock(return_value=0))

        with patch.object(tempfile, 'tempdir', str(session_temp)), patch('apple_sync.bridge.subprocess.Popen', side_effect=launch):
            session_temp.rmdir()
            for op in ('status', 'reminder_status'):
                self.assertEqual(bridge.call(op), {'supported': True, 'authorization': 'full_access'})

        self.assertEqual([op for _, op in exchanges], ['status', 'reminder_status'])
        self.assertTrue(all(not directory.exists() for directory, _ in exchanges))
