import unittest
from unittest.mock import Mock, patch

from managed_webui import (CHAT_TOOL, invoice_chat_server, private_invoice_tools,
                           verify_invoice_chat, verify_invoice_tools)
from payment_mcp import user_key, KEYS
from provision_demo import Provisioner
from restore_config import RestoreError
from test_payment_mcp import Portal


class InvoiceUsers(unittest.TestCase):
    def test_chat_default_is_private_and_idempotent(self):
        tenants = [dict(id=name, email=name, default_tool_ids=['original']) for name in ('anna', 'ben')]
        for platform, url in [('compose', 'http://invoice:8080/mcp'),
                              ('eks', 'http://invoice.faig-a2a.svc.cluster.local:8080/mcp')]:
            tool = invoice_chat_server(dict(email='anna', platform=platform), tenants)
            self.assertEqual(tool['url'], url)
            self.assertEqual(tool['auth_type'], 'session')
            self.assertEqual(tool['key'], '')
            self.assertEqual(tool['config']['access_grants'], [
                dict(principal_type='user', principal_id='anna', permission='read')])
        self.assertEqual(tenants[0]['default_tool_ids'], ['original', CHAT_TOOL])
        self.assertEqual(tenants[1]['default_tool_ids'], ['original'])

    @patch('openwebui_demo.WebUIClient')
    def test_chat_verification_requires_exclusive_discovery(self, client):
        users = {email: dict(id=email, password='test') for email in ['anna', 'ben']}
        state = dict(invoice_chat=dict(email='anna'), invoice_users=users, openwebui=dict(users=users))
        instance = client.return_value
        instance.signin.side_effect = lambda email, *_: users[email]
        tools = [dict(id=CHAT_TOOL)]
        specs = dict(specs=[dict(name='submit_invoice_for_review')])
        instance.call.side_effect = [tools, specs, []]
        verify_invoice_chat('https://webui.example.org', state)
        instance.call.side_effect = [tools, specs, tools]
        with self.assertRaisesRegex(RestoreError, 'visibility mismatch'):
            verify_invoice_chat('https://webui.example.org', state)
        instance.call.side_effect = [tools, dict(specs=[])]
        with self.assertRaisesRegex(RestoreError, 'submit_invoice_for_review'):
            verify_invoice_chat('https://webui.example.org', state)

    def test_isolated_tools_and_stable_anna_default(self):
        default = 'server:mcp:mcp-file-server'
        template = dict(type='mcp', info=dict(id='mcp-file-server'), config=dict(access_grants=[]))
        plan = dict(admin_url='https://admin.example.org', openwebui=dict(tool_servers=[template]))
        state = dict(users={}, invoice_users={})
        tenants = []
        for name in ['anna', 'ben', 'clara']:
            state['users'][name] = dict(id=name)
            state['invoice_users'][name] = dict(files=dict(ownerId=name, secretKey=name, url='/files'))
            tenants.append(dict(id='ui-' + name, email=name, prefix=name, client=Mock(),
                                default_tool_ids=[default] if name == 'anna' else []))
        tools = private_invoice_tools(plan, state, tenants)
        self.assertEqual(tenants[0]['invoice_tool'], default)
        for tenant, tool in zip(tenants, tools):
            self.assertEqual(tool['key'], tenant['email'])
            self.assertEqual(tool['config']['access_grants'], [
                dict(principal_type='user', principal_id=tenant['id'], permission='read')])
            tenant['client'].call.side_effect = [[dict(id=tenant['invoice_tool'])], dict(specs=['read_file'])]
        verify_invoice_tools(tenants)
        tenants[0]['client'].call.side_effect = [[dict(id=default), dict(id=tenants[1]['invoice_tool'])]]
        with self.assertRaisesRegex(RestoreError, 'isolation'):
            verify_invoice_tools(tenants)
        state['invoice_users']['anna']['files']['ownerId'] = 'ben'
        with self.assertRaisesRegex(RestoreError, 'personal'):
            private_invoice_tools(plan, state, tenants)

    def test_payment_role_preserves_inference_and_rejects_unrelated_grants(self):
        planned = dict(email='anna', org_role='org_member')
        p = Provisioner(dict(users=[planned]), Mock(), Mock(exists=lambda: False))
        p.admin = 'admin'
        p.users = {'anna': 'a'}
        p.state['users']['anna'] = dict(invitation_id='demo')
        ws = dict(user='anna', virtual_key='anna-invoice-assistant')
        user = dict(id='a', email='anna', roleId='original', accessProfileIds=['inference'])
        role = dict(id='original', name='Demo anna-invoice-assistant',
                    permissionProfileId=None, accessProfileIds=['inference'])
        p.collection = Mock(return_value=[dict(id='inference', name=role['name'])])
        p.detail = Mock(side_effect=lambda path, uid: user if path.endswith('/users') else role)
        p.verify_user_role = Mock()
        p.set_owner_role = Mock()
        p.ensure = Mock()
        p.payment_user_role(ws, dict(id='tools'))
        combined = p.ensure.call_args.args[1]
        self.assertEqual(combined['accessProfileIds'], ['inference', 'tools'])
        role.update(combined, id='combined')
        user.update(roleId='combined', accessProfileIds=['tools', 'inference'])
        p.payment_user_role(ws, dict(id='tools'))
        p.set_owner_role.assert_called_once()
        user['accessProfileIds'].append('foreign')
        with self.assertRaises(RestoreError):
            p.payment_user_role(ws, dict(id='tools'))
        p.set_owner_role.assert_called_once()

    def test_review_key_reuse_and_owner_mismatch(self):
        portal, person = Portal(), {}

        def issue(owner):
            return user_key(portal, person, Mock(), 'review', owner, 'policy',
                            name='invoice-assistant-anna', slot='review', policy='invoice-review-mcp')

        self.assertEqual(issue('anna'), issue('anna'))
        self.assertEqual(portal.posts, [KEYS])
        self.assertEqual(portal.records[KEYS]['mcpEndpointIds'], ['review'])
        self.assertEqual(portal.records[KEYS]['providerAccess'], [])
        with self.assertRaisesRegex(RestoreError, 'owner changed'):
            issue('ben')

    @patch('provision_demo.verify_tools')
    @patch('provision_demo.user_key')
    def test_personal_routes_and_scope(self, issue, discover):
        people = ['anna', 'ben', 'clara']
        plan = dict(openwebui=dict(users=people),
                    workspaces=[dict(user=name, virtual_key=name) for name in people])
        p = Provisioner(plan, Mock(), Mock(exists=lambda: False))
        p.ensure = Mock(return_value=dict(id='tools'))
        p.payment_user_role = Mock(side_effect=lambda ws, profile: ws['user'])
        p.save = Mock()
        endpoints = [dict(endpointId=name, serverIds=[name]) for name in ['files', 'review']]
        p.read = Mock(return_value=dict(profiles=[
            dict(id='tools', providers=[], modelGroupIds=[], mcpEndpoints=endpoints)]))
        routes = [dict(endpointId=name, serverId=name, url='/' + name, policyId=name)
                  for name in ['files', 'review']]
        issue.side_effect = lambda *args, **kwargs: dict(secretKey=kwargs['name'])
        p.configure_payment_users(*routes)
        self.assertEqual([call.args[4] for call in issue.call_args_list], [
            'anna', 'anna', 'ben', 'ben', 'clara', 'clara'])
        self.assertEqual(discover.call_count, 6)
        endpoints[1]['serverIds'].append('unexpected')
        with self.assertRaises(RestoreError):
            p.configure_payment_users(*routes)
        self.assertEqual(issue.call_count, 6)
