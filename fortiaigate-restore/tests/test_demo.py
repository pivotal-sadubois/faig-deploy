import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import yaml
from provision_demo import Provisioner, detector_semantics, invitation_post, organization_role, provider_endpoint_update, validate, validate_bedrock_region, verify_provider_update
from restore_config import RestoreError, backup_path, subset


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.plan = yaml.safe_load(Path(__file__).resolve().parents[1].joinpath('demo-tenants-plan.yaml').read_text())

    def test_payment_caller_creation_and_resume(self):
        email = self.plan['payment_mcp_owner']
        user = dict(id='caller', email=email, orgRole='org_member')
        held = dict(id='profile', providers=[], modelGroupIds=[], mcpServers=[],
                    mcpEndpoints=[dict(endpointId='endpoint', serverIds=['files'])])
        records = {'users': [], 'access-profiles': [], 'roles': []}
        writes = []

        def request(method, path, body=None):
            if path.endswith('/resources'):
                return {'profiles': [held]}
            kind, *ids = path.removeprefix('/api/v1/admin/').split('/')
            if method == 'GET':
                return records[kind][0] if ids else records[kind]
            writes.append((method, kind))
            if kind == 'user-invitations':
                self.assertEqual(body, dict(orgRole='org_member', emails=[email]))
                return [{'invitePath': '/invite/demo'}]
            if method == 'PUT':
                self.assertEqual(body, dict(email=email, roleId='role'))
                user.update(body)
                return user
            row = dict(body, id='role' if kind == 'roles' else 'profile')
            records[kind].append(row)
            return row

        def accept(client, token, action, body):
            if action == 'accept':
                records['users'].append(user)

        with tempfile.TemporaryDirectory() as folder, patch('provision_demo.invitation_post', side_effect=accept):
            client = MagicMock(base='https://admin.example.org')
            client.request.side_effect = request
            for _ in range(2):
                p = Provisioner(self.plan, client, Path(folder) / 'state')
                p.admin = 'admin'
                self.assertEqual(p.ensure_payment_owner('endpoint', 'files'), 'caller')
            self.assertEqual(writes, [('POST', 'user-invitations'), ('POST', 'access-profiles'),
                                      ('POST', 'roles'), ('PUT', 'users')])
            profile = records['access-profiles'][0]
            self.assertEqual(profile['mcpEndpointIds'], ['endpoint'])
            self.assertEqual(profile['providerAccess'], [])
            self.assertEqual(profile['modelGroupIds'], [])
            self.assertIsNone(records['roles'][0]['permissionProfileId'])
            for changes in [dict(providers=[{}]), dict(mcpEndpoints=[]), dict(mcpServers=[{'serverId': 'other'}])]:
                with patch.dict(held, changes), self.assertRaises(RestoreError):
                    p.ensure_payment_owner('endpoint', 'files')
            p.state['users'].clear()
            with self.assertRaisesRegex(RestoreError, 'unmanaged'):
                p.ensure_payment_owner('endpoint', 'files')
            self.assertEqual(len(writes), 4)

    def test_owner_access_uses_scoped_profiles_not_catalog(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, MagicMock(), Path(folder) / 'state')
            p.c.request.return_value = {
                'modelGroups': [{'id': 'smart'}],
                'profiles': [{'modelGroupIds': [], 'providers': [{'modelUuids': ['sonnet']}]}]}
            args = ({'Sonnet': 'sonnet'}, {'smart-chat': 'smart'})
            self.assertEqual(p.owner_gaps('anna', 'finance', *args), ['smart-chat'])
            p.c.request.assert_called_once_with('GET', '/api/v1/admin/virtual-keys/owners/anna/resources',
                                                workspace_id='finance')
            p.c.request.return_value['profiles'].append({'modelGroupIds': ['smart'], 'providers': []})
            self.assertEqual(p.owner_gaps('david', None, *args), [])
            self.assertIsNone(p.c.request.call_args.kwargs['workspace_id'])

    def test_pending_owner_rechecked_before_key_issuance(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, MagicMock(), Path(folder) / 'state')
            ws = self.plan['workspaces'][0]
            ws['_workspace_id'] = 'finance'
            p.users[ws['user']] = 'anna'
            p.models = {n: {'uuid': n} for n in ws['models']}
            p.groups = {'smart-chat': 'smart'}
            p.collection = MagicMock(return_value=[])
            p.pending_keys = MagicMock(return_value={ws['virtual_key']})
            p.assign_owner_access = MagicMock()
            p.owner_gaps = MagicMock(return_value=['smart-chat'])
            with self.assertRaisesRegex(RestoreError, 'smart-chat.*--apply --provision-owner-access.*organization-level'):
                p.prepare_key_owners(False)
            p.assign_owner_access.assert_not_called()
            with self.assertRaisesRegex(RestoreError, 'smart-chat'):
                p.prepare_key_owners(True)
            p.assign_owner_access.assert_called_once()
            p.owner_gaps.return_value = []
            p.prepare_key_owners(True)
            p.assign_owner_access.assert_called_once()
            p.c.request.assert_not_called()

    def test_owner_role_preserves_viewer_and_refuses_custom_role(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, MagicMock(), Path(folder) / 'state')
            email = 'david@fortidemo.ch'
            p.admin = 'admin'
            p.users[email] = 'david'
            p.state['users'][email] = {'invitation_id': 'invite'}
            user = {'id': 'david', 'email': email, 'orgRole': 'org_member',
                    'permissionProfileId': 'org-viewer', 'roleId': 'old'}
            role = {'name': 'Custom', 'permissionProfileId': 'org-viewer', 'accessProfileIds': []}
            p.detail = MagicMock(side_effect=[user, role])
            p.ensure = MagicMock(side_effect=[{'id': 'profile'}, {'id': 'new'}])
            p.virtual_key_access = MagicMock(return_value=[{'keys': [{'name': 'eu-north-1-key'}]}])
            p.groups = {'smart-chat': 'smart'}
            args = ('david-demo-models', email, ['sonnet'], ['smart-chat'])
            with self.assertRaisesRegex(RestoreError, 'existing role'):
                p.assign_owner_access(*args)
            p.ensure.assert_not_called()
            role['name'] = 'Invitation compatibility demo'
            p.detail.side_effect = [user, role, dict(user, roleId='new')]
            p.assign_owner_access(*args)
            self.assertEqual(p.ensure.call_args_list[0].args[1]['modelGroupIds'], ['smart'])
            self.assertEqual(p.ensure.call_args.args[1]['permissionProfileId'], 'org-viewer')
            p.c.request.assert_called_once_with('PUT', '/api/v1/admin/users/david',
                                                {'roleId': 'new', 'email': email})

    def test_unknown_model_and_user_fail_offline(self):
        for field, value in [('models', ['not-a-model']), ('user', 'unknown@example.com')]:
            plan = copy.deepcopy(self.plan)
            plan['workspaces'][0][field] = value
            with self.assertRaises(RestoreError):
                validate(plan)

    def test_backup_locations_preserve_previous_snapshots(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            previous = directory / 'gateway-cors-before.json'
            previous.write_text('{}')
            self.assertEqual(backup_path(directory, previous.name), previous)
            snapshot = backup_path(directory, 'provider-endpoint-before-test.json')
            self.assertEqual(snapshot.parent, directory / 'backups')
            self.assertEqual(snapshot.parent.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(RestoreError):
                backup_path(directory, '../outside.json')

    def test_fresh_install_archives_stale_ids_but_keeps_passwords(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'credentials.json'
            p = Provisioner(self.plan, None, path)
            p.state.update({'users': {'anna@fortidemo.ch': {'password': 'user-password', 'invitation_id': 'old-invite'}},
                            'virtual_keys': {'anna-invoice-assistant': {'id': 'old-key', 'secretKey': 'old-secret'}},
                            'provider_credential_regions': {'bedrock-eu-north-1': 'eu-west-2'}})
            identity = {'admin_id': 'new-admin', 'org_id': 'new-org'}
            p.bind_deployment(identity, [], [], apply=True)
            self.assertEqual(p.state['deployment'], identity)
            self.assertEqual(p.state['users']['anna@fortidemo.ch'], {'password': 'user-password'})
            self.assertEqual(p.state['virtual_keys'], {})
            self.assertNotIn('provider_credential_regions', p.state)
            archive = list((Path(folder) / 'backups').glob('*before-reinstall*'))
            self.assertEqual(len(archive), 1)
            self.assertEqual(json.loads(archive[0].read_text())['virtual_keys']['anna-invoice-assistant']['secretKey'], 'old-secret')
            self.assertEqual(archive[0].stat().st_mode & 0o777, 0o600)
            # Resuming the same deployment never creates another archive.
            p.bind_deployment(identity, [], [], apply=True)
            self.assertEqual(len(list((Path(folder) / 'backups').glob('*before-reinstall*'))), 1)

    def test_deployment_check_is_read_only_and_partial_resume_keeps_invitation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'credentials.json'
            p = Provisioner(self.plan, None, path)
            p.state['deployment'] = {'admin_id': 'old-admin'}
            p.state['users'] = {'anna@fortidemo.ch': {'invitation_id': 'pending-invite'}}
            before = copy.deepcopy(p.state)
            p.bind_deployment({'admin_id': 'new-admin'}, [], [], apply=False)
            self.assertEqual(p.state, before)
            self.assertFalse(path.exists())

    def test_partial_legacy_provider_is_expanded_without_dropping_existing_model(self):
        old_model = {'uuid': 'existing-sonnet-id', 'modelId': 'sonnet', 'publicName': 'sonnet',
                     'enabled': True, 'isCustom': False, 'description': '', 'customizedCost': False}
        actual = {'providerId': 'bedrock-eu-north-1', 'platform': 'aws-bedrock', 'name': 'Bedrock London',
                  'endpoint': {'kind': 'awsRegion', 'region': 'eu-west-2'}, 'updatedAt': 'revision1',
                  'autoSyncNewModels': False, 'models': [old_model],
                  'apiKeys': [{'id': 'existing-key-id', 'name': 'eu-north-1-key', 'enabled': True, 'weight': 1}]}
        writes = []

        class Client:
            def request(self, method, path, body=None):
                if method == 'PUT':
                    writes.append(copy.deepcopy(body))
                    actual.update(copy.deepcopy(body))
                    for model in actual['models']:
                        model.setdefault('uuid', 'new-' + model['modelId'])
                        if model.get('description') == '':
                            model['description'] = None
                    return actual
                if path.endswith('/ai-providers'):
                    return [{'providerId': actual['providerId']}]
                return copy.deepcopy(actual)

        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, Client(), Path(folder) / 'credentials.json')
            p.aws = {'BEDROCK_ACCESS_KEY_ID': 'test-id', 'BEDROCK_SECRET_ACCESS_KEY': 'test-secret'}
            p.provider('bedrock-eu-north-1', 'Bedrock London', 'eu-west-2', [
                {'model_id': 'sonnet', 'public_name': 'sonnet'}, {'model_id': 'gemma', 'public_name': 'gemma'}])
            self.assertEqual(len(writes), 1)
            self.assertEqual(len(actual['models']), 2)
            self.assertEqual(actual['models'][0]['uuid'], 'existing-sonnet-id')
            self.assertEqual(actual['apiKeys'][0]['id'], 'existing-key-id')

    def test_provider_verification_still_checks_model_behavior_and_reports_field(self):
        expected = {'name': 'Bedrock London', 'models': [
            {'modelId': 'gemma', 'publicName': 'gemma-3-12b', 'enabled': True, 'description': ''}], 'apiKeys': []}
        actual = copy.deepcopy(expected)
        actual['models'][0]['description'] = None
        verify_provider_update(expected, actual)
        actual['models'][0]['enabled'] = False
        with self.assertRaisesRegex(RestoreError, r'provider.models\[gemma\].enabled'):
            verify_provider_update(expected, actual)

    def test_medical_detector_preserves_rule_text_and_is_in_both_guardrails(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, None, Path(folder) / 'private.json')
            p.labels = [{'category': 'Email address'}]
            p.workspaces = {w['name']: w['name'] for w in self.plan['workspaces']}
            detectors, guards = {}, {}

            def detector(body):
                detectors[body['name']] = body
                return body['name']

            def ensure(path, body, **kwargs):
                if path.endswith('/guardrails'):
                    guards[body['name']] = body
                return {'id': body['name']}

            p.detector, p.ensure = detector, ensure
            p.configure_protection()
            name = 'block requests for medical diagnosis'
            actual = detectors[name]
            self.assertEqual(actual['description'], 'Block Medical Diagnostic')
            self.assertEqual(actual['action'], 'block')
            self.assertEqual(actual['aiRules'][0]['name'], 'Rule 1')
            self.assertEqual(actual['aiRules'][0]['violateIf'], ['The prompt ask for medical diagnosis'])
            self.assertEqual(actual['aiRules'][0]['exemptIf'], ['The Promt only ask what the term means'])
            self.assertTrue(actual['aiRules'][0]['enabled'])
            for guard in ('PoC Input Protection', 'PoC Output Protection'):
                self.assertIn(name, guards[guard]['detectorIds'])
                self.assertEqual(len(guards[guard]['detectorIds']), 4)
            self.assertNotIn(name, guards['PoC Compliance Bundles']['detectorIds'])
            owasp = detectors['OWASP LLM Top 10 2025 Customized']
            self.assertEqual(len(owasp['aiRules']), 6)
            self.assertEqual([r['enabled'] for r in owasp['aiRules']],
                             [True, True, False, True, True, True])
            self.assertIn('MCP File Server usage', owasp['aiRules'][0]['exemptIf'])
            self.assertEqual(guards['PoC Compliance Bundles']['detectorIds'], [owasp['name']])
            self.assertEqual(owasp, self.plan['custom_detectors'][1]['definition'])

    def test_ui_rule_ids_are_ignored_but_changed_rule_behavior_is_rejected(self):
        wanted = {'detectorType': 'ai', 'description': 'Block Medical Diagnostic', 'action': 'block',
                  'aiRules': [{'id': 'r1', 'conditions': [{'id': 'c0', 'description': 'medical diagnosis'}]}]}
        saved = copy.deepcopy(wanted)
        saved['description'] += ' '
        saved['aiRules'][0]['id'] = 'ui-random-rule-id'
        saved['aiRules'][0]['conditions'][0]['id'] = 'ui-random-condition-id'
        subset(detector_semantics(wanted), detector_semantics(saved))
        saved['action'] = 'alert'
        with self.assertRaises(RestoreError):
            subset(detector_semantics(wanted), detector_semantics(saved))

    def test_unknown_additional_detector_fails_before_writes(self):
        plan = copy.deepcopy(self.plan)
        plan['protection']['input']['additional_detectors'] = ['nonexistent detector']
        with self.assertRaises(RestoreError):
            validate(plan)

    def test_region_update_preserves_model_and_key_ids_without_sending_masked_secrets(self):
        actual = {'providerId': 'bedrock-eu-north-1', 'platform': 'aws-bedrock', 'name': 'Nordics',
                  'updatedAt': 'revision-1', 'endpoint': {'kind': 'awsRegion', 'region': 'eu-north-1'},
                  'models': [{'uuid': 'model-uuid', 'modelId': 'google.gemma-3-12b-it',
                              'publicName': 'gemma-3-12b', 'enabled': True, 'isCustom': False,
                              'healthStatus': 'unhealthy', 'customizedCost': False}],
                  'apiKeys': [{'id': 'credential-id', 'name': 'existing-key', 'enabled': True,
                               'weight': 1, 'credential': {'secretAccessKey': 'masked'}, 'apiKeyMasked': 'masked'}]}
        snapshot = copy.deepcopy(actual)
        body = provider_endpoint_update(actual, {'kind': 'awsRegion', 'region': 'eu-west-2'}, 'Bedrock London')
        self.assertEqual(actual, snapshot)
        self.assertEqual(body['providerId'], actual['providerId'])
        self.assertEqual(body['models'][0]['uuid'], 'model-uuid')
        self.assertEqual(body['apiKeys'][0]['id'], 'credential-id')
        self.assertNotIn('credential', body['apiKeys'][0])
        self.assertNotIn('healthStatus', body['models'][0])
        self.assertEqual(body['updatedAt'], 'revision-1')
        refreshed = provider_endpoint_update(actual, {'kind': 'awsRegion', 'region': 'eu-west-2'},
                                             'Bedrock London', {'name': 'existing-key',
                                             'credential': {'kind': 'awsSigV4', 'accessKeyId': 'test-id', 'secretAccessKey': 'test-secret'}})
        self.assertEqual(refreshed['apiKeys'][0]['id'], 'credential-id')
        self.assertEqual(refreshed['apiKeys'][0]['credential']['kind'], 'awsSigV4')
        self.assertEqual(actual, snapshot)
        with self.assertRaises(RestoreError):
            provider_endpoint_update(actual, {'kind': 'awsRegion', 'region': 'eu-west-2'},
                                     'Bedrock London', {'name': 'unrelated-key', 'credential': {}})

    def test_regional_catalog_rejects_models_only_present_in_portal_catalog(self):
        credentials = {'BEDROCK_ACCESS_KEY_ID': 'test-access', 'BEDROCK_SECRET_ACCESS_KEY': 'test-secret'}
        results = [MagicMock(returncode=0, stdout=json.dumps({'modelSummaries': [{'modelId': 'amazon.nova-2-lite-v1:0'}]})),
                   MagicMock(returncode=0, stdout=json.dumps({'inferenceProfileSummaries': [{'inferenceProfileId': 'global.amazon.nova-2-lite-v1:0'}]}))]
        with patch('provision_demo.subprocess.run', side_effect=results):
            with self.assertRaisesRegex(RestoreError, 'unavailable in eu-north-1'):
                validate_bedrock_region(credentials, 'eu-north-1', [
                    {'public_name': 'nova-2-lite', 'model_id': 'global.amazon.nova-2-lite-v1:0'},
                    {'public_name': 'gemma-3-12b', 'model_id': 'google.gemma-3-12b-it'}])

    def test_effective_workspace_roles_do_not_replace_stored_org_role(self):
        for role in ('workspace_member', 'workspace_admin'):
            self.assertEqual(organization_role({'orgRole': role, 'orgRoleStored': 'org_member'}), 'org_member')
            self.assertEqual(organization_role({'orgRole': role}), 'org_member')
        for role in ('super_admin', 'org_admin', 'org_admin_viewer'):
            self.assertEqual(organization_role({'orgRole': role}), role)
        self.assertEqual(organization_role({'orgRole': 'workspace_member', 'orgRoleStored': 'org_admin'}), 'org_admin')

    def test_member_role_with_null_permission_profile_after_assignment_and_resume(self):
        anna = self.plan['users'][0]
        email = anna['email']
        user = {'id': 'anna', 'email': email, 'orgRole': 'org_member'}
        assigned = dict(user, roleId='role', permissionProfileId=None)
        role = {'id': 'role', 'permissionProfileId': None, 'accessProfileIds': ['profile']}
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(dict(self.plan, users=[anna]), MagicMock(), Path(folder) / 'state')
            p.admin = 'admin'
            p.users[email] = 'anna'
            p.state['users'][email] = {'invitation_id': 'invite'}
            p.detail = MagicMock(side_effect=[user, assigned, role])
            p.ensure = MagicMock(side_effect=[{'id': 'profile'}, role])
            p.virtual_key_access = MagicMock(return_value=[{'keys': [{'name': 'eu-north-1-key'}]}])
            p.groups = {'smart-chat': 'smart'}
            p.assign_owner_access('anna-invoice-assistant', email, ['sonnet'], ['smart-chat'])
            self.assertIsNone(p.ensure.call_args.args[1]['permissionProfileId'])
            p.c.request.reset_mock()
            p.c.request.side_effect = [[assigned], role]
            del p.detail
            p.create_users()
            self.assertEqual([call.args[0] for call in p.c.request.call_args_list], ['GET', 'GET'])

    def test_member_role_requires_matching_id_and_explicit_permission_field(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, MagicMock(), Path(folder) / 'state')
            user = {'roleId': 'role', 'orgRole': 'org_member'}
            for role in ({'id': 'role'}, {'id': 'wrong', 'permissionProfileId': None},
                         {'id': 'role', 'permissionProfileId': 'org-admin'},
                         {'id': 'role', 'permissionProfileId': ''}):
                p.c.request.return_value = role
                with self.subTest(role=role), self.assertRaises(RestoreError):
                    p.verify_user_role(user, self.plan['users'][0])
            p.c.request.return_value = {'id': 'role', 'permissionProfileId': None}
            with self.assertRaises(RestoreError):
                p.verify_user_role(dict(user, orgRole='org_admin_viewer'), self.plan['users'][-1])

    def test_resume_verifies_viewer_profile_without_reinviting_or_changing_role(self):
        plan = copy.deepcopy(self.plan)
        david = next(u for u in plan['users'] if u['org_role'] == 'org_admin_viewer')
        plan['users'] = [david]
        row = {'id': 'existing', 'email': david['email'], 'orgRole': 'org_member',
               'orgRoleStored': 'org_member', 'roleId': 'viewer-role'}
        role = {'id': 'viewer-role', 'permissionProfileId': 'org-viewer'}
        client = MagicMock()
        client.request.side_effect = lambda method, path: {
            ('GET', '/api/v1/admin/users'): [row],
            ('GET', '/api/v1/admin/roles/viewer-role'): role,
        }[method, path]
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(plan, client, Path(folder) / 'private.json')
            p.create_users()
            self.assertEqual(p.users[david['email']], 'existing')
            row['permissionProfileId'] = 'org-viewer'
            p.create_users()
            for profile in ('org-member', 'org-admin', 'org-super-admin', 'custom'):
                with self.subTest(profile=profile), self.assertRaises(RestoreError):
                    p.verify_user_role({**row, 'permissionProfileId': profile}, david)
            with self.assertRaises(RestoreError):
                p.verify_user_role({**row, 'permissionProfileOverride': 'org-admin'}, david)
            with self.assertRaises(RestoreError):
                p.verify_user_role({'orgRole': 'org_member'}, david)

    def test_resume_accepts_workspace_members_but_refuses_changed_org_roles(self):
        plan = copy.deepcopy(self.plan)
        plan['users'] = [plan['users'][0]]

        class Client:
            role = 'org_member'

            def request(self, method, path, body=None):
                self_test.assertEqual((method, path), ('GET', '/api/v1/admin/users'))
                return [{'id': 'anna-id', 'email': 'anna@fortidemo.ch',
                         'orgRole': 'workspace_member', 'orgRoleStored': self.role}]

        self_test = self
        with tempfile.TemporaryDirectory() as folder:
            client = Client()
            p = Provisioner(plan, client, Path(folder) / 'private.json')
            p.create_users()
            self.assertEqual(p.users['anna@fortidemo.ch'], 'anna-id')
            client.role = 'org_admin'
            with self.assertRaisesRegex(RestoreError, 'User role verification failed'):
                p.create_users()

    def test_reject_duplicate_admin_before_any_writes(self):
        validate(self.plan)
        self.plan['workspaces'][2].pop('workspace_owner')
        with self.assertRaisesRegex(RestoreError, 'system administrator.*Finance and Marketing'):
            validate(self.plan)

    def test_marketing_does_not_reuse_finance_owner_or_promote_clara(self):
        ws = self.plan['workspaces'][2]
        self.plan['workspaces'] = [ws]
        with tempfile.TemporaryDirectory() as folder:
            client = MagicMock()
            p = Provisioner(self.plan, client, Path(folder) / 'private.json')
            p.admin = 'finance-owner'
            p.users[ws['user']] = 'clara'
            p.groups['budget-chat'] = 'budget'
            p.access = MagicMock(return_value=[])
            p.ensure = MagicMock(side_effect=[{'id': 'marketing'}, {'id': 'campaign'}])
            member = {'id': 'clara', 'permissionProfileId': 'workspace-member'}
            p.collection = MagicMock(side_effect=[[], [member], [member]])
            p.configure_workspaces()
            p.ensure_workspace_member('marketing', ws['user'])
            self.assertEqual([c.args[0] for c in p.collection.call_args_list],
                             ['/api/v1/admin/workspaces/marketing/members'] * 3)
            body = p.ensure.call_args_list[0].args[1]
            self.assertEqual(body['admins'], [])
            self.assertEqual((body['budget'], body['rpm']), (10, 5))
            client.request.assert_called_once_with('POST', '/api/v1/workspaces/marketing/members',
                                                   {'userIds': ['clara'], 'profileId': 'workspace-member',
                                                    'profileOf': {'clara': 'workspace-member'}})

    def test_workspace_membership_rejects_owner_and_failed_reads_without_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            client = MagicMock()
            p = Provisioner(self.plan, client, Path(folder) / 'private.json')
            p.users['clara'] = 'uid'
            p.collection = MagicMock(side_effect=[[{'id': 'uid', 'role': 'workspace_admin'}],
                                                  RestoreError('HTTP 403')])
            for reason in ('Unexpected workspace privileges', '403'):
                with self.assertRaisesRegex(RestoreError, reason):
                    p.ensure_workspace_member('marketing', 'clara')
            client.request.assert_not_called()

    def test_resume_finance_creates_only_missing_project_then_verifies_it(self):
        ws = self.plan['workspaces'][0]
        self.plan['workspaces'] = [ws]
        workspace = {'id': 'finance', 'workspaceName': 'Finance', 'description': 'Finance demo team',
                     'admins': [{'id': 'admin'}], 'budget': 50, 'budgetCycle': 'monthly',
                     'tpm': None, 'rpm': ws.get('rpm'), 'providerAccess': [], 'defaultKeyBindings': [],
                     'modelGroups': [{'id': 'smart'}]}
        projects = []
        expected = {'name': 'Invoice Assistant', 'description': 'Invoice Assistant',
                    'workspaceId': 'finance', 'budget': None, 'policyIds': []}

        def request(method, path, body=None):
            if method == 'POST':
                self.assertEqual(path, '/api/v1/admin/projects')
                self.assertEqual(body, expected)
                projects.append(dict(body, id='invoice'))
                return projects[0]
            self.assertEqual(method, 'GET')
            if path == '/api/v1/admin/projects/invoice':
                return projects[0]
            return {'/api/v1/admin/workspaces': [workspace],
                    '/api/v1/admin/workspaces/finance': workspace,
                    '/api/v1/admin/workspaces/finance/members': [{'id': 'anna'}],
                    '/api/v1/admin/projects': projects}[path]

        with tempfile.TemporaryDirectory() as folder:
            client = MagicMock()
            client.request.side_effect = request
            p = Provisioner(self.plan, client, Path(folder) / 'private.json')
            p.admin = 'admin'
            p.users[ws['user']] = 'anna'
            p.groups['smart-chat'] = 'smart'
            p.access = MagicMock(return_value=[])
            p.configure_workspaces()
            p.configure_workspaces()
            self.assertEqual(len(projects), 1)
            self.assertEqual(ws['_project_id'], 'invoice')
            projects[0]['workspaceId'] = 'wrong'
            with self.assertRaisesRegex(RestoreError, 'workspaceId'):
                p.configure_workspaces()

    def test_model_grants_are_separated_by_provider_and_project_has_no_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, None, Path(folder) / 'private.json')
            p.providers = {'north': {'name': 'North'}, 'outage': {'name': 'Outage'}}
            p.models = {n: {'uuid': n, 'modelId': n, 'publicName': n, 'providerId': pid}
                        for n, pid in [('sonnet', 'north'), ('frankfurt', 'outage')]}
            grants = p.access(['sonnet', 'frankfurt'], False)
            self.assertEqual({g['providerId'] for g in grants}, {'north', 'outage'})
            self.assertTrue(all(not g['allModels'] and 'allKeys' not in g for g in grants))
            self.assertTrue(all(m['enabled'] for g in grants for m in g['models']))
            self.assertEqual(len(p.access(['sonnet'])), 1)

    def test_scoped_key_bindings_never_copy_credentials_or_grant_all_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, None, Path(folder) / 'private.json')
            keys = [{'id': 'active', 'name': 'one', 'enabled': True, 'credential': 'private'},
                    {'id': 'inactive', 'name': 'two', 'enabled': False}]
            p.providers = {'north': {'name': 'North', 'apiKeys': keys}}
            p.models = {'model': {'providerId': 'north', 'uuid': '1', 'modelId': 'm', 'publicName': 'model'}}
            workspace, = p.virtual_key_access(['model'], 'finance')
            self.assertFalse(workspace['allKeys'])
            self.assertTrue(workspace['workspaceDefaultKeys'])
            self.assertEqual(workspace['keys'], [])
            global_grant, = p.virtual_key_access(['model'], None)
            self.assertFalse(global_grant['allKeys'])
            self.assertNotIn('workspaceDefaultKeys', global_grant)
            self.assertEqual(global_grant['keys'], [{'id': 'active', 'name': 'one', 'enabled': True}])
            self.assertTrue(p.access(['model'])[0]['allKeys'])
            keys[0]['enabled'] = False
            with self.assertRaisesRegex(RestoreError, 'No enabled credential'):
                p.virtual_key_access(['model'], 'finance')

    def test_resume_verifies_resolved_workspace_credentials_without_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, MagicMock(), Path(folder) / 'private.json')
            p.users = {'anna': 'user'}
            p.providers = {'north': {'name': 'North', 'apiKeys': [{'enabled': True, 'id': 'active'}]}}
            p.models = {'model': {'providerId': 'north', 'uuid': '1', 'modelId': 'm', 'publicName': 'model'}}
            p.workspace_defaults = {'finance': {'north': ['active']}}
            p.state['virtual_keys']['invoice'] = {'id': 'existing', 'secretKey': 'saved'}
            grant, = p.virtual_key_access(['model'], 'finance')
            actual = dict(id='existing', keyName='invoice', keyType='user', scope='workspace',
                          modelGroups=[], rpm=None, providerAccess=[grant])
            p.c.request.side_effect = lambda method, path: {
                ('GET', '/api/v1/admin/virtual-keys'): [actual],
                ('GET', '/api/v1/admin/virtual-keys/existing'): actual,
            }[method, path]
            args = ('invoice', 'anna', ['model'], [], 'finance')
            p.create_key(*args)
            active = {'id': 'active', 'name': 'display label', 'enabled': True}
            grant.update(workspaceDefaultKeys=False, keys=[active])
            p.create_key(*args)
            for change in (dict(keys=[]), dict(keys=[dict(active, id='other')]),
                           dict(keys=[dict(active, enabled=False)]), dict(keys=[active, active]),
                           dict(allKeys=True), dict(allModels=True), dict(models=[])):
                actual['providerAccess'] = [dict(grant, **change)]
                with self.subTest(change=change), self.assertRaises(RestoreError):
                    p.create_key(*args)
            actual['providerAccess'] = [grant]
            p.workspace_defaults.clear()
            with self.assertRaisesRegex(RestoreError, 'No verified workspace credentials'):
                p.create_key(*args)
            self.assertFalse(p.path.exists())

    def test_global_key_compares_credential_identity_and_enabled_state(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, None, Path(folder) / 'private.json')
            key = dict(id='active', name='provider label', enabled=True)
            grant = dict(providerId='north', allKeys=False, keys=[key])
            body = dict(keyName='demo', keyType='user', scope='global', modelGroups=[],
                        rpm=None, providerAccess=[grant])
            actual = copy.deepcopy(body)
            credential = actual['providerAccess'][0]['keys'][0]
            credential['name'] = 'display label'
            p.verify_key(body, actual)
            credential['id'] = 'other'
            with self.assertRaises(RestoreError):
                p.verify_key(body, actual)

    def test_one_time_secret_saved_before_verification_failure(self):
        class Client:
            def request(self, method, path, body=None):
                if method == 'POST':
                    return {'id': 'key-id', 'secretKey': 'test-secret'}
                if path.endswith('/key-id'):
                    raise RestoreError('verification unavailable')
                return []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'private.json'
            p = Provisioner(self.plan, Client(), path)
            p.users = {'anna@fortidemo.ch': 'anna-id'}
            p.models, p.groups = {}, {}
            with self.assertRaises(RestoreError):
                p.create_key('anna-key', 'anna@fortidemo.ch', [], [], workspace='finance-id')
            self.assertEqual(json.loads(path.read_text())['virtual_keys']['anna-key']['secretKey'], 'test-secret')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_partial_restore_only_defers_absent_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, None, Path(folder) / 'private.json')
            planned = {'anna-invoice-assistant', 'ben-code-review', 'clara-campaign-writer',
                       'david-demo-models'}
            self.assertEqual(p.pending_keys([]), planned)
            name = 'anna-invoice-assistant'
            live = [{'keyName': name, 'id': 'live'}]
            with self.assertRaisesRegex(RestoreError, 'refusing rotation'):
                p.pending_keys(live)
            saved = {'id': 'previous', 'secretKey': 'test'}
            p.state['virtual_keys'][name] = saved
            with self.assertRaisesRegex(RestoreError, 'refusing reuse'):
                p.pending_keys(live)
            saved['id'] = 'live'
            self.assertEqual(p.pending_keys(live), planned - {name})
            self.assertFalse(p.path.exists())

    def test_existing_keys_without_local_secrets_are_never_rotated(self):
        class Client:
            def request(self, method, path, body=None):
                self_test.assertEqual(method, 'GET')
                return [{'id': 'existing', 'keyName': 'anna-key'}]
        self_test = self
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, Client(), Path(folder) / 'private.json')
            with self.assertRaises(RestoreError):
                p.create_key('anna-key', 'anna@fortidemo.ch', [], [])

    def test_routing_creation_and_resume_use_collection_get_only(self):
        class Client:
            def __init__(self):
                self.rows = []
                self.writes = 0

            def request(self, method, path, body=None):
                self_test.assertEqual(path, '/api/v1/model-groups')
                if method == 'POST':
                    self.writes += 1
                    self.rows.append(dict(body, id='group-id'))
                    return self.rows[-1]
                self_test.assertEqual(method, 'GET')
                return self.rows

        self_test = self
        with tempfile.TemporaryDirectory() as folder:
            client = Client()
            p = Provisioner(self.plan, client, Path(folder) / 'private.json')
            body = {'name': 'smart-chat', 'strategy': 'ordered', 'members': []}
            self.assertEqual(p.ensure('/api/v1/model-groups', body)['id'], 'group-id')
            self.assertEqual(p.ensure('/api/v1/model-groups', body)['id'], 'group-id')
            self.assertEqual(client.writes, 1)

    def test_fallback_verification_uses_collection(self):
        class Client:
            def request(self, method, path, body=None):
                self_test.assertEqual((method, path), ('GET', '/api/v1/model-fallbacks'))
                return [{'id': 'fallback-id', 'isEnabled': True}]
        self_test = self
        with tempfile.TemporaryDirectory() as folder:
            p = Provisioner(self.plan, Client(), Path(folder) / 'private.json')
            self.assertTrue(p.detail('/api/v1/model-fallbacks', 'fallback-id')['isEnabled'])

    def test_anonymous_registration_does_not_request_authenticated_csrf_token(self):
        client = MagicMock(base='https://gateway.test', timeout=30)
        client.opener.open.return_value.__enter__.return_value.read.return_value = b'{}'
        for action in ('identify', 'accept'):
            invitation_post(client, 'invitation-id', action, {'email': 'anna@fortidemo.ch'})
        self.assertEqual(client.opener.open.call_count, 2)
        paths = [call.args[0].full_url for call in client.opener.open.call_args_list]
        self.assertEqual(paths, ['https://gateway.test/api/v1/invitations/invitation-id/identify',
                                 'https://gateway.test/api/v1/invitations/invitation-id/accept'])
        client.request.assert_not_called()

    def test_registration_helper_rejects_other_routes(self):
        client = MagicMock()
        with self.assertRaises(RestoreError):
            invitation_post(client, 'invitation-id', 'delete', {})
        client.opener.open.assert_not_called()


if __name__ == '__main__':
    unittest.main()
