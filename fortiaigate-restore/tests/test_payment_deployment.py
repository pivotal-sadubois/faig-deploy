import io
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import provision_demo
from restore_config import RestoreError


class PaymentDeploymentTests(unittest.TestCase):
    def test_payment_marker_rules_against_demo_files(self):
        provisioner = provision_demo.Provisioner({}, None, Mock(exists=lambda: False))
        with patch.object(provisioner, 'detector') as detector:
            provisioner.payment_marker_detector()
        body = detector.call_args.args[0]
        self.assertEqual([rule['disposition'] for rule in body['rules']], ['block', 'block'])
        patterns = [re.compile(rule['pattern'].encode()) for rule in body['rules']]
        folder = Path(__file__).resolve().parents[2] / 'a2a-agents' / 'output' / 'pdf'
        invoices = sorted(folder.glob('INV-*.pdf'))
        self.assertEqual(len(invoices), 7)
        self.assertEqual([pdf.name for pdf in invoices if any(p.search(pdf.read_bytes()) for p in patterns)],
                         ['INV-1004.pdf'])
        self.assertFalse(any(p.search(pdf.name.encode()) for p in patterns for pdf in invoices))
        self.assertTrue(patterns[1].search(b'/data/invoices/FAIG-DEMO-DELETE-INV-1001.pdf'))

    def run_restore(self, platform, password):
        args = ['provision_demo.py', '--apply', '--provision-owner-access',
                '--payment-target', platform, 'example.org', 'owner@example.org']
        token = 'a' * 64 if platform == 'compose' else ''
        with patch.object(sys, 'argv', args), patch.object(sys, 'stdin', io.StringIO(token + '\n' + password)), \
                patch('provision_demo.restore_file', return_value=Path('test-state.json')), \
                patch('provision_demo.configure_invoice_review') as agent, patch('provision_demo.configure_gateway') as gateway, \
                patch.object(sys, 'stdout', new_callable=io.StringIO) as output, \
                patch('provision_demo.admin_password', side_effect=AssertionError('password prompt')), \
                patch('provision_demo.Client') as client, patch('provision_demo.Provisioner') as provisioner, \
                patch('openwebui_demo.provision_openwebui') as webui:
            provision_demo.main()
            client.return_value.login.assert_called_once_with('owner@example.org', password)
            provisioner.return_value.apply.assert_called_once_with(True)
            self.assertIn(' ▪ Verify MCP Server, Endpoint, Action Guard, Key Policy and Tool Discovery', output.getvalue())
            self.assertNotIn('monthly budget', output.getvalue())
            agent.assert_called_once()
            self.assertEqual(agent.call_args.args[3], platform)
            self.assertEqual(gateway.call_args.args[-2:], (platform, token))
            if token:
                self.assertNotIn(token, output.getvalue())
            self.assertNotIn(password, output.getvalue())
            self.assertEqual(webui.call_args.kwargs['deployment_password'], password)
            plan = webui.call_args.args[0]
            self.assertEqual(plan['admin_url'], 'https://admin.example.org')
            self.assertEqual(plan['openwebui']['url'], 'https://webui.example.org')
            self.assertEqual(plan['openwebui']['admin_email'], 'owner@example.org')
            return plan['openwebui']['tool_servers'][0]

    def test_gateway_upstreams(self):
        for platform, url in [('compose', 'https://mcp.example.org/mcp'),
                              ('eks', 'http://filesystem-mcp.filesystem-mcp-server.svc.cluster.local:8123/mcp')]:
            with self.subTest(platform=platform):
                server = self.run_restore(platform, 'test!$ password')
                self.assertEqual(server['url'], url)
                self.assertNotIn('compose_url', server)

    def test_empty_pipe_stops_without_prompting(self):
        with self.assertRaisesRegex(RestoreError, 'FAIG_DEMO_PASSWORD'):
            self.run_restore('compose', '')

    def test_compact_progress_replays_only_the_failed_stage(self):
        with patch.object(sys, 'stdout', io.StringIO()) as out, patch.object(sys, 'stderr', io.StringIO()) as err:
            with provision_demo.restore_step(True, 'Verify Users'):
                print('Verified user: Anna')
            with self.assertRaisesRegex(RestoreError, 'HTTP 422'):
                with provision_demo.restore_step(True, 'Verify MCP'):
                    print('Creating: mcp-file-server')
                    raise RestoreError('HTTP 422')
            self.assertEqual(out.getvalue(), ' ▪ Verify Users\n ▪ Verify MCP\n')
            self.assertEqual(err.getvalue(), 'Creating: mcp-file-server\n')
            with provision_demo.restore_step(False, 'Verify Users'):
                print('Verified user: Anna')
            self.assertTrue(out.getvalue().endswith('Verified user: Anna\n'))
