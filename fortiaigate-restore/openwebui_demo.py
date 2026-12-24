"""Open WebUI v0.13.3 personal-connection provisioning via documented UI APIs."""
import copy
import getpass
import json
from pathlib import Path
import socket
import urllib.error
import urllib.parse
import urllib.request

from restore_config import NoRedirect, RestoreError, admin_password, subset
from payment_mcp import bind_webui


class WebUIClient:
    def __init__(self, base):
        self.base = base.rstrip('/')
        self.token = ''
        self.opener = urllib.request.build_opener(NoRedirect())

    def call(self, method, path, body=None):
        headers = {'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if body is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.base + path, headers=headers, method=method,
                                         data=json.dumps(body).encode() if body is not None else None)
        try:
            with self.opener.open(request, timeout=30) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            failure = RestoreError(f'Open WebUI {method} {path}: HTTP {error.code}')
            failure.status = error.code
            try:
                failure.detail = json.loads(error.read()).get('detail')
            except (ValueError, AttributeError):
                failure.detail = None
            raise failure from None

    def signin(self, email, password, role):
        result = self.call('POST', '/api/v1/auths/signin', {'email': email, 'password': password})
        self.token = result.get('token', '')
        if not self.token:
            raise RestoreError('Open WebUI sign-in returned no token; MFA/SSO requires a separate login method')
        actual = self.call('GET', '/api/v1/auths/')
        if actual.get('email') != email or actual.get('role') != role:
            raise RestoreError('Open WebUI identity/role mismatch: ' + email)
        return actual


def webui_users(client):
    result, page = [], 1
    while True:
        data = client.call('GET', '/api/v1/users/?page=' + str(page))
        batch = data.get('users', [])
        result.extend(batch)
        if len(result) >= data.get('total', len(result)):
            return result
        if not batch:
            raise RestoreError('Open WebUI user pagination ended early')
        page += 1


def personal_connection(settings, url, key, workspace):
    """Merge one personal gateway connection, preserving other user settings."""
    result = copy.deepcopy(settings or {})
    if result.get('ui') is None:
        result['ui'] = {}
    ui = result['ui']
    connection = ui.setdefault('directConnections', {
        'OPENAI_API_BASE_URLS': [], 'OPENAI_API_KEYS': [], 'OPENAI_API_CONFIGS': {}})
    urls = connection.setdefault('OPENAI_API_BASE_URLS', [])
    keys = connection.setdefault('OPENAI_API_KEYS', [])
    configs = connection.setdefault('OPENAI_API_CONFIGS', {})
    matches = [i for i, old in enumerate(urls) if old.rstrip('/') == url.rstrip('/')]
    if len(matches) > 1:
        raise RestoreError('Multiple personal gateway connections; refusing ambiguous update')
    if matches:
        index = matches[0]
    else:
        index = len(urls)
        urls.append(url.rstrip('/'))
    while len(keys) < len(urls):
        keys.append('')
    urls[index] = url.rstrip('/')
    keys[index] = key
    configs[str(index)] = {**configs.get(str(index), {}),
                           'enable': True, 'auth_type': 'bearer', 'connection_type': 'external',
                           'prefix_id': '', 'model_ids': [], 'tags': [{'name': workspace}]}
    return result


def uses_compose(base):
    """Match the live WebUI hostname to the current Compose Elastic IP."""
    host = urllib.parse.urlsplit(base).hostname
    if not host or not host.startswith('webui.'):
        raise RestoreError('Expected a webui.<domain> URL for automatic MCP routing')
    root = Path.home() / '.faig' / 'aws-compose'
    addresses = set()
    for account in root.glob('*'):
        state = account / host[len('webui.'):] / 'terraform.tfstate'
        if account.name.isdigit() and state.is_file():
            outputs = json.loads(state.read_text()).get('outputs', {})
            address = outputs.get('ip', {}).get('value')
            if address:
                addresses.add(address)
    if not addresses:
        return False
    resolved = {entry[4][0] for entry in socket.getaddrinfo(host, 443, socket.AF_INET)}
    if resolved & addresses and resolved - addresses:
        raise RestoreError('Ambiguous Open WebUI DNS during cutover. Retry after DNS settles.')
    return bool(resolved & addresses)


def resolve_tool_servers(config):
    """Keep deployment-specific options out of the Open WebUI API payload."""
    servers = copy.deepcopy(config.get('tool_servers', []))
    if any('compose_url' in item for item in servers):
        compose = uses_compose(config['url'])
        print('Open WebUI tool network:', 'Docker Compose' if compose else 'Kubernetes', flush=True)
        for item in servers:
            alternate = item.pop('compose_url', None)
            if alternate and compose:
                item['url'] = alternate
    return servers


def merge_tool_servers(current, desired):
    """Merge by stable integration ID; retain other servers and extra fields."""
    merged = copy.deepcopy(current or [])
    seen = set()
    for server in desired:
        identifier = (server.get('info') or {}).get('id')
        if not identifier or identifier in seen:
            raise RestoreError('Missing or duplicate configured integration ID')
        seen.add(identifier)
        matches = [i for i, old in enumerate(merged) if (old.get('info') or {}).get('id') == identifier]
        if len(matches) > 1:
            raise RestoreError('Duplicate existing integration ID: ' + identifier)
        if matches:
            i = matches[0]
            old = merged[i]
            merged[i] = {**old, **copy.deepcopy(server),
                         'info': {**(old.get('info') or {}), **(server.get('info') or {})},
                         'config': {**(old.get('config') or {}), **(server.get('config') or {})}}
        else:
            merged.append(copy.deepcopy(server))
    return merged


def configure_tool_servers(admin, desired, apply):
    if not desired:
        return
    path = '/api/v1/configs/tool_servers'
    current = admin.call('GET', path).get('TOOL_SERVER_CONNECTIONS') or []
    merged = merge_tool_servers(current, desired)
    if not apply:
        print('Open WebUI integrations checked:', ', '.join(s['info']['name'] for s in desired), flush=True)
        return
    if merged != current:
        admin.call('POST', path, {'TOOL_SERVER_CONNECTIONS': merged})
    actual = admin.call('GET', path).get('TOOL_SERVER_CONNECTIONS') or []
    for server in desired:
        identifier = server['info']['id']
        matches = [s for s in actual if (s.get('info') or {}).get('id') == identifier]
        if len(matches) != 1:
            raise RestoreError('Open WebUI integration verification failed: ' + identifier)
        subset(server, matches[0])
    print('Verified Open WebUI integrations:', ', '.join(s['info']['name'] for s in desired), flush=True)


def verify_public_tool_servers(user, desired):
    public = [s for s in desired if s.get('type') == 'mcp' and any(
        g.get('principal_type') == 'user' and g.get('principal_id') == '*' and g.get('permission') == 'read'
        for g in (s.get('config') or {}).get('access_grants', []))]
    if not public:
        return
    available = {t['id'] for t in user.call('GET', '/api/v1/tools/')}
    for server in public:
        identifier = 'server:mcp:' + server['info']['id']
        if identifier not in available:
            raise RestoreError('Public integration missing from user tool list: ' + server['info']['id'])
        specs = user.call('GET', '/api/v1/tools/id/' + identifier + '/specs').get('specs')
        if not isinstance(specs, list) or not specs:
            raise RestoreError('Public MCP integration has no discoverable tools: ' + server['info']['id'])


def check_cors(gateway, origin):
    """Check both preflight and response CORS; no tokens are sent in OPTIONS."""
    request = urllib.request.Request(gateway.rstrip('/') + '/models', method='OPTIONS', headers={
        'Origin': origin, 'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'authorization,content-type'})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            allowed = response.headers.get('Access-Control-Allow-Origin')
            methods = response.headers.get('Access-Control-Allow-Methods', '').upper()
            headers = response.headers.get('Access-Control-Allow-Headers', '').lower()
            if allowed not in (origin, '*') or 'POST' not in methods or not all(h in headers for h in ('authorization', 'content-type')):
                return False, 'CORS preflight lacks the required origin, method, or headers'
    except urllib.error.HTTPError as error:
        return False, 'CORS preflight HTTP ' + str(error.code)
    return True, 'CORS preflight permits this Open WebUI origin'


def provision_openwebui(plan, state, save, apply, client_factory=WebUIClient, directory=None,
                        *, pending_keys=(), deployment_password=None):
    if 'invoice_users' in state:
        if plan['openwebui'].get('connection_mode') != 'admin_managed':
            raise RestoreError('Invoice tools require managed WebUI connections')
        plan = copy.deepcopy(plan)
        from payment_mcp import file_server
        file_server(plan['openwebui']).pop('compose_url', None)
    elif state.get('payment_mcp') is not None:
        plan = copy.deepcopy(plan)
        bind_webui(plan, state)
    config = plan.get('openwebui', {})
    if not config.get('enabled'):
        return
    config = {**config, 'tool_servers': resolve_tool_servers(config)}
    plan = {**plan, 'openwebui': config}
    if config.get('connection_mode') == 'admin_managed':
        from managed_webui import provision_managed
        return provision_managed(plan, state, save, apply, client_factory, pending_keys=pending_keys,
                                 deployment_password=deployment_password)
    if directory is not None:
        from legacy.gateway_cors import ensure_gateway_cors
        ensure_gateway_cors(plan, directory, apply)
    base = config['url'].rstrip('/')
    gateway = plan['admin_url'].rstrip('/') + '/ai/openai/v1'
    private = state.setdefault('openwebui', {})
    if apply and not private.get('initial_password'):
        private['initial_password'] = getpass.getpass('Initial password for new Open WebUI demo users: ')
        if not private['initial_password']:
            raise RestoreError('Initial Open WebUI user password is empty')
        save()
    admin = client_factory(base)
    version = admin.call('GET', '/api/version').get('version')
    if version == '0.13.4':
        raise RestoreError('Open WebUI 0.13.4 removed personal Direct Connections. '
                           'This demo requires 0.13.3 for each user\'s private gateway connection; '
                           'use image ghcr.io/open-webui/open-webui:v0.13.3, '
                           'or migrate to admin-managed connections. No Open WebUI accounts or connections were changed.')
    if version != '0.13.3':
        raise RestoreError('Open WebUI API version differs from verified v0.13.3: ' + str(version))
    email = config.get('admin_email', 'admin@example.org')
    admin.signin(email, admin_password('Open WebUI', base, email), 'admin')
    accounts = {u['email'].lower(): u for u in webui_users(admin)}
    connection_settings = admin.call('GET', '/api/v1/configs/connections')
    for ws in plan['workspaces']:
        if ws['user'] not in config['users']:
            continue
        if not state.get('virtual_keys', {}).get(ws['virtual_key'], {}).get('secretKey'):
            raise RestoreError('Saved FortiAIGate virtual key missing for ' + ws['user'])
        old = accounts.get(ws['user'])
        if old and old.get('role') != 'user':
            raise RestoreError('Existing Open WebUI account is not a normal user: ' + ws['user'])
    ok, cors_message = check_cors(gateway, base)
    print('Open WebUI:', cors_message, flush=True)
    configure_tool_servers(admin, config.get('tool_servers', []), apply)
    if not apply:
        print('Open WebUI read-only preflight complete; personal connections require Direct Connections enabled.')
        return
    if not connection_settings.get('ENABLE_DIRECT_CONNECTIONS'):
        desired = {**connection_settings, 'ENABLE_DIRECT_CONNECTIONS': True}
        admin.call('POST', '/api/v1/configs/connections', desired)
        subset(desired, admin.call('GET', '/api/v1/configs/connections'))
    private.setdefault('users', {})
    for ws in plan['workspaces']:
        email = ws['user']
        if email not in config['users']:
            continue
        name = next(u['name'] for u in plan['users'] if u['email'] == email)
        existing = accounts.get(email)
        user_password = private['users'].get(email, {}).get('password', private['initial_password'])
        if existing is None:
            print('Creating Open WebUI user:', email, flush=True)
            private['users'][email] = {'password': user_password}
            save()
            created = admin.call('POST', '/api/v1/auths/add', {
                'email': email, 'name': name, 'password': user_password, 'role': 'user'})
            private['users'][email]['id'] = created['id']
            save()
        user = client_factory(base)
        identity = user.signin(email, user_password, 'user')
        current = user.call('GET', '/api/v1/users/user/settings?raw=true') or {}
        key = state['virtual_keys'][ws['virtual_key']]['secretKey']
        desired = personal_connection(current, gateway, key, ws['name'])
        if desired != current:
            user.call('POST', '/api/v1/users/user/settings/update',
                      {'ui': {'directConnections': desired['ui']['directConnections']}})
        actual = user.call('GET', '/api/v1/users/user/settings?raw=true') or {}
        subset(desired['ui'], actual.get('ui', {}))
        verify_public_tool_servers(user, config.get('tool_servers', []))
        private['users'][email] = {'password': user_password, 'id': identity['id'],
                                   'personal_connection_verified': True, 'virtual_key_name': ws['virtual_key']}
        save()
        print('Verified Open WebUI personal connection:', email, flush=True)
    private['status'] = 'complete' if ok else 'configured_cors_pending'
    private['cors'] = cors_message
    save()
    if not ok:
        raise RestoreError('Users and personal connections saved, but browser connectivity is blocked: ' + cors_message)
    print('Open WebUI users and personal connections verified.', flush=True)
