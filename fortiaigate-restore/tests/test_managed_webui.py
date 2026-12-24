import copy
import unittest
from unittest.mock import patch
from managed_webui import merge_connections, configure_models, verify_isolation, expect_denied
from restore_config import RestoreError


def denied(code=403):
    error = RestoreError('denied')
    error.status = code
    return error


class ManagedTests(unittest.TestCase):
    def test_connection_merge_preserves_other_providers_and_separates_same_models(self):
        original = {'ENABLE_OPENAI_API': False, 'OPENAI_API_BASE_URLS': ['https://other/v1'],
                    'OPENAI_API_KEYS': ['existing'], 'OPENAI_API_CONFIGS': {'0': {'prefix_id': 'other'}}}
        tenants = [{'prefix': p, 'key': p + '-secret', 'models': ['smart-chat'], 'workspace': p}
                   for p in ('anna', 'ben')]
        result = merge_connections(original, tenants, 'https://gateway/v1')
        self.assertEqual(original['OPENAI_API_KEYS'], ['existing'])
        self.assertEqual(result['OPENAI_API_BASE_URLS'], ['https://other/v1'] + ['https://gateway/v1'] * 2)
        self.assertEqual(result['OPENAI_API_KEYS'], ['existing', 'anna-secret', 'ben-secret'])
        self.assertEqual(result['OPENAI_API_CONFIGS']['1']['prefix_id'], 'anna')
        self.assertEqual(result['OPENAI_API_CONFIGS']['2']['prefix_id'], 'ben')
        self.assertEqual(result, merge_connections(result, tenants, 'https://gateway/v1'))
        result['OPENAI_API_CONFIGS']['0']['prefix_id'] = 'anna'
        with self.assertRaises(RestoreError):
            merge_connections(result, tenants, 'https://gateway/v1')

    def test_models_receive_only_exact_tenant_read_grants_and_are_idempotent(self):
        from urllib.parse import unquote
        records, writes = {}, []
        class Admin:
            def call(self, method, path, body=None):
                if method == 'GET':
                    identifier = unquote(path.split('id=')[1])
                    if identifier not in records:
                        raise denied(404)
                    return copy.deepcopy(records[identifier])
                records[body['id']] = copy.deepcopy(body)
                writes.append(body['id'])
                return body
        tenants = [{'prefix': n, 'email': n+'@demo', 'id': n+'-id', 'models': ['smart-chat']}
                   for n in ('anna', 'ben')]
        configure_models(Admin(), tenants)
        configure_models(Admin(), tenants)
        self.assertEqual(len(writes), 2)
        tool = 'server:mcp:mcp-file-server'
        records['anna.smart-chat']['meta']['toolIds'] = ['existing']
        tenants[0]['default_tool_ids'] = [tool]
        configure_models(Admin(), tenants)
        configure_models(Admin(), tenants)
        self.assertEqual(writes[2:], ['anna.smart-chat'])
        self.assertEqual(records['anna.smart-chat']['meta']['toolIds'], ['existing', tool])
        self.assertNotIn('toolIds', records['ben.smart-chat']['meta'])
        for n in ('anna', 'ben'):
            self.assertEqual(records[n+'.smart-chat']['access_grants'], [
                {'principal_type': 'user', 'principal_id': n+'-id', 'permission': 'read'}])
            self.assertIsNone(records[n+'.smart-chat']['base_model_id'])
        records['anna.smart-chat']['meta']['description'] = 'manual model'
        with self.assertRaises(RestoreError):
            configure_models(Admin(), tenants)

    def test_visibility_and_direct_requests_must_deny_foreign_models(self):
        class User:
            def __init__(self, name):
                self.name = name
                self.leak = False
                self.bad_status = False
            def call(self, method, path, body=None):
                if path == '/api/models':
                    return {'data': [{'id': self.name+'.smart-chat'}]}
                if self.leak and path == '/openai/chat/completions':
                    return {'choices': []}
                raise denied(500 if self.bad_status else 403)
        tenants = [{'email': n, 'prefix': n, 'models': ['smart-chat'], 'client': User(n)} for n in ('anna', 'ben')]
        verify_isolation(tenants)
        tenants[0]['client'].leak = True
        with self.assertRaisesRegex(RestoreError, 'isolation failed'):
            verify_isolation(tenants)
        tenants[0]['client'].leak = False
        tenants[0]['client'].bad_status = True
        with self.assertRaisesRegex(RestoreError, 'authorization denial'):
            verify_isolation(tenants)

    def test_pending_keys_only_allowed_in_full_read_only_check(self):
        from openwebui_demo import provision_openwebui
        from unittest.mock import Mock
        client = Mock()
        replies = {'/api/version': {'version': '0.14.3'},
                   '/api/v1/users/?page=1': {'users': [], 'total': 0},
                   '/openai/config': {}, '/api/v1/configs/tool_servers': {}}
        client.call.side_effect = lambda method, path: replies[path]
        plan = {'admin_url': 'https://gateway', 'openwebui': {
            'enabled': True, 'connection_mode': 'admin_managed', 'url': 'https://webui',
            'users': ['anna'], 'tool_servers': [{'info': {'id': 'mcp', 'name': 'MCP'}}]},
            'workspaces': [{'user': 'anna', 'virtual_key': 'invoice'}]}
        state = {}
        save = Mock()
        with patch('managed_webui.admin_password', return_value='test'):
            provision_openwebui(plan, state, save, False, lambda base: client, pending_keys={'invoice'})
            client.call.assert_called_with('GET', '/api/v1/configs/tool_servers')
            for apply, pending in [(False, ()), (True, {'invoice'})]:
                with self.assertRaisesRegex(RestoreError, 'virtual key missing'):
                    provision_openwebui(plan, state, save, apply, lambda base: client, pending_keys=pending)
        save.assert_not_called()
        self.assertEqual(state, {})

    def test_full_managed_flow_creates_users_and_resumes_without_duplicate_connections(self):
        from urllib.parse import unquote
        from managed_webui import provision_managed
        accounts, records = {}, {}
        config = {'ENABLE_OPENAI_API': True, 'OPENAI_API_BASE_URLS': [],
                  'OPENAI_API_KEYS': [], 'OPENAI_API_CONFIGS': {}}
        class Client:
            def __init__(self, base):
                self.base, self.email, self.token = base, None, ''
            def signin(self, email, password, role):
                self.email = email
                return {'id': email, 'email': email, 'role': role}
            def call(self, method, path, body=None):
                if path == '/api/version':
                    return {'version': version}
                if path.startswith('/api/v1/users/?'):
                    return {'users': list(accounts.values()), 'total': len(accounts)}
                if path == '/api/v1/auths/add':
                    accounts[body['email']] = {'id': body['email'], **body}
                    return accounts[body['email']]
                if path == '/models':
                    if self.token not in ('anna-secret', 'ben-secret'):
                        raise denied(401)
                    return {'data': [{'id': 'smart-chat'}]}
                if path == '/openai/config':
                    if self.email != 'admin@example.org':
                        raise denied()
                    return copy.deepcopy(config)
                if path == '/openai/config/update':
                    config.update(copy.deepcopy(body))
                    return body
                if path.startswith('/api/v1/models/model?id='):
                    identifier = unquote(path.split('id=')[1])
                    if identifier not in records:
                        raise denied(404)
                    record = records[identifier]
                    if self.email != 'admin@example.org' and self.email != record['access_grants'][0]['principal_id']:
                        raise denied()
                    return copy.deepcopy(record)
                if path in ('/api/v1/models/create', '/api/v1/models/model/update'):
                    records[body['id']] = copy.deepcopy(body)
                    return body
                if path == '/api/models':
                    return {'data': [{'id': k} for k, v in records.items()
                                     if v['access_grants'][0]['principal_id'] == self.email]}
                raise denied()
        plan = {'admin_url': 'https://gateway', 'openwebui': {'url': 'https://webui', 'users': ['anna', 'ben']},
                'workspaces': [{'name': n, 'user': n, 'virtual_key': n, 'models': [], 'model_groups': ['smart-chat']}
                               for n in ('anna', 'ben')], 'users': [{'email': n, 'name': n} for n in ('anna', 'ben')]}
        state = {'openwebui': {'initial_password': 'demo-test'}, 'virtual_keys': {
            n: {'secretKey': n+'-secret'} for n in ('anna', 'ben')}}
        plan['openwebui']['default_tool_ids'] = {'anna': ['server:mcp:mcp-file-server']}
        version = '0.14.4'
        with patch('managed_webui.admin_password') as password:
            with self.assertRaisesRegex(RestoreError, 'Found 0.14.4'):
                provision_managed(plan, state, lambda: None, False, Client)
            password.assert_not_called()
        with patch('managed_webui.admin_password', return_value='admin-test'):
            version = '0.14.3'
            before = copy.deepcopy(state)
            provision_managed(plan, state, lambda: self.fail('unexpected save'), False, Client)
            self.assertEqual(state, before)
            self.assertFalse(accounts or records or config['OPENAI_API_BASE_URLS'])
            del state['openwebui']['initial_password']
            with patch('managed_webui.admin_password', side_effect=AssertionError('admin prompt')), \
                    patch('managed_webui.getpass.getpass', side_effect=AssertionError('tenant prompt')):
                provision_managed(plan, state, lambda: None, True, Client, deployment_password='admin-only')
            self.assertNotIn('admin-only', str(state))
            self.assertNotEqual(accounts['anna']['password'], accounts['ben']['password'])
            for version in ('0.14.3', '0.14.3', '0.13.4', '0.14.0'):
                provision_managed(plan, state, lambda: None, True, Client)
        self.assertEqual(len(accounts), 2)
        self.assertEqual(len(config['OPENAI_API_BASE_URLS']), 2)
        self.assertEqual(len(records), 2)
        self.assertEqual(records['faig-demo-anna.smart-chat']['meta']['toolIds'], ['server:mcp:mcp-file-server'])
        self.assertNotIn('toolIds', records['faig-demo-ben.smart-chat']['meta'])
        self.assertEqual(state['openwebui']['status'], 'complete')

    def test_main_chat_accepts_only_exact_hidden_model_response(self):
        class Client:
            detail = 'Model not found'
            def call(self, *args):
                error = denied(400)
                error.detail = self.detail
                raise error
        client = Client()
        expect_denied(client, 'POST', '/api/chat/completions')
        with self.assertRaises(RestoreError):
            expect_denied(client, 'POST', '/openai/chat/completions')
        client.detail = 'Invalid request'
        with self.assertRaises(RestoreError):
            expect_denied(client, 'POST', '/api/chat/completions')
