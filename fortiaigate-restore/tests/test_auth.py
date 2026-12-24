import io
import json
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

from restore_config import Client, RestoreError


class AuthenticationTests(unittest.TestCase):
    def client(self):
        return Client({'base_url': 'http://gateway.test', 'timeout_seconds': 5})

    def test_license_denial_is_actionable(self):
        client = self.client()
        body = {'error': 'Operation is forbidden: the deployment licence does not permit this request'}
        client.opener.open = Mock(side_effect=HTTPError(
            client.base, 403, 'Forbidden', {}, io.BytesIO(json.dumps(body).encode())))
        with self.assertRaisesRegex(RestoreError, 'Activate a valid license'):
            client.request('GET', '/api/v1/admin/users')
        self.assertEqual(client.opener.open.call_count, 1)

    def test_validation_field_without_echoing_error_or_retrying_post(self):
        client = self.client()
        client.csrf = 'token'
        body = {'field': 'providerAccess[0].keys', 'error': 'private-input'}
        client.opener.open = Mock(side_effect=HTTPError(
            client.base, 422, 'Invalid', {}, io.BytesIO(json.dumps(body).encode())))
        with self.assertRaisesRegex(RestoreError, 'Rejected field: providerAccess') as caught:
            client.request('POST', '/api/v1/admin/virtual-keys', {'providerAccess': []})
        self.assertNotIn('private-input', str(caught.exception))
        client.opener.open.assert_called_once()

    def test_unknown_denial_does_not_echo_server_secrets(self):
        client = self.client()
        client.opener.open = Mock(side_effect=HTTPError(
            client.base, 403, 'Forbidden', {}, io.BytesIO(b'{"error":"secret-password"}')))
        with self.assertRaises(RestoreError) as caught:
            client.request('GET', '/api/v1/admin/users')
        self.assertIn('Access denied', str(caught.exception))
        self.assertNotIn('secret-password', str(caught.exception))

    def test_non_admin_stops_before_preflight(self):
        client = self.client()
        client.request = Mock(side_effect=[{'csrf_token': 'token'}, {'role': 'member'}])
        with self.assertRaisesRegex(RestoreError, 'requires a super_admin'):
            client.login('admin', 'password')
        self.assertEqual(client.request.call_count, 2)

    def test_super_admin_login_keeps_csrf_token(self):
        client = self.client()
        client.request = Mock(side_effect=[{'csrf_token': 'token'}, {'role': 'super_admin'}])
        self.assertEqual(client.login('admin', 'password')['role'], 'super_admin')
        self.assertEqual(client.csrf, 'token')


if __name__ == '__main__':
    unittest.main()
