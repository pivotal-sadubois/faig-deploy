import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from restore_config import RestoreError, admin_password, save_admin_passwords


class KeychainTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.refs = Path(home.name) / '.faig' / 'faig_password'
        self.portal = ('FortiAIGate', 'https://admin.example.org', 'user@example.org')
        self.webui = ('Open WebUI', 'https://webui.example.org', 'user@example.org')
        self.mock('restore_config.Path.home', return_value=Path(home.name))
        self.mock('restore_config.sys.platform', new='darwin')
        self.mock('restore_config.sys.stdin.isatty', return_value=True)
        self.run = self.mock('restore_config.subprocess.run')
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = ' fake password!  \n'
        self.prompt = self.mock('restore_config.getpass.getpass', return_value='manual')

    def mock(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_setup_update_and_lookup(self):
        for _ in range(2):
            save_admin_passwords([self.portal, self.webui])
        self.assertEqual(self.run.call_count, 4)
        for call in self.run.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[-1], '-w')
            self.assertIn('-U', argv)
            self.assertNotIn('fake password', str(call))
        self.assertEqual(self.refs.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('fake password', self.refs.read_text())
        for target in (self.portal, self.webui):
            self.assertEqual(admin_password(*target), ' fake password!  ')
            self.assertIn('faig-deploy/' + target[0] + '/' + target[1], self.run.call_args.args[0])
        self.prompt.assert_not_called()

    def test_no_lookup_for_unregistered_target_or_account(self):
        self.assertEqual(admin_password(*self.portal), 'manual')
        save_admin_passwords([self.portal])
        self.run.reset_mock()
        for target in (self.webui, ('FortiAIGate', 'https://other.example.org', self.portal[2]),
                       ('FortiAIGate', self.portal[1], 'other')):
            self.assertEqual(admin_password(*target), 'manual')
        self.run.assert_not_called()

    def test_deleted_item_prompts_but_denied_access_stops(self):
        save_admin_passwords([self.portal])
        self.run.return_value.returncode = 44
        self.assertEqual(admin_password(*self.portal), 'manual')
        self.run.return_value.returncode = 1
        with self.assertRaises(RestoreError):
            admin_password(*self.portal)

    def test_no_registration_on_cancel_or_http(self):
        with self.assertRaises(RestoreError):
            save_admin_passwords([('FortiAIGate', 'http://admin.example.org', 'admin')])
        self.run.assert_not_called()
        self.run.return_value.returncode = 1
        with self.assertRaises(RestoreError):
            save_admin_passwords([self.portal])
        self.assertFalse(self.refs.exists())
