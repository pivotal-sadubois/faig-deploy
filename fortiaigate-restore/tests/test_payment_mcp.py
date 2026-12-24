import copy
import io
import json
import unittest
from urllib.error import HTTPError
from email.message import Message
from unittest.mock import Mock, patch

from openwebui_demo import provision_openwebui
from payment_mcp import ENDPOINTS, GUARDS, KEYS, POLICIES, SERVERS, SessionHelperOnly, configure_gateway, verify_tools
from restore_config import RestoreError


class Portal:
    def __init__(self):
        self.records = {}
        self.posts = []
        self.puts = []

    def request(self, method, path, body=None):
        if method == 'POST' and path == SERVERS + '/1/discover':
            self.records[SERVERS]['availableTools'] = [{'name': 'read_file'}]
            return {'toolCount': 1}
        if method == 'POST':
            self.posts.append(path)
            row = dict(body, id=str(len(self.posts)))
            if path == GUARDS:
                row['status'] = 'active'
            if path == POLICIES:
                row['policyId'] = row.pop('id')
                row['sharedWorkspaces'] = row.pop('sharedWorkspaceIds')
            if path == KEYS:
                row['owner'] = {'id': row['assignedUserId']}
            if path == ENDPOINTS:
                row['remoteUrl'] = 'https://admin.example.org/mcp/payment-demo'
                row['servers'] = [{'id': row.pop('attachedServerIds')[0]}]
            row.pop('authenticationValue', None)
            self.records[path] = row
            return dict(row, secretKey='scoped-key') if path == KEYS else row
        if method == 'PUT':
            base, identifier = path.rsplit('/', 1)
            assert base in (GUARDS, KEYS) and self.records[base]['id'] == identifier
            self.puts.append((path, body))
            self.records[base].update(body)
            return
        assert method == 'GET'
        if path in (SERVERS, ENDPOINTS, GUARDS, POLICIES, KEYS):
            return {'items': [self.records[path]] if path in self.records else []}
        base, identifier = path.rsplit('/', 1)
        assert self.records[base]['policyId' if base == POLICIES else 'id'] == identifier
        row = self.records[base]
        if base == KEYS:
            return dict(row, mcpPolicyIds=[{'id': value, 'assignedByOrg': True}
                                           for value in row['mcpPolicyIds']])
        return row


class PaymentMCPTests(unittest.TestCase):
    def setUp(self):
        self.portal, self.state = Portal(), {}
        self.plan = {'admin_url': 'https://admin.example.org', 'openwebui': {
            'enabled': True, 'connection_mode': 'admin_managed',
            'tool_servers': [{'info': {'id': 'mcp-file-server'}, 'type': 'mcp',
                              'url': 'https://mcp.example.org/mcp', 'key': ''}]}}
        self.token = 'a' * 64
        self.owner = Mock(return_value='technical-user')

    def deploy(self):
        configure_gateway(self.portal, self.plan, self.state, Mock(), 'compose', self.token, ensure_owner=self.owner, detector_id='agent-detector', marker_id='markers')

    @patch('payment_mcp.verify_tools')
    def test_upgrade_original_guard_only_once(self, verify):
        self.deploy()
        guard = self.portal.records[GUARDS]
        guard.update(detectorIds=['agent-detector'], usedByPolicyCount=1, isDefault=False)
        for field, value in [('usedByPolicyCount', 2), ('isDefault', True), ('hasPendingChange', True)]:
            with patch.dict(guard, {field: value}), self.assertRaises(RestoreError):
                self.deploy()
        with patch.dict(self.portal.records[POLICIES], inheritEndpoints=True), self.assertRaises(RestoreError):
            self.deploy()
        self.assertEqual(self.portal.puts, [])
        self.deploy()
        self.deploy()
        self.assertEqual([path for path, body in self.portal.puts], [GUARDS + '/' + guard['id']])
        self.assertEqual(guard['detectorIds'], ['agent-detector', 'markers'])

    @patch('payment_mcp.verify_tools')
    def test_upgrade_saved_key_once(self, verify):
        self.deploy()
        key = self.portal.records[KEYS]
        guard = self.portal.records[GUARDS]
        policy = self.portal.records[POLICIES]
        self.assertEqual(guard['target'], 'mcp')
        self.assertEqual(guard['detectorIds'], ['agent-detector', 'markers'])
        self.assertFalse(policy['inheritEndpoints'])
        self.assertFalse(policy['applyToAllOrg'])
        self.assertEqual(policy['endpoints'], [{'id': '2', 'name': 'payment-demo'}])
        self.assertEqual(policy['guardrails'], [{'id': guard['id'], 'name': guard['name']}])
        self.assertEqual(key['mcpPolicyIds'], [policy['policyId']])
        saved = copy.deepcopy(self.state)
        key['mcpPolicyIds'] = []
        self.deploy()
        self.deploy()
        self.assertEqual(self.portal.puts, [(KEYS + '/' + key['id'], {'mcpPolicyIds': [policy['policyId']]})])
        self.assertEqual(self.state, saved)
        self.assertEqual(verify.call_count, 3)

    @patch('payment_mcp.verify_tools')
    def test_policy_readback_requires_exactly_one_matching_id(self, verify):
        self.deploy()
        key = self.portal.records[KEYS]
        policy_id = self.portal.records[POLICIES]['policyId']
        request = self.portal.request

        def readback(method, path, body=None):
            if method == 'GET' and path == KEYS + '/' + key['id']:
                return dict(key, mcpPolicyIds=assignments)
            return request(method, path, body)

        with patch.object(self.portal, 'request', side_effect=readback):
            assignments = [policy_id]
            self.deploy()
            for assignments in [[{'id': policy_id}, {'id': 'other'}], [{'assignedByOrg': True}],
                                [policy_id, policy_id], None, policy_id]:
                with self.subTest(assignments=assignments), self.assertRaisesRegex(RestoreError, 'Expected only'):
                    self.deploy()
        self.assertEqual(self.portal.puts, [])
        self.assertEqual(verify.call_count, 2)

    @patch('payment_mcp.verify_tools')
    def test_conflicts_stop_before_key_update(self, verify):
        self.deploy()
        self.portal.records[KEYS]['mcpPolicyIds'] = []
        for path, change in [(GUARDS, dict(target='llm')), (GUARDS, dict(detectorIds=['other'])),
                             (POLICIES, dict(inheritEndpoints=True)), (POLICIES, dict(endpoints=[])),
                             (POLICIES, dict(guardrails=[])), (POLICIES, dict(applyToAllOrg=True)),
                             (KEYS, dict(mcpPolicyIds=['other'])), (KEYS, dict(owner={'id': 'other'}))]:
            with self.subTest(change=change), patch.dict(self.portal.records[path], change):
                with self.assertRaises(RestoreError):
                    self.deploy()
        self.assertEqual(self.portal.puts, [])
        verify.assert_called_once()

    @patch('payment_mcp.verify_tools')
    def test_migrate_service_key_to_user_key(self, verify):
        previous = {'id': 'old', 'secretKey': 'old-service-secret'}
        self.state['payment_mcp'] = previous.copy()
        self.portal.records[KEYS] = dict(id='old', keyName='payment-demo-webui-mcp', keyType='service')
        self.deploy()
        self.deploy()
        self.assertEqual(self.state['payment_mcp_service'], previous)
        self.assertEqual(self.state['payment_mcp']['ownerId'], 'technical-user')
        self.assertEqual(self.portal.posts, [SERVERS, ENDPOINTS, GUARDS, POLICIES, KEYS])
        key = self.portal.records[KEYS]
        self.assertEqual(key['keyType'], 'user')
        self.assertEqual(key['assignedUserId'], 'technical-user')
        self.assertEqual(key['providerAccess'], [])
        self.assertEqual(key['modelGroups'], [])
        self.assertEqual(key['mcpEndpointIds'], ['2'])
        self.assertFalse(key['useAllMcpAccess'])
        self.owner.assert_called_with('2', '1')
        with patch.dict(key, owner={'id': 'other'}), self.assertRaisesRegex(RestoreError, 'owner'):
            self.deploy()
        self.assertEqual(verify.call_count, 2)

    @patch('payment_mcp.verify_tools')
    def test_resume_global_endpoint_with_build_0082_sharing(self, verify):
        self.portal.records[SERVERS] = dict(
            id='files', name='mcp-file-server', transport='http', identityScheme='user',
            connectionUrl='https://mcp.example.org/mcp', verifyTls=True, authType='api_key')
        endpoint = dict(id='demo', name='payment-demo', workspace=None, applyToAllOrg=True,
                        sharedWorkspaces=[], sharedWorkspaceIds=[], attachedServerIds=['files'],
                        servers=[{'id': 'files', 'name': 'mcp-file-server'}],
                        remoteUrl='https://admin.example.org/mcp/gateways/demo')
        self.portal.records[ENDPOINTS] = endpoint
        with self.assertRaisesRegex(RestoreError, 'all workspaces'):
            self.deploy()
        self.plan['allow_payment_endpoint_all_workspaces'] = True
        for field, value in [('attachedServerIds', ['other']), ('servers', [{'id': 'other'}]),
                             ('sharedWorkspaceIds', ['other']), ('workspace', {'id': 'other'}),
                             ('applyToAllOrg', 'false')]:
            with self.subTest(field=field), patch.dict(endpoint, {field: value}):
                with self.assertRaises(RestoreError):
                    self.deploy()
        self.assertEqual(self.portal.posts, [])
        self.deploy()
        self.deploy()
        self.assertEqual(self.portal.posts, [GUARDS, POLICIES, KEYS])
        self.assertEqual(self.portal.records[KEYS]['mcpEndpointIds'], ['demo'])
        self.assertIs(self.portal.records[KEYS]['useAllMcpAccess'], False)
        verify.assert_called_with(endpoint['remoteUrl'], 'scoped-key')

    @patch('payment_mcp.verify_tools')
    def test_resume_after_server_creation_with_normalized_identity(self, verify):
        self.portal.records[SERVERS] = dict(
            id='existing', name='mcp-file-server', transport='http',
            connectionUrl='https://mcp.example.org/mcp', verifyTls=True,
            authType='api_key', identityScheme='user')
        self.deploy()
        self.assertEqual(self.portal.posts, [ENDPOINTS, GUARDS, POLICIES, KEYS])
        self.assertEqual(self.portal.records[ENDPOINTS]['servers'], [{'id': 'existing'}])
        verify.assert_called_once()
        for field, value in [('authType', 'none'), ('verifyTls', False),
                             ('identityScheme', 'unexpected'), ('connectionUrl', 'https://other.example.org')]:
            with self.subTest(field=field), patch.dict(self.portal.records[SERVERS], {field: value}):
                with self.assertRaisesRegex(RestoreError, 'MCP File Server.' + field):
                    self.deploy()
        self.assertEqual(self.portal.posts, [ENDPOINTS, GUARDS, POLICIES, KEYS])

    @patch('payment_mcp.verify_tools')
    def test_resume_and_webui_only_restore(self, verify):
        self.deploy()
        self.deploy()
        self.assertEqual(self.portal.posts, [SERVERS, ENDPOINTS, GUARDS, POLICIES, KEYS])
        self.assertRegex(self.portal.records[SERVERS]['name'], r'^[A-Za-z0-9_-]{1,64}$')
        self.assertEqual(self.portal.records[SERVERS]['authType'], 'api_key')
        self.assertEqual(self.portal.records[KEYS]['mcpEndpointIds'], ['2'])
        self.assertFalse(self.portal.records[KEYS]['useAllModelAccess'])
        self.assertNotIn(self.token, str(self.state))
        url = self.portal.records[ENDPOINTS]['remoteUrl']
        verify.assert_called_with(url, 'scoped-key')
        standalone = copy.deepcopy(self.plan)
        standalone['openwebui']['tool_servers'][0]['compose_url'] = 'http://filesystem-mcp:8123/mcp'
        with patch('managed_webui.provision_managed') as managed:
            provision_openwebui(standalone, self.state, Mock(), True)
            connection = managed.call_args.args[0]['openwebui']['tool_servers'][0]
            self.assertEqual(connection['url'], url)
            self.assertEqual(connection['key'], 'scoped-key')
            self.assertEqual(connection['auth_type'], 'bearer')
            self.assertNotIn('compose_url', connection)

    @patch('payment_mcp.verify_tools')
    def test_eks_and_conflicts(self, verify):
        upstream = 'http://filesystem-mcp.filesystem-mcp-server.svc.cluster.local:8123/mcp'
        self.plan['openwebui']['tool_servers'][0]['url'] = upstream
        def deploy():
            configure_gateway(self.portal, self.plan, self.state, Mock(), 'eks', '', ensure_owner=self.owner, detector_id='agent-detector', marker_id='markers')
        deploy()
        self.assertEqual(self.portal.records[SERVERS]['authType'], 'none')
        self.assertEqual(self.portal.records[SERVERS]['connectionUrl'], upstream)
        self.portal.records[KEYS]['useAllMcpAccess'] = True
        with self.assertRaisesRegex(RestoreError, 'useAllMcpAccess'):
            deploy()
        self.portal.records[ENDPOINTS]['remoteUrl'] = 'https://other.example.org/mcp'
        with self.assertRaisesRegex(RestoreError, 'Unexpected FortiAIGate'):
            deploy()
        self.portal.records[ENDPOINTS]['servers'].append({'id': 'other'})
        with self.assertRaisesRegex(RestoreError, 'Unexpected servers'):
            deploy()
        self.assertEqual(verify.call_count, 1)

    @patch('payment_mcp.verify_tools', side_effect=RestoreError('discovery failed'))
    def test_discovery_failure_retains_secret_without_switching(self, verify):
        with self.assertRaisesRegex(RestoreError, 'discovery failed'):
            self.deploy()
        self.assertEqual(self.state['payment_mcp']['secretKey'], 'scoped-key')
        with patch('managed_webui.provision_managed') as managed:
            with self.assertRaisesRegex(RestoreError, 'Incomplete'):
                provision_openwebui(self.plan, self.state, Mock(), True)
            managed.assert_not_called()
        self.state.clear()
        with self.assertRaisesRegex(RestoreError, 'Refusing rotation'):
            self.deploy()

    @patch('payment_mcp.urllib.request.build_opener')
    def test_gateway_error_identifies_request_without_leaking_response(self, build):
        url = 'https://admin.example.org/mcp/payment-demo'
        build.return_value.open.side_effect = HTTPError(url, 500, 'private error', {}, io.BytesIO(b'private'))
        with self.assertRaisesRegex(RestoreError, 'initialize: HTTP 500') as failure:
            verify_tools(url, 'private-key')
        self.assertNotIn('private', str(failure.exception))

    @patch('payment_mcp.urllib.request.build_opener')
    def test_streamable_http(self, build):
        calls = []
        names = ['files_read_file']
        def respond(request, timeout):
            self.assertEqual(request.get_header('Authorization'), 'Bearer scoped-key')
            if calls:
                self.assertEqual(request.get_header('Mcp-session-id'), 'test-session')
            if request.get_method() == 'DELETE':
                calls.append('close')
                return io.BytesIO()
            rpc = json.loads(request.data)
            calls.append(rpc['method'])
            if rpc['method'] == 'notifications/initialized':
                return io.BytesIO()
            init = rpc['method'] == 'initialize'
            result = {'protocolVersion': '2025-03-26'} if init else {'tools': [{'name': n} for n in names]}
            data = json.dumps({'id': rpc['id'], 'result': result}).encode()
            response = io.BytesIO(data if init else b'data: ' + data + b'\n\n')
            response.headers = Message()
            response.headers['Content-Type'] = 'application/json' if init else 'text/event-stream'
            response.headers['Mcp-Session-Id'] = 'test-session'
            return response
        build.return_value.open.side_effect = respond
        verify_tools('https://admin.example.org/mcp/payment-demo', 'scoped-key')
        self.assertEqual(calls, ['initialize', 'notifications/initialized', 'tools/list', 'close'])
        names = ['faig__get_gtw_session_id']
        calls.clear()
        with self.assertRaises(SessionHelperOnly):
            verify_tools('https://admin.example.org/mcp/invoice-review', 'scoped-key', 'review_invoice')
        self.assertEqual(calls[-1], 'close')
        names.append('faig_payment-approval_review_invoice')
        calls.clear()
        verify_tools('https://admin.example.org/mcp/invoice-review', 'scoped-key', 'review_invoice')
