from pathlib import Path
import shutil
import subprocess
import unittest
from test_external_flat_install import PinnedInstallerTests


class FeedbackBrowserTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'),'Node.js unavailable')
    def test_button_errors_are_visible_next_to_clicked_action(self):
        result=subprocess.run(['node','tests/recovery_feedback_check.cjs'],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
    def test_prominent_status_is_before_buttons_and_asset_version_changes(self):
        html=Path('static/recovery.html').read_text()
        self.assertLess(html.index('id="message"'),html.index('id="inspect"'))
        self.assertIn('recovery.js?v=20261202-4',html)


class FeedbackInstallerTests(PinnedInstallerTests):
    INSTALLER_PATH='deploy/install_recovery_feedback.py'
