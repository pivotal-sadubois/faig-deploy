#!/usr/bin/env python3
"""Restore a declarative FortiAIGate configuration. Defaults to an offline plan."""
import argparse
import copy
import datetime as dt
import getpass
import http.cookiejar
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

from restore_state import LEGACY_PLAN, state_file


class RestoreError(Exception):
    pass


def items(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and isinstance(value.get('items'), list):
        if value.get('total', len(value['items'])) > len(value['items']):
            raise RestoreError('Truncated collection: refusing an ambiguous restore')
        return value['items']
    raise RestoreError('Unexpected collection response')


def backup_path(directory, filename):
    """Keep existing rollback snapshots and store new ones under backups/."""
    directory = Path(directory)
    if Path(filename).name != filename:
        raise RestoreError('Invalid backup filename')
    previous = directory / filename
    if previous.exists():
        return previous
    folder = directory / 'backups'
    if folder.is_symlink():
        raise RestoreError('Refusing to write backups through a symbolic link')
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / filename


def save_private(path, value):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.faig-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def keychain_target(app, base, username):
    """Bind each Keychain lookup to the exact HTTPS target and login."""
    base = base.rstrip('/')
    url = urllib.parse.urlsplit(base)
    if (url.scheme != 'https' or not url.hostname or url.username is not None
            or url.query or url.fragment or not username):
        raise RestoreError('Saved admin passwords require an HTTPS target and account')
    return {'service': f'faig-deploy/{app}/{base}', 'account': username}


def save_admin_passwords(targets):
    """Let macOS prompt directly. Only the lookup references go on disk."""
    if sys.platform != 'darwin' or not sys.stdin.isatty():
        raise RestoreError('Run password setup in an interactive macOS terminal')
    path = Path.home() / '.faig' / 'faig_password'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise RestoreError('Refusing to replace a password file symlink')
    if path.exists():
        existing = json.loads(path.read_text())
        if not isinstance(existing, dict) or existing.get('format') != 'faig-keychain-v1':
            raise RestoreError('Unrecognized password file. Refusing to overwrite it.')
    refs = {app: keychain_target(app, base, user) for app, base, user in targets}
    for app, ref in refs.items():
        print(f"Enter the {app} password for {ref['account']} ({ref['service']})", flush=True)
        # Keep -w last so security prompts without putting passwords in argv.
        result = subprocess.run(['/usr/bin/security', 'add-generic-password', '-U',
                                 '-s', ref['service'], '-a', ref['account'], '-w'])
        if result.returncode:
            raise RestoreError('Keychain setup failed for ' + app)
    save_private(path, {'format': 'faig-keychain-v1', 'targets': refs})
    print('Admin passwords stored in macOS Keychain. References saved to', path)


def admin_password(app, base, username):
    """Use only a matching local registration, otherwise prompt as before."""
    path = Path.home() / '.faig' / 'faig_password'
    prompt = app + ' admin password (not saved): '
    if sys.platform != 'darwin' or not path.exists():
        return getpass.getpass(prompt)
    if path.is_symlink() or not path.is_file():
        raise RestoreError('Invalid Keychain reference file')
    data = json.loads(path.read_text())
    if (not isinstance(data, dict) or data.get('format') != 'faig-keychain-v1'
            or not isinstance(data.get('targets'), dict)):
        raise RestoreError('Invalid Keychain references. Run provision_demo.py --save-passwords')
    ref = keychain_target(app, base, username)
    if data['targets'].get(app) != ref:
        return getpass.getpass(prompt)
    result = subprocess.run(['/usr/bin/security', 'find-generic-password',
                             '-s', ref['service'], '-a', username, '-w'],
                            capture_output=True, text=True)
    if result.returncode == 44:  # Item was removed from the login keychain.
        return getpass.getpass(prompt)
    if result.returncode or not result.stdout.rstrip('\n'):
        raise RestoreError('Cannot read ' + app + ' password from macOS Keychain')
    return result.stdout.removesuffix('\n')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, connection):
        self.base = connection['base_url'].rstrip('/')
        url = urllib.parse.urlsplit(self.base)
        if url.scheme not in ('http', 'https') or not url.netloc or url.username or url.query or url.fragment:
            raise RestoreError('Invalid base_url')
        self.timeout = connection['timeout_seconds']
        self.csrf = None
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect())

    def request(self, method, path, body=None, *, workspace_id=None):
        if not path.startswith('/api/v1/') or '?' in path or '#' in path:
            raise RestoreError('Invalid API path')
        if workspace_id is not None:
            if method != 'GET' or not re.fullmatch(r'/api/v1/admin/virtual-keys/owners/[\w-]+/resources', path):
                raise RestoreError('Invalid owner resource query')
            path += '?' + urllib.parse.urlencode({'workspaceId': workspace_id})
        if method not in ('GET', 'POST', 'PUT', 'PATCH'):
            raise RestoreError('Deletes are not supported')
        headers = {'Accept': 'application/json', 'Content-Type': 'application/json'}
        if method != 'GET' and path != '/api/v1/login':
            if not self.csrf:
                self.csrf = self.request('GET', '/api/v1/csrf-token')['csrf_token']
            headers['X-CSRF-Token'] = self.csrf
        payload = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=payload, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            # Report validation locations/types, never echoed request inputs.
            details = []
            try:
                response_body = json.loads(error.read())
                # FortiAIGate 8.0.3 also returns a top-level field and free-form error.
                # Only report a recognized request field, never the rejected value.
                field = response_body.get('field')
                if error.code == 422 and isinstance(field, str) and isinstance(body, dict):
                    root = re.split(r'[.\[]', field, maxsplit=1)[0]
                    if root in body and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', root):
                        details.append('Rejected field: ' + root)
                # Only expose recognized server messages: arbitrary error text
                # may contain credentials or echoed request bodies.
                if error.code == 403:
                    reason = response_body.get('error', response_body.get('detail'))
                    if reason == 'Operation is forbidden: the deployment licence does not permit this request':
                        details.append('Deployment license does not permit this request. '
                                       'Activate a valid license in the portal Licenses page, then run --check')
                    else:
                        details.append('Access denied. Check the account super_admin role and '
                                       'deployment license in the portal')
                for issue in response_body.get('detail', []):
                    if isinstance(issue, dict):
                        location = '.'.join(str(part) for part in issue.get('loc', []))
                        issue_type = issue.get('type', 'validation error')
                        details.append(location + ' (' + str(issue_type) + ')')
            except (ValueError, TypeError, AttributeError):
                pass
            suffix = ': ' + '; '.join(details) if details else ''
            raise RestoreError(f'{method} {path}: HTTP {error.code}{suffix}; stopped without retrying writes') from None

    def login(self, username, password):
        result = self.request('POST', '/api/v1/login', {'username': username, 'password': password})
        if isinstance(result, dict):
            self.csrf = result.get('csrf_token')
        user = self.request('GET', '/api/v1/user')
        if not isinstance(user, dict) or user.get('role') != 'super_admin':
            raise RestoreError('Restore requires a super_admin account. Check connection.username '
                               'and the account role in the portal; no configuration was written')
        return user


def subset(expected, actual, where='response'):
    """Compare writable fields while tolerating server-enriched read responses."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise RestoreError(f'Verification failed at {where}')
        for key, value in expected.items():
            if key == 'models' and expected.get('allModels'):
                continue
            if key == 'keys' and (expected.get('allKeys') or expected.get('workspaceDefaultKeys')):
                continue
            if key not in actual:
                raise RestoreError(f'Verification missing {where}.{key}')
            # Workspace writes require a cycle, but reads may normalize it to
            # null when budget is unlimited. A cycle has no effect in that case.
            if (key == 'budgetCycle' and 'budget' in expected
                    and expected['budget'] is None and actual.get('budget') is None
                    and actual[key] is None):
                continue
            subset(value, actual[key], where + '.' + key)
    elif isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            raise RestoreError(f'Verification list length mismatch at {where}')
        # Matching does not depend on the server preserving array order.
        remaining = list(actual)
        for wanted in expected:
            for index, candidate in enumerate(remaining):
                try:
                    subset(wanted, candidate, where + '[]')
                    remaining.pop(index)
                    break
                except RestoreError:
                    continue
            else:
                raise RestoreError(f'Verification list entry mismatch at {where}')
    elif expected != actual:
        raise RestoreError(f'Verification value mismatch at {where}')


class Restorer:
    def __init__(self, config, client, secret_path):
        self.config, self.client, self.secret_path = config, client, Path(secret_path)
        self.refs = {}
        self.secrets = json.loads(self.secret_path.read_text()) if self.secret_path.exists() else {}
        self.cache = {}
        self.aws_credentials = None

    def resolve(self, value):
        if isinstance(value, dict):
            if set(value) == {'$ref'}:
                if value['$ref'] not in self.refs:
                    raise RestoreError('Unresolved reference: ' + value['$ref'])
                return self.refs[value['$ref']]
            if set(value) == {'$aws_file'}:
                if self.aws_credentials is None:
                    self.aws_credentials = read_aws_credentials(self.config['aws_credentials_file'])
                return self.aws_credentials[value['$aws_file']]
            return {key: self.resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        return value

    def read(self, path):
        if path not in self.cache:
            self.cache[path] = self.client.request('GET', path)
        return self.cache[path]

    def find(self, step, collection):
        wanted = step['body'][step['match_field']]
        found = [row for row in items(collection) if row.get(step['match_field']) == wanted]
        for key, value in step.get('match_constraints', {}).items():
            found = [row for row in found if row.get(key) == value]
        if step.get('match_scope'):
            try:
                scope = self.resolve(step['match_scope'])
            except RestoreError:
                return None  # Parent workspace will be created by this run.
            found = [row for row in found if
                     (row.get('workspace') or {}).get('id') == scope.get('workspaceId')]
        if len(found) > 1:
            raise RestoreError('Multiple matches for ' + step['ref'])
        return found[0] if found else None

    def preflight(self):
        # Check destination and all required secrets before the first config write.
        for step in self.config['steps']:
            kind = step['kind']
            if kind == 'bind_user':
                rows = items(self.read('/api/v1/admin/users'))
                matches = [row for row in rows if row['email'].lower() == step['email'].lower()]
                if len(matches) != 1 or matches[0]['orgRole'] != step['required_role']:
                    raise RestoreError('Bootstrap the required target admin first: ' + step['email'])
                self.refs[step['ref']] = matches[0]['id']
            elif kind == 'provider':
                pid = step['body']['providerId']
                providers = items(self.read('/api/v1/admin/ai-providers'))
                old = next((row for row in providers if row['providerId'] == pid), None)
                old = self.read('/api/v1/admin/ai-providers/' + quote(pid)) if old else None
                for key in step['body']['apiKeys']:
                    self.resolve(key['credential'])
                if old:
                    self.bind_provider(old)
            elif kind == 'upsert':
                old = self.find(step, self.read(step['collection']))
                if old:
                    if step.get('secret_response_field') and any(
                            old.get(key) != step['body'][key] for key in ('keyType', 'scope')):
                        raise RestoreError('Existing virtual key has incompatible type/scope')
                    self.refs[step['ref']] = old[step['id_field']]
        license_state = self.read('/api/v1/licenses')
        if self.config['requires_scanning'] and not license_state.get('scanningEnabled'):
            raise RestoreError('Target scanning license must be activated before restoring guardrails')
        print('Preflight passed: identities, scanning license and credentials file checked.')

    def bind_provider(self, provider):
        pid = provider['providerId']
        self.refs['provider:' + pid] = pid
        for key in provider['apiKeys']:
            self.refs['credential:' + pid + ':' + key['name']] = key['id']
        for model in provider['models']:
            self.refs['model:' + pid + ':' + model['modelId']] = model['uuid']

    def provider(self, step):
        body = copy.deepcopy(step['body'])
        path = '/api/v1/admin/ai-providers'
        pid = body['providerId']
        providers = items(self.client.request('GET', path))
        exists = any(row['providerId'] == pid for row in providers)
        old = self.client.request('GET', path + '/' + quote(pid)) if exists else None
        if old:
            body['updatedAt'] = old['updatedAt']
        for key in body['apiKeys']:
            existing = next((k for k in old['apiKeys'] if k['name'] == key['name']), None) if old else None
            if existing:
                key['id'] = existing['id']
            key['credential'] = self.resolve(key['credential'])
        if old:
            for model in body['models']:
                existing = next((m for m in old['models'] if m['modelId'] == model['modelId']), None)
                if existing:
                    model['uuid'] = existing['uuid']
                    model.pop('catalogModelId', None)
            # Provider PUT replaces these arrays; keep entries not named in YAML.
            key_names = {key['name'] for key in body['apiKeys']}
            body['apiKeys'].extend({k: v for k, v in key.items()
                                    if k in ('id', 'name', 'description', 'enabled', 'weight')}
                                   for key in old['apiKeys'] if key['name'] not in key_names)
            model_ids = {model['modelId'] for model in body['models']}
            model_fields = ('uuid', 'modelId', 'publicName', 'enabled', 'isCustom', 'description',
                            'customizedCost', 'customInputCost', 'customOutputCost',
                            'customCacheReadCost', 'customCacheWriteCost')
            body['models'].extend({k: v for k, v in model.items() if k in model_fields}
                                  for model in old['models'] if model['modelId'] not in model_ids)
        self.client.request('PUT' if old else 'POST', path + '/' + quote(pid) if old else path, body)
        actual = self.client.request('GET', path + '/' + quote(pid))
        subset({k: v for k, v in body.items() if k not in ('apiKeys', 'models', 'updatedAt')}, actual)
        for desired in body['models']:
            matches = [m for m in actual['models'] if m['modelId'] == desired['modelId']]
            if len(matches) != 1:
                raise RestoreError('Restored provider model missing or ambiguous')
            subset({k: v for k, v in desired.items() if k != 'catalogModelId'}, matches[0])
        for desired in body['apiKeys']:
            matches = [k for k in actual['apiKeys'] if k['name'] == desired['name']]
            if len(matches) != 1:
                raise RestoreError('Restored provider credential missing or ambiguous')
            subset({k: v for k, v in desired.items() if k != 'credential'}, matches[0])
        self.bind_provider(actual)

    def upsert(self, step):
        collection = step['collection']
        old = None if step['kind'] == 'create_key' else self.find(step, self.client.request('GET', collection))
        body = self.resolve(step['body'])
        if old:
            path = collection + '/' + quote(old[step['id_field']])
            if step.get('optimistic_lock'):
                detail = self.client.request('GET', path)
                body['updatedAt'] = detail['updatedAt']
                # Preserve currently attached policies until the policy step runs.
                body['policyIds'] = [{'id': p['id']} for p in detail.get('policyIds', [])]
            if step.get('secret_response_field'):
                # Scope/type/owner are creation-only in the deployed UI.
                for key in ('keyType', 'scope', 'workspaceId', 'assignedUserId'):
                    body.pop(key, None)
            result = self.client.request('PUT', path, body)
        else:
            result = self.client.request('POST', collection, body)
        if step.get('secret_response_field') and not old:
            secret = (result or {}).get(step['secret_response_field'])
            if not secret:
                raise RestoreError('New virtual-key secret absent from creation response')
            self.secrets[step['ref']] = {'secretKey': secret}
            print('\nNEW VIRTUAL KEY:', body['keyName'])
            print('Secret:', secret, '\n', flush=True)
            save_private(self.secret_path, self.secrets)
        fresh = self.find(step, self.client.request('GET', collection))
        if fresh is None:
            raise RestoreError('Created resource not found: ' + step['ref'])
        self.refs[step['ref']] = fresh[step['id_field']]
        actual = self.client.request('GET', collection + '/' + quote(fresh[step['id_field']]))
        expected = {k: v for k, v in body.items() if k not in ('updatedAt', 'assignedUserId')}
        if step.get('secret_response_field'):
            expected.pop('workspaceId', None)
            expected.pop('projectId', None)
            expected.pop('scope', None)
            # Read responses include effective (inherited) policy bindings.
            direct = expected.pop('policyIds')
            allowed = {p['id'] for p in direct}
            allowed.update(self.resolve(step.get('inherited_policy_ids', [])))
            returned = actual.get('policyIds')
            if not isinstance(returned, list) or any(
                    not isinstance(p, dict) or p.get('id') not in allowed for p in returned):
                raise RestoreError('Verification unexpected virtual-key policy binding')
            for policy in direct:
                if not any(p.get('id') == policy['id'] for p in returned):
                    raise RestoreError('Verification missing direct virtual-key policy binding')
        subset(expected, actual)

    def apply(self):
        for step in self.config['steps']:
            kind = step['kind']
            print('Applying:', step.get('ref', step.get('name', kind)))
            if kind == 'bind_user':
                continue
            if kind == 'provider':
                self.provider(step)
            elif kind in ('upsert', 'create_key'):
                self.upsert(step)
            elif kind == 'user_update':
                path = '/api/v1/admin/users/' + quote(self.refs[step['ref']])
                body = self.resolve(step['body'])
                self.client.request('PUT', path, body)
                actual = self.client.request('GET', path)
                # Read membershipRole is the write role's read-side representation.
                expected = {k: v for k, v in body.items() if k != 'workspaces'}
                subset(expected, actual)
                wanted = [{'workspaceId': w['workspaceId'], 'membershipRole': w['role']} for w in body['workspaces']]
                subset(wanted, actual['workspaces'])
            elif kind == 'settings':
                body = self.resolve(step['body'])
                self.client.request(step['method'], step['path'], body)
                # Price adjustment GET is the collection, while PUT is per platform.
                if '/pricing/provider-' in step['path']:
                    collection, pid = step['path'].rsplit('/', 1)
                    rows = items(self.client.request('GET', collection))
                    matches = [row for row in rows if row['providerId'] == pid]
                    if len(matches) != 1:
                        raise RestoreError('Pricing verification failed')
                    subset(body, matches[0])
                else:
                    subset(body, self.client.request('GET', step['path']))
            else:
                raise RestoreError('Unknown step kind')
        print('Restore completed; writable fields verified after each step.')
        if self.secrets:
            print('Virtual-key secrets saved privately to', self.secret_path)


def quote(value):
    return urllib.parse.quote(str(value), safe='')


def validate(config):
    if config.get('format') != 'fortiaigate-restore-v1':
        raise RestoreError('Unsupported config format')
    kinds = {'bind_user', 'provider', 'upsert', 'user_update', 'settings', 'create_key'}
    if any(step.get('kind') not in kinds for step in config['steps']):
        raise RestoreError('Unknown step kind')
    # Config values stay in JSON. Reject accidentally pasted masked credentials.
    def visit(value):
        if isinstance(value, dict):
            for k, v in value.items():
                if k.endswith('Masked'):
                    raise RestoreError('Masked field in writable config')
                visit(v)
        elif isinstance(value, list):
            for v in value:
                visit(v)
    visit(config['steps'])


def restore_file(plan, **options):
    try:
        return state_file(plan, **options)
    except OSError as error:
        raise RestoreError(str(error)) from None


def read_aws_credentials(filename):
    return read_settings(filename, {'BEDROCK_ACCESS_KEY_ID', 'BEDROCK_SECRET_ACCESS_KEY'})


def portal_settings():
    values = read_settings('~/.faig/config', {'ROUTE53_DOMAIN', 'FAIG_DEMO_ADMIN'})
    domain = values['ROUTE53_DOMAIN'].rstrip('.')
    email = values['FAIG_DEMO_ADMIN']
    if not re.fullmatch(r'[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+', domain):
        raise RestoreError('Invalid ROUTE53_DOMAIN in ~/.faig/config')
    if not re.fullmatch(r'[^@\s]+@[^@\s]+', email):
        raise RestoreError('Invalid FAIG_DEMO_ADMIN in ~/.faig/config')
    return f'https://admin.{domain}', f'https://webui.{domain}', email


def read_settings(filename, wanted):
    """Read literal shell assignments without executing or sourcing the file."""
    path = Path(filename).expanduser()
    values = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        raise RestoreError('Cannot read AWS credentials file: ' + str(path)) from None
    for number, line in enumerate(lines, 1):
        match = re.match(r'^\s*(?:export\s+)?([A-Z_0-9]+)\s*=\s*(.*)$', line)
        if not match or match[1] not in wanted:
            continue
        name, raw = match.groups()
        try:
            words = shlex.split(raw, comments=True, posix=True)
        except ValueError:
            raise RestoreError(f'Invalid {name} assignment at line {number} in {path}') from None
        if len(words) != 1 or not words[0] or '$' in words[0] or '`' in words[0]:
            raise RestoreError(f'{name} must contain a nonempty literal value in {path}')
        values[name] = words[0]
    missing = wanted - values.keys()
    if missing:
        raise RestoreError('Missing credentials in ' + str(path) + ': ' + ', '.join(sorted(missing)))
    return values


def compile_config(raw):
    """Turn editable resource definitions into ordered API operations in memory."""
    if not isinstance(raw, dict):
        raise RestoreError('YAML must contain a mapping')
    unknown = set(raw) - {'connection', 'aws_credentials_file', 'organization', 'providers',
                         'pricing', 'detectors', 'guardrails', 'workspaces', 'policies',
                         'virtual_keys', 'settings'}
    if unknown:
        raise RestoreError('Unknown YAML sections: ' + ', '.join(sorted(unknown)))
    connection = raw['connection']
    username = connection['username']
    providers = raw.get('providers', [])
    detectors = raw.get('detectors', [])
    guardrails = raw.get('guardrails', [])
    workspaces = raw.get('workspaces', [])
    policies = raw.get('policies', [])

    def unique(rows, key, label):
        names = [row[key] for row in rows]
        if any(not isinstance(name, str) or not name.strip() for name in names) or len(names) != len(set(names)):
            raise RestoreError('Empty or duplicate ' + label)
        return set(names)

    provider_names = unique(providers, 'id', 'provider IDs')
    detector_names = unique(detectors, 'name', 'detector names')
    guardrail_names = unique(guardrails, 'name', 'guardrail names')
    workspace_names = unique(workspaces, 'name', 'workspace names')
    policy_names = unique(policies, 'name', 'policy names')
    provider_map = {p['id']: p for p in providers}

    def ref(name):
        return {'$ref': name}

    def named_refs(names, available, prefix):
        if not isinstance(names, list) or any(name not in available for name in names):
            raise RestoreError('Unknown or invalid ' + prefix + ' reference')
        if len(names) != len(set(names)):
            raise RestoreError('Duplicate ' + prefix + ' reference')
        return [ref(prefix + ':' + name) for name in names]

    def grants(names, policy=False, inherited=False):
        named_refs(names, provider_names, 'provider')
        result = []
        for pid in names:
            grant = {'providerId': pid, 'platform': 'aws-bedrock', 'name': provider_map[pid]['name'],
                     'allModels': True, 'models': [], 'blockedModelUuids': []}
            if not policy:
                grant.update(allKeys=not inherited, keys=[], excludedKeyIds=[])
                if inherited:
                    grant['workspaceDefaultKeys'] = True
            result.append(grant)
        return result

    def upsert(kind, name, body, id_field='id', match_field='name', **options):
        step = {'kind': 'upsert', 'ref': kind + ':' + name,
                'collection': '/api/v1/admin/' + kind + 's',
                'match_field': match_field, 'id_field': id_field, 'body': body, **options}
        if kind in ('detector', 'guardrail', 'policy'):
            step['collection'] = '/api/v1/admin/' + {'policy': 'policies'}.get(kind, kind + 's')
            step['match_constraints'] = {'scope': 'org'}
        return step

    steps = [{'kind': 'bind_user', 'ref': 'admin', 'email': username, 'required_role': 'super_admin'}]
    for provider in providers:
        pid = provider['id']
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,23}', pid):
            raise RestoreError('Invalid provider ID: ' + pid)
        unique(provider['models'], 'id', 'model IDs in ' + pid)
        key_name = provider['credential_name']
        body = {'providerId': pid, 'platform': 'aws-bedrock', 'name': provider['name'],
                'endpoint': {'kind': 'awsRegion', 'region': provider['region']},
                'description': provider.get('description'), 'autoSyncNewModels': False,
                'apiKeys': [{'name': key_name, 'description': provider.get('credential_description'),
                             'enabled': True, 'weight': 1,
                             'credential': {'kind': 'awsSigV4',
                                            'accessKeyId': {'$aws_file': 'BEDROCK_ACCESS_KEY_ID'},
                                            'secretAccessKey': {'$aws_file': 'BEDROCK_SECRET_ACCESS_KEY'}}}],
                'models': []}
        for model in provider['models']:
            enabled = model.get('enabled', True)
            if not isinstance(enabled, bool):
                raise RestoreError('Model enabled must be true or false')
            mid = model['id']
            public_name = model.get('public_name', pid + '-' + re.sub(r'[^A-Za-z0-9._-]', '-', mid))
            body['models'].append({'modelId': mid, 'catalogModelId': mid, 'publicName': public_name,
                                   'enabled': enabled, 'isCustom': False,
                                   'description': model.get('description'), 'customizedCost': False,
                                   'customInputCost': None, 'customOutputCost': None,
                                   'customCacheReadCost': None, 'customCacheWriteCost': None})
        steps.append({'kind': 'provider', 'ref': 'provider:' + pid, 'body': body})
    for detector in detectors:
        ai_rules, flat_rules = [], []
        if not detector.get('rules'):
            raise RestoreError('Detector needs at least one rule: ' + detector['name'])
        for index, rule in enumerate(detector['rules'], 1):
            violate = rule['violate_if']
            exempt = rule.get('exempt_if', [])
            if not isinstance(violate, list) or not violate or not isinstance(exempt, list) or any(
                    not isinstance(value, str) or not value.strip() for value in violate + exempt):
                raise RestoreError('Rule criteria must be lists of nonempty text')
            conditions = [{'id': str(uuid.uuid4()), 'description': value} for value in violate]
            enabled = rule.get('enabled', True)
            if not isinstance(enabled, bool):
                raise RestoreError('Rule enabled must be true or false')
            ai_rules.append({'id': str(uuid.uuid4()), 'name': rule.get('name', 'Rule ' + str(index)),
                             'enabled': enabled, 'conditions': conditions,
                             'violateIf': violate, 'exemptIf': exempt})
            if enabled:
                flat_rules.extend({'id': str(uuid.uuid4()), 'description': value} for value in violate)
        body = {'name': detector['name'], 'description': detector.get('description', ''),
                'inputGuards': ['AI descriptions'], 'outputGuards': ['AI descriptions'],
                'sensitivity': None, 'detectorType': 'ai', 'managedEngine': None,
                'action': detector.get('action', 'block'), 'rules': flat_rules,
                'regexRules': None, 'aiRules': ai_rules}
        steps.append(upsert('detector', detector['name'], body, id_field='uuid'))
    for guardrail in guardrails:
        body = {'name': guardrail['name'], 'description': guardrail.get('description', ''),
                'detectorIds': named_refs(guardrail['detectors'], detector_names, 'detector'),
                'denySuspiciousCharacters': guardrail.get('deny_suspicious_characters', False)}
        steps.append(upsert('guardrail', guardrail['name'], body))
    for workspace in workspaces:
        names = workspace['providers']
        body = {'workspaceName': workspace['name'], 'description': workspace.get('description', ''),
                'admins': [{'id': ref('admin')}], 'budget': workspace.get('budget'),
                'budgetCycle': workspace.get('budget_cycle') or 'monthly', 'tpm': workspace.get('tpm'),
                'rpm': workspace.get('rpm'), 'providerAccess': grants(names), 'modelGroups': [],
                'policyIds': [], 'defaultKeyBindings': [
                    {'providerId': pid, 'keyIds': [ref('credential:' + pid + ':' + provider_map[pid]['credential_name'])]}
                    for pid in names]}
        steps.append(upsert('workspace', workspace['name'], body, match_field='workspaceName', optimistic_lock=True))
    for policy in policies:
        body = {'name': policy['name'], 'description': policy.get('description', ''),
                'inputGuardrailIds': named_refs(policy.get('input_guardrails', []), guardrail_names, 'guardrail'),
                'outputGuardrailIds': named_refs(policy.get('output_guardrails', []), guardrail_names, 'guardrail'),
                'responseScanMode': policy.get('response_scan_mode', 'post_stream'),
                'assignedWorkspaceIds': named_refs(policy.get('workspaces', []), workspace_names, 'workspace'),
                'applyToOrganization': policy.get('apply_to_organization', False),
                'providerAccess': grants(policy['providers'], policy=True)}
        steps.append(upsert('policy', policy['name'], body))
    for key in raw.get('virtual_keys', []):
        workspace = key['workspace']
        named_refs([workspace], workspace_names, 'workspace')
        parent = next(w for w in workspaces if w['name'] == workspace)
        if not set(key['providers']) <= set(parent['providers']):
            raise RestoreError('Virtual-key providers must be granted to its workspace')
        suffix = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
        name = key['name_prefix'] + '-' + suffix
        # Validate every requested name before excluding inherited policies.
        requested_policies = key.get('policies', [])
        named_refs(requested_policies, policy_names, 'policy')
        inherited_policies = {p['name'] for p in policies
                              if p.get('apply_to_organization')
                              or workspace in p.get('workspaces', [])}
        direct_policies = [p for p in requested_policies if p not in inherited_policies]
        body = {'keyName': name, 'keyType': 'service', 'scope': 'workspace',
                'workspaceId': ref('workspace:' + workspace), 'projectId': None, 'assignedUserId': None,
                'providerAccess': grants(key['providers'], inherited=True), 'modelGroups': [],
                'policyIds': [{'id': value} for value in named_refs(direct_policies, policy_names, 'policy')],
                'budgetWindows': {window: key.get('budgets', {}).get(window)
                                  for window in ('hourly', 'daily', 'weekly', 'monthly')},
                'tpm': key.get('tpm'), 'rpm': key.get('rpm'), 'expiresAt': key.get('expires_at')}
        steps.append({'kind': 'create_key', 'ref': 'virtual-key:' + name,
                      'collection': '/api/v1/admin/virtual-keys', 'match_field': 'keyName',
                      'id_field': 'id', 'match_scope': {'workspaceId': body['workspaceId']},
                      'inherited_policy_ids': named_refs(sorted(inherited_policies), policy_names, 'policy'),
                      'secret_response_field': 'secretKey', 'body': body})

    def setting(name, method, path, body):
        steps.append({'kind': 'settings', 'name': name, 'method': method, 'path': path, 'body': body})

    org = raw.get('organization')
    if org:
        setting('Organization', 'PATCH', '/api/v1/organization', {
            'name': org['name'], 'description': org.get('description', ''),
            'totalBudget': org.get('budget'), 'budgetCycle': org.get('budget_cycle', 'monthly'),
            'defaultUserBudget': org.get('default_user_budget'),
            'defaultUserBudgetCycle': org.get('default_user_budget_cycle', 'monthly')})
        if org.get('external_url'):
            setting('Deployment URL', 'PUT', '/api/v1/admin/deployment', {'externalUrl': org['external_url']})
    settings = raw.get('settings', {})
    if 'block_message' in settings:
        setting('Block message', 'PATCH', '/api/v1/settings/general', {'blockMessage': settings['block_message']})
    security = {api: settings[key] for key, api in (
        ('unsupported_endpoint_passthrough', 'unsupportedEndpointPassthrough'),
        ('direct_api_keys', 'directApiKeys'), ('require_virtual_key', 'requireVirtualKey')) if key in settings}
    if any(not isinstance(value, bool) for value in security.values()):
        raise RestoreError('Security toggles must be true or false')
    if security:
        setting('Security', 'PATCH', '/api/v1/settings/security', security)
    pricing = raw.get('pricing', {}).get('aws_bedrock', {})
    if 'discount_percent' in pricing:
        setting('AWS Bedrock discount', 'PUT', '/api/v1/admin/pricing/provider-discounts/aws-bedrock',
                {'discountPct': pricing['discount_percent']})
    if 'request_fee' in pricing:
        setting('AWS Bedrock request fee', 'PUT', '/api/v1/admin/pricing/provider-margins/aws-bedrock',
                {'marginType': 'fixed', 'value': pricing['request_fee']})
    return {'format': 'fortiaigate-restore-v1', 'connection': {**connection, 'timeout_seconds': 30},
            'aws_credentials_file': raw.get('aws_credentials_file', '~/.faig/config'),
            'requires_scanning': bool(detectors or guardrails), 'steps': steps}


def load_config(path, *, live=False):
    try:
        import yaml
    except ImportError:
        raise RestoreError('From fortiaigate-restore run python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt') from None
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError:
        raise RestoreError('Invalid YAML syntax in ' + str(path)) from None
    if live and path.resolve() == LEGACY_PLAN:
        admin, webui, email = portal_settings()
        raw['connection'].update(base_url=admin, username=email)
        raw['organization']['external_url'] = webui
    return compile_config(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=LEGACY_PLAN)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Offline plan; default')
    mode.add_argument('--check', action='store_true', help='Login and read-only target preflight')
    mode.add_argument('--apply', action='store_true', help='Apply configuration to the configured target')
    parser.add_argument('--settings-only', action='store_true',
                        help='Run only settings steps; resume after successful key creation')
    args = parser.parse_args()
    try:
        config = load_config(args.config, live=args.check or args.apply)
        validate(config)
        if args.settings_only:
            config['steps'] = [s for s in config['steps'] if s['kind'] == 'settings']
        print('Target:', config['connection']['base_url'])
        for index, step in enumerate(config['steps'], 1):
            print(f"{index:02d}. {step['kind']}: {step.get('ref', step.get('name', ''))}")
        if not (args.check or args.apply):
            print('Offline plan only. Use --check or --apply explicitly.')
            return 0
        private_file = restore_file(args.config, legacy=True, write=args.apply)
        client = Client(config['connection'])
        username = config['connection']['username']
        password = admin_password('FortiAIGate', client.base, username)
        try:
            client.login(username, password)
        finally:
            password = None
        restorer = Restorer(config, client, private_file)
        restorer.preflight()
        if args.apply:
            restorer.apply()
        return 0
    except KeyError as error:
        print('Stopped: missing configuration field ' + str(error), file=sys.stderr)
        return 1
    except (RestoreError, ValueError, TypeError, OSError, urllib.error.URLError) as error:
        print('Stopped:', str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
