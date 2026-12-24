import unittest

from restore_config import compile_config, RestoreError


class KeyPolicyTests(unittest.TestCase):
    def config(self):
        return {
            'connection': {'username': 'admin'},
            'workspaces': [{'name': 'Workspace', 'providers': []}],
            'policies': [
                {'name': 'Workspace policy', 'workspaces': ['Workspace'], 'providers': []},
                {'name': 'Organization policy', 'apply_to_organization': True, 'providers': []},
                {'name': 'Direct policy', 'providers': []},
            ],
            'virtual_keys': [{'name_prefix': 'Key', 'workspace': 'Workspace', 'providers': [],
                              'policies': ['Workspace policy', 'Organization policy', 'Direct policy']}],
        }

    def test_only_direct_policies_are_assigned_to_key(self):
        steps = compile_config(self.config())['steps']
        key = next(s for s in steps if s['kind'] == 'create_key')
        self.assertEqual(key['body']['policyIds'], [{'id': {'$ref': 'policy:Direct policy'}}])
        self.assertEqual(key['inherited_policy_ids'], [
            {'$ref': 'policy:Organization policy'}, {'$ref': 'policy:Workspace policy'}])
        policy = next(s for s in steps if s.get('ref') == 'policy:Workspace policy')
        self.assertEqual(policy['body']['assignedWorkspaceIds'], [{'$ref': 'workspace:Workspace'}])

    def test_unknown_policy_still_fails_validation(self):
        raw = self.config()
        raw['virtual_keys'][0]['policies'].append('Missing')
        with self.assertRaises(RestoreError):
            compile_config(raw)
