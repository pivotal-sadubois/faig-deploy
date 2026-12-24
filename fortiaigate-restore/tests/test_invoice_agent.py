"""Build 0082 agent registration and isolated payment handoff."""
import unittest
from unittest.mock import Mock, patch

from payment_mcp import AGENTS, ENDPOINTS, GUARDS, POLICIES, SERVERS, configure_invoice_review
from restore_config import RestoreError


class AgentPortal:
    base = 'https://admin.example.org'

    def __init__(self):
        self.rows = {}
        self.posts = []
        self.discoveries = 0
        self.tools = [{'name': 'review_invoice'}]

    def request(self, method, path, body=None):
        if method == 'GET':
            if path in (AGENTS, ENDPOINTS, GUARDS, POLICIES, SERVERS):
                if path == AGENTS and path in self.rows:
                    return {'items': [{k: self.rows[path][k] for k in ('agentId', 'agentName', 'virtualKeyId')}]}
                return {'items': [self.rows[path]] if path in self.rows else []}
            resource, rid = path.rsplit('/', 1)
            row = self.rows[resource]
            if resource == AGENTS:
                assert row['agentId'] == rid
                return dict(agentId=rid, agentName=row['agentName'], agentType='custom', creationPortal='org',
                            virtualKey={'id': row['virtualKeyId']}, workspace=None, sharedWorkspaces=[],
                            applyToAllOrg=row['applyToAllOrg'], modelIds=row['modelIds'], llmPolicies=[],
                            policies=[{'policyId': p} for p in row['policyIds']], inheritMcpServers=False,
                            mcpServers=[{'id': s} for s in row['mcpServerIds']], mcpEndpointIds=row['mcpEndpointIds'],
                            endpoints=[{'id': e} for e in row['endpointIds']],
                            mcpEndpoints=[{'id': e, 'serverIds': row['mcpServerIds']} for e in row['endpointIds']])
            assert row.get('id', row.get('policyId')) == rid
            return row
        if method == 'POST' and path == SERVERS + '/1/discover':
            self.discoveries += 1
            self.rows[SERVERS]['availableTools'] = self.tools
            return {'toolCount': len(self.tools)}
        assert method == 'POST' and path not in self.rows
        self.posts.append(path)
        row = self.rows[path] = body.copy()
        if path == AGENTS:
            row.update(agentId='agent', virtualKeyId='key')
            return {'agent': row, 'secretKey': 'agent-secret'}
        if path == POLICIES:
            row.update(policyId='policy')
        else:
            row.update(id=str(len(self.posts)))
        if path == GUARDS:
            row.update(status='active')
        if path == ENDPOINTS:
            row.update(remoteUrl='/mcp/gateways/2', applyToAllOrg=True)
        return row


@patch('payment_mcp.verify_tools')
class InvoiceAgentTests(unittest.TestCase):
    def setUp(self):
        self.client = AgentPortal()
        self.state = {'payment_mcp': {'url': 'https://admin.example.org/mcp/webui', 'secretKey': 'other'}}
        self.save = Mock()

    def provision(self, platform='compose', allow=True):
        configure_invoice_review(self.client, self.state, self.save, platform, ['ai', 'markers'], allow)

    def test_idempotent_registration_and_scope(self, verify):
        self.provision()
        self.provision()
        self.assertEqual(self.client.posts, [SERVERS, ENDPOINTS, GUARDS, POLICIES, AGENTS])
        self.assertEqual(self.client.rows[SERVERS]['connectionUrl'], 'http://payment:8081/mcp')
        agent = self.client.rows[AGENTS]
        self.assertEqual(agent['mcpEndpointIds'], ['2'])
        self.assertEqual(agent['mcpServerIds'], ['1'])
        self.assertEqual(agent['policyIds'], ['policy'])
        self.assertEqual(agent['modelIds'], [])
        self.assertEqual(self.state['payment_mcp']['secretKey'], 'other')
        verify.assert_called_with('https://admin.example.org/mcp/gateways/2', 'agent-secret', 'review_invoice')

    def test_resume_empty_server_catalog_before_user_keys(self, verify):
        def deploy():
            return configure_invoice_review(self.client, self.state, self.save, 'compose',
                                            ['ai', 'markers'], True, per_user=True)
        self.client.tools = []
        with self.assertRaisesRegex(RestoreError, 'did not publish review_invoice'):
            deploy()
        self.assertEqual(self.client.posts, [SERVERS])
        self.client.tools = [{'name': 'review_invoice'}]
        route = deploy()
        self.assertEqual(route, deploy())
        self.assertEqual(self.client.discoveries, 2)
        self.assertEqual(self.client.posts.count(AGENTS), 1)
        self.client.tools.append({'name': 'other'})
        with self.assertRaisesRegex(RestoreError, 'Unexpected tools'):
            deploy()
        self.assertEqual(self.client.discoveries, 2)
        verify.assert_not_called()

    def test_discovery_failure_preserves_one_time_key(self, verify):
        verify.side_effect = RestoreError('missing tool')
        with self.assertRaisesRegex(RestoreError, 'missing tool'):
            self.provision('eks')
        self.assertEqual(self.client.rows[SERVERS]['connectionUrl'],
                         'http://payment.faig-a2a.svc.cluster.local:8081/mcp')
        self.save.assert_called_once()
        self.assertNotIn('url', self.state['invoice_agent'])
        verify.side_effect = None
        self.provision('eks')
        self.assertEqual(self.client.posts.count(AGENTS), 1)

    def test_reject_changed_access_or_missing_key(self, verify):
        self.provision()
        for field, value in [('virtualKeyId', 'different'), ('mcpEndpointIds', None),
                             ('policyIds', []), ('modelIds', ['other']), ('applyToAllOrg', True)]:
            with patch.dict(self.client.rows[AGENTS], {field: value}), self.assertRaises(RestoreError):
                self.provision()
        with patch.dict(self.state, clear=True), self.assertRaises(RestoreError):
            self.provision()
        del self.client.rows[AGENTS]
        with self.assertRaisesRegex(RestoreError, 'rotation'):
            self.provision()
        verify.assert_called_once()

    def test_reject_unapproved_sharing_and_other_servers(self, verify):
        with self.assertRaisesRegex(RestoreError, 'all workspaces'):
            self.provision(allow=False)
        self.client.rows[ENDPOINTS]['attachedServerIds'].append('other')
        with self.assertRaisesRegex(RestoreError, 'attachedServerIds'):
            self.provision()
        verify.assert_not_called()
