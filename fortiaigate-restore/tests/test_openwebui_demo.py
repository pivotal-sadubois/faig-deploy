import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openwebui_demo import configure_tool_servers, merge_tool_servers, personal_connection, provision_openwebui, verify_public_tool_servers
from restore_config import RestoreError
from openwebui_demo import resolve_tool_servers


class PersonalConnectionTests(unittest.TestCase):
    def test_mcp_route_follows_live_deployment_without_mutating_plan(self):
        server = dict(self.integration(), compose_url='http://filesystem-mcp:8123/mcp')
        config = {'url': 'https://webui.demo.example.org', 'tool_servers': [server]}
        original = copy.deepcopy(config)
        with tempfile.TemporaryDirectory() as folder, patch('openwebui_demo.Path.home', return_value=Path(folder)), patch('openwebui_demo.socket.getaddrinfo') as dns:
            state = Path(folder) / '.faig/aws-compose/123456789012/demo.example.org/terraform.tfstate'
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps({'outputs': {'ip': {'value': '192.0.2.1'}}}))
            dns.return_value = [(2, 1, 6, '', ('192.0.2.1', 443))]
            self.assertEqual(resolve_tool_servers(config), [dict(self.integration(), url=server['compose_url'])])
            dns.return_value.append((2, 1, 6, '', ('192.0.2.2', 443)))
            with self.assertRaisesRegex(RestoreError, 'Ambiguous'):
                resolve_tool_servers(config)
            dns.return_value = dns.return_value[1:]
            self.assertEqual(resolve_tool_servers(config), [self.integration()])
            state.write_text('{"outputs": {}}')
            self.assertEqual(resolve_tool_servers(config), [self.integration()])
        self.assertEqual(config, original)

    def integration(self):
        return {'type': 'mcp', 'url': 'http://filesystem-mcp.test:8123/mcp', 'key': '',
                'info': {'id': 'mcp-file-server', 'name': 'MCP File Server'},
                'config': {'enable': True, 'access_grants': [
                    {'principal_type': 'user', 'principal_id': '*', 'permission': 'read'}]}}

    def test_integration_merge_preserves_other_servers_uuid_and_extra_fields(self):
        desired = self.integration()
        existing = {**copy.deepcopy(desired), 'id': 'stable-uuid', 'headers': {'X-Custom': 'keep'},
                    'config': {**desired['config'], 'custom_timeout': 20}}
        other = {'info': {'id': 'other'}, 'url': 'http://other.test'}
        current = [other, existing]
        snapshot = copy.deepcopy(current)
        merged = merge_tool_servers(current, [desired])
        self.assertEqual(merged, current)
        self.assertEqual(current, snapshot)
        self.assertEqual(merged[1]['id'], 'stable-uuid')
        self.assertEqual(merged[1]['config']['custom_timeout'], 20)
        self.assertEqual(len(merge_tool_servers(merged, [desired])), 2)
        with self.assertRaises(RestoreError):
            merge_tool_servers([desired, desired], [desired])

    def test_integration_creation_and_resume_do_not_duplicate_or_write_on_check(self):
        desired = self.integration()
        self_test = self

        class Client:
            def __init__(self):
                self.servers, self.writes = [], 0

            def call(self, method, path, body=None):
                self_test.assertEqual(path, '/api/v1/configs/tool_servers')
                if method == 'POST':
                    self.servers = body['TOOL_SERVER_CONNECTIONS']
                    self.writes += 1
                return {'TOOL_SERVER_CONNECTIONS': self.servers}

        client = Client()
        configure_tool_servers(client, [desired], False)
        self.assertEqual(client.writes, 0)
        configure_tool_servers(client, [desired], True)
        configure_tool_servers(client, [desired], True)
        self.assertEqual(client.writes, 1)
        self.assertEqual(len(client.servers), 1)

    def test_public_integration_verification_only_discovers_tools(self):
        paths = []
        self_test = self

        class Client:
            def call(self, method, path, body=None):
                self_test.assertEqual(method, 'GET')
                paths.append(path)
                if path == '/api/v1/tools/':
                    return [{'id': 'server:mcp:mcp-file-server'}]
                return {'specs': [{'name': 'read_file'}]}

        verify_public_tool_servers(Client(), [self.integration()])
        self.assertEqual(paths, ['/api/v1/tools/', '/api/v1/tools/id/server:mcp:mcp-file-server/specs'])

    def test_merge_preserves_other_settings_and_does_not_duplicate_connection(self):
        original = {'ui': {'theme': 'dark', 'directConnections': {
            'OPENAI_API_BASE_URLS': ['https://other.test/v1'], 'OPENAI_API_KEYS': ['other-key'],
            'OPENAI_API_CONFIGS': {'0': {'prefix_id': 'keep-me'}}}}}
        snapshot = copy.deepcopy(original)
        merged = personal_connection(original, 'https://gateway.test/v1', 'anna-key', 'Finance')
        self.assertEqual(original, snapshot)
        self.assertEqual(merged['ui']['theme'], 'dark')
        connection = merged['ui']['directConnections']
        self.assertEqual(connection['OPENAI_API_KEYS'], ['other-key', 'anna-key'])
        self.assertEqual(connection['OPENAI_API_CONFIGS']['0'], {'prefix_id': 'keep-me'})
        again = personal_connection(merged, 'https://gateway.test/v1/', 'rotated-key', 'Finance')
        self.assertEqual(len(again['ui']['directConnections']['OPENAI_API_BASE_URLS']), 2)
        self.assertEqual(again['ui']['directConnections']['OPENAI_API_KEYS'][1], 'rotated-key')

    def test_ambiguous_personal_connection_is_refused(self):
        with self.assertRaises(RestoreError):
            personal_connection({'ui': {'directConnections': {
                'OPENAI_API_BASE_URLS': ['https://gateway.test', 'https://gateway.test/']}}},
                'https://gateway.test', 'key', 'Finance')

    def test_separate_user_sessions_and_keys_are_idempotent_and_preserve_admin_config(self):
        plan = {'admin_url': 'https://gateway.test', 'openwebui': {
            'enabled': True, 'url': 'https://webui.test',
            'users': ['anna@fortidemo.ch', 'ben@fortidemo.ch', 'clara@fortidemo.ch']},
            'workspaces': [{'name': name, 'user': email, 'virtual_key': name.lower()}
                           for name, email in [('Finance', 'anna@fortidemo.ch'),
                                               ('Engineering', 'ben@fortidemo.ch'),
                                               ('Marketing', 'clara@fortidemo.ch')]],
            'users': [{'name': n, 'email': e} for n, e in [('Anna', 'anna@fortidemo.ch'),
                       ('Ben', 'ben@fortidemo.ch'), ('Clara', 'clara@fortidemo.ch')]]}
        state = {'openwebui': {'initial_password': 'test-password'}, 'virtual_keys': {
            n: {'secretKey': n + '-secret'} for n in ['finance', 'engineering', 'marketing']}}
        accounts, settings, writes = {}, {}, []
        config = {'ENABLE_DIRECT_CONNECTIONS': False, 'ENABLE_BASE_MODELS_CACHE': True,
                  'ENABLE_DIRECT_INTEGRATIONS': False}
        self_test = self

        class Client:
            def __init__(self, base):
                self.email = None

            def signin(self, email, password, role):
                self.email = email
                return {'id': email, 'role': role, 'email': email}

            def call(self, method, path, body=None):
                if path == '/api/version':
                    return {'version': '0.13.3'}
                if path.startswith('/api/v1/users/?page='):
                    return {'users': list(accounts.values()), 'total': len(accounts)}
                if path == '/api/v1/configs/connections':
                    if method == 'POST':
                        config.update(body)
                    return dict(config)
                if path == '/api/v1/auths/add':
                    self_test.assertEqual(body['role'], 'user')
                    accounts[body['email']] = {'id': body['email'], **body}
                    return accounts[body['email']]
                if path == '/api/v1/users/user/settings?raw=true':
                    return copy.deepcopy(settings.get(self.email, {'ui': {'theme': 'dark'}}))
                if path == '/api/v1/users/user/settings/update':
                    self_test.assertNotEqual(self.email, 'admin@example.org')
                    settings.setdefault(self.email, {'ui': {'theme': 'dark'}})['ui'].update(copy.deepcopy(body['ui']))
                    writes.append(self.email)
                    return body
                self_test.fail('Unexpected endpoint: ' + path)

        with patch('openwebui_demo.admin_password', return_value='admin-test-password'), \
             patch('openwebui_demo.check_cors', return_value=(True, 'CORS allowed')):
            for _ in range(2):
                provision_openwebui(plan, state, lambda: None, True, Client)
        self.assertEqual(len(accounts), 3)
        self.assertEqual(len(writes), 3)
        self.assertTrue(config['ENABLE_BASE_MODELS_CACHE'])
        self.assertFalse(config['ENABLE_DIRECT_INTEGRATIONS'])
        self.assertTrue(config['ENABLE_DIRECT_CONNECTIONS'])
        for ws in plan['workspaces']:
            direct = settings[ws['user']]['ui']['directConnections']
            self.assertEqual(direct['OPENAI_API_KEYS'], [ws['virtual_key'] + '-secret'])
            self.assertEqual(settings[ws['user']]['ui']['theme'], 'dark')
        with patch('openwebui_demo.admin_password', return_value='admin-test-password'), \
             patch('openwebui_demo.check_cors', return_value=(False, 'CORS preflight HTTP 405')):
            with self.assertRaisesRegex(RestoreError, 'Users and personal connections saved'):
                provision_openwebui(plan, state, lambda: None, True, Client)
        self.assertEqual(state['openwebui']['status'], 'configured_cors_pending')
        self.assertEqual(len(accounts), 3)
        self.assertEqual(len(writes), 3)


if __name__ == '__main__':
    unittest.main()
