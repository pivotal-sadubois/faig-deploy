import copy
import json
import unittest

from legacy.gateway_cors import ACTION, LISTENER, PREFIX, desired_ingress, parse_attributes
from restore_config import RestoreError


class GatewayCorsTests(unittest.TestCase):
    def ingress(self):
        return {'metadata': {'annotations': {
            PREFIX + 'listen-ports': '[{"HTTPS":443}]',
            LISTENER: 'routing.http.response.server.enabled=false'}},
            'spec': {'ingressClassName': 'alb', 'rules': [
                {'host': 'admin.example.com', 'http': {'paths': [
                    {'path': '/ai', 'pathType': 'Prefix', 'backend': {
                        'service': {'name': 'llm-gateway', 'port': {'number': 8080}}}},
                    {'path': '/api/', 'pathType': 'Prefix', 'backend': {
                        'service': {'name': 'api', 'port': {'number': 8000}}}}]}}]}}

    def test_narrow_preflight_and_preserved_routes_and_idempotency(self):
        original = self.ingress()
        snapshot = copy.deepcopy(original)
        desired = desired_ingress(original, 'admin.example.com', 'https://webui.example.com')
        self.assertEqual(original, snapshot)
        self.assertEqual(desired['spec']['rules'][0]['http']['paths'][1:], original['spec']['rules'][0]['http']['paths'])
        annotations = desired['metadata']['annotations']
        values = parse_attributes(annotations[LISTENER])
        self.assertEqual(values['routing.http.response.server.enabled'], 'false')
        self.assertEqual(values['routing.http.response.access_control_allow_origin.header_value'], 'https://webui.example.com')
        self.assertEqual(values['routing.http.response.access_control_allow_headers.header_value'], 'Authorization,Content-Type')
        self.assertEqual(values['routing.http.response.access_control_allow_credentials.header_value'], '')
        conditions = json.loads(annotations[PREFIX + 'conditions.' + ACTION])
        self.assertEqual(conditions[0]['httpRequestMethodConfig']['values'], ['OPTIONS'])
        self.assertEqual(conditions[1]['httpHeaderConfig']['values'], ['https://webui.example.com'])
        self.assertEqual(desired_ingress(desired, 'admin.example.com', 'https://webui.example.com'), desired)

    def test_refuse_shared_ingress_wrong_host_or_existing_other_origin(self):
        for kind in ('shared', 'wrong-host', 'other-origin'):
            ingress = self.ingress()
            if kind == 'shared':
                ingress['metadata']['annotations'][PREFIX + 'group.name'] = 'shared'
            elif kind == 'wrong-host':
                ingress['spec']['rules'][0]['host'] = 'other.example.com'
            else:
                ingress['metadata']['annotations'][LISTENER] = 'routing.http.response.access_control_allow_origin.header_value=https://other.example.com'
            with self.assertRaises(RestoreError):
                desired_ingress(ingress, 'admin.example.com', 'https://webui.example.com')


if __name__ == '__main__':
    unittest.main()
