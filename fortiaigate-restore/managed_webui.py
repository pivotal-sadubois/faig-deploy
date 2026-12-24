"""Open WebUI server connections with per-user model grants."""
import copy
import getpass
import secrets
import urllib.parse

from restore_config import RestoreError, admin_password, subset


SUPPORTED_MANAGED_VERSIONS = ('0.13.4', '0.14.0', '0.14.3')


def prefix_for(workspace):
    return 'faig-demo-' + workspace['virtual_key']


def merge_connections(current, tenants, gateway):
    """Preserve unrelated connections; identify managed entries by unique prefix."""
    result = copy.deepcopy(current)
    urls = result['OPENAI_API_BASE_URLS']
    keys = result['OPENAI_API_KEYS']
    configs = result['OPENAI_API_CONFIGS']
    if len(keys) != len(urls):
        raise RestoreError('Open WebUI connection URL/key count mismatch')
    for tenant in tenants:
        prefix = tenant['prefix']
        matches = [i for i in range(len(urls)) if configs.get(str(i), {}).get('prefix_id') == prefix]
        if len(matches) > 1:
            raise RestoreError('Ambiguous managed connection prefix: ' + prefix)
        if matches:
            index = matches[0]
            if urls[index].rstrip('/') != gateway:
                raise RestoreError('Managed connection points to another gateway: ' + prefix)
        else:
            index = len(urls)
            urls.append(gateway)
            keys.append('')
        keys[index] = tenant['key']
        configs[str(index)] = {**configs.get(str(index), {}), 'enable': True,
            'auth_type': 'bearer', 'connection_type': 'external', 'prefix_id': prefix,
            'model_ids': tenant['models'], 'tags': [{'name': tenant['workspace']}], 'provider': ''}
    result['ENABLE_OPENAI_API'] = True
    return result


def read_model(admin, identifier):
    try:
        return admin.call('GET', '/api/v1/models/model?id=' + urllib.parse.quote(identifier, safe=''))
    except RestoreError as error:
        if getattr(error, 'status', None) != 404:
            raise
        return None


def configure_models(admin, tenants):
    for tenant in tenants:
        for model in tenant['models']:
            identifier = tenant['prefix'] + '.' + model
            marker = 'Provisioned FortiAIGate demo: ' + tenant['email']
            grants = [{'principal_type': 'user', 'principal_id': tenant['id'], 'permission': 'read'}]
            old = read_model(admin, identifier)
            if old and ((old.get('meta') or {}).get('description') != marker or old.get('base_model_id')):
                raise RestoreError('Refusing to replace unmanaged model: ' + identifier)
            body = {'id': identifier, 'base_model_id': None, 'name': model,
                    'meta': {**((old or {}).get('meta') or {}), 'description': marker},
                    'params': (old or {}).get('params') or {}, 'is_active': True, 'access_grants': grants}
            # New chats inherit toolIds from the selected model. Keep existing defaults.
            defaults = tenant.get('default_tool_ids', [])
            if defaults:
                tools = body['meta'].get('toolIds') or []
                if not isinstance(tools, list):
                    raise RestoreError('Unexpected tool defaults on ' + identifier)
                body['meta']['toolIds'] = list(dict.fromkeys(tools + defaults))
            if not old:
                admin.call('POST', '/api/v1/models/create', body)
            elif any(old.get(k) != body[k] for k in ('name', 'meta', 'is_active', 'access_grants')):
                admin.call('POST', '/api/v1/models/model/update', body)
            actual = read_model(admin, identifier)
            subset({k: body[k] for k in ('id', 'name', 'base_model_id', 'is_active')}, actual)
            if defaults:
                subset({'meta': {'toolIds': body['meta']['toolIds']}}, actual, identifier)
            actual_grants = [{k: g[k] for k in ('principal_type', 'principal_id', 'permission')}
                             for g in actual.get('access_grants', [])]
            if actual_grants != grants:
                raise RestoreError('Model grants are not exclusive: ' + identifier)


def expect_denied(client, method, path, body=None):
    try:
        client.call(method, path, body)
    except RestoreError as error:
        if getattr(error, 'status', None) in (401, 403):
            return
        # The main chat route wraps hidden/unauthorized models in this
        # exact response. Foreign model metadata and the direct OpenAI route
        # are independently required to deny access with 401/403.
        if (path == '/api/chat/completions' and getattr(error, 'status', None) == 400
                and getattr(error, 'detail', None) == 'Model not found'):
            return
        raise RestoreError('Access-isolation probe did not return an authorization denial: ' + path) from None
    raise RestoreError('Access isolation failed: ' + path)


def verify_isolation(tenants):
    all_ids = {t['prefix'] + '.' + m for t in tenants for m in t['models']}
    for tenant in tenants:
        user = tenant['client']
        own = {tenant['prefix'] + '.' + m for m in tenant['models']}
        visible = {m['id'] for m in user.call('GET', '/api/models')['data']}
        if not own <= visible or (visible & all_ids) != own:
            raise RestoreError('User model visibility mismatch: ' + tenant['email'])
        expect_denied(user, 'GET', '/openai/config')
        # Confirm the unrestricted upstream proxy is disabled, even for allowed models.
        expect_denied(user, 'POST', '/openai/faig-isolation-probe', {'model': sorted(own)[0]})
        for other in tenants:
            if other is tenant:
                continue
            foreign = other['prefix'] + '.' + other['models'][0]
            expect_denied(user, 'GET', '/api/v1/models/model?id=' + urllib.parse.quote(foreign, safe=''))
            # Exercise both chat routes; accept only their known denial responses.
            for path in ('/api/chat/completions', '/openai/chat/completions'):
                expect_denied(user, 'POST', path, {'model': foreign, 'messages': [
                    {'role': 'user', 'content': 'Reply OK.'}], 'stream': False, 'max_tokens': 1})
        print('Verified Open WebUI model isolation:', tenant['email'], len(own), flush=True)


CHAT_ID = 'invoice-assistant'
CHAT_TOOL = 'server:mcp:' + CHAT_ID
CHAT_URLS = {
    'compose': 'http://invoice:8080/mcp',
    'eks': 'http://invoice.faig-a2a.svc.cluster.local:8080/mcp',
}


def invoice_chat_server(chat, tenants):
    """Forward the user's session only to the private Invoice Assistant service."""
    owner = next((t for t in tenants if t['email'] == chat['email']), None)
    if not owner or chat.get('platform') not in CHAT_URLS:
        raise RestoreError('Unknown invoice chat user or platform')
    owner['default_tool_ids'] = list(dict.fromkeys(owner['default_tool_ids'] + [CHAT_TOOL]))
    return dict(type='mcp', url=CHAT_URLS[chat['platform']], auth_type='session', key='',
                spec_type='url', spec='', path='openapi.json',
                info=dict(id=CHAT_ID, name='Invoice Assistant', description='Submit a synthetic invoice for review'),
                config=dict(enable=True, function_name_filter_list='', access_grants=[
                    dict(principal_type='user', principal_id=owner['id'], permission='read')]))


def verify_invoice_chat(base, state):
    """Run after the AWS agents are healthy. Discover the tool without submitting an invoice."""
    from openwebui_demo import WebUIClient
    email = state['invoice_chat']['email']
    accounts = state['openwebui']['users']
    if email not in state['invoice_users']:
        raise RestoreError('No invoice credentials for the chat user')
    for address in state['invoice_users']:
        account = accounts[address]
        client = WebUIClient(base)
        identity = client.signin(address, account['password'], 'user')
        if identity['id'] != account['id']:
            raise RestoreError('WebUI user changed during deployment')
        visible = {t['id'] for t in client.call('GET', '/api/v1/tools/')}
        if (CHAT_TOOL in visible) != (address == email):
            raise RestoreError('Invoice Assistant visibility mismatch for ' + address)
        if address == email:
            response = client.call('GET', '/api/v1/tools/id/' + CHAT_TOOL + '/specs')
            specs = response.get('specs') or []
            if len(specs) != 1 or not specs[0].get('name', '').endswith('submit_invoice_for_review'):
                raise RestoreError('Expected only submit_invoice_for_review on Invoice Assistant')
    print(' ▪ Invoice Assistant chat access [verified] ' + email)


def private_invoice_tools(plan, state, tenants):
    """Replace the wildcard server in place and keep Anna's existing default tool ID."""
    from payment_mcp import file_server, gateway_url
    config = plan['openwebui']
    template = file_server(config)
    desired = [s for s in config['tool_servers'] if s is not template]
    if len({t['id'] for t in tenants}) != len(tenants) or not tenants:
        raise RestoreError('Missing or duplicate WebUI identities')
    for tenant in tenants:
        email = tenant['email']
        person = state['invoice_users'].get(email, {})
        route = person.get('files', {})
        owner = state['users'][email].get('id')
        if not owner or route.get('ownerId') != owner or not route.get('secretKey') or not route.get('url'):
            raise RestoreError('Incomplete personal MCP route for ' + email)
        identifier = template['info']['id']
        if 'server:mcp:' + identifier not in tenant['default_tool_ids']:
            identifier += '-' + tenant['prefix']
        tenant['invoice_tool'] = 'server:mcp:' + identifier
        server = copy.deepcopy(template)
        server.pop('compose_url', None)
        server['info']['id'] = identifier
        server.update(url=gateway_url(plan['admin_url'], route['url']),
                      auth_type='bearer', key=route['secretKey'])
        server['config']['access_grants'] = [
            dict(principal_type='user', principal_id=tenant['id'], permission='read')]
        desired.append(server)
    if sum(t['invoice_tool'] == 'server:mcp:mcp-file-server' for t in tenants) != 1:
        raise RestoreError('Expected one owner of the original MCP File Server integration')
    if state.get('invoice_chat'):
        desired.append(invoice_chat_server(state['invoice_chat'], tenants))
    return desired


def verify_invoice_tools(tenants):
    managed = {t['invoice_tool'] for t in tenants}
    for tenant in tenants:
        client = tenant['client']
        available = {tool['id'] for tool in client.call('GET', '/api/v1/tools/')}
        identifier = tenant['invoice_tool']
        if available & managed != {identifier}:
            raise RestoreError('MCP tool isolation failed for ' + tenant['email'])
        specs = client.call('GET', '/api/v1/tools/id/' + identifier + '/specs').get('specs')
        if not specs:
            raise RestoreError('No invoice tools for ' + tenant['email'])


def provision_managed(plan, state, save, apply, client_factory, *, pending_keys=(), deployment_password=None):
    from openwebui_demo import configure_tool_servers, verify_public_tool_servers, webui_users
    config = plan['openwebui']
    base = config['url'].rstrip('/')
    gateway = plan['admin_url'].rstrip('/') + '/ai/openai/v1'
    admin = client_factory(base)
    version = admin.call('GET', '/api/version').get('version')
    if version not in SUPPORTED_MANAGED_VERSIONS:
        supported = ' or '.join(SUPPORTED_MANAGED_VERSIONS)
        raise RestoreError(f'Managed connections require Open WebUI {supported}. Found {version}')
    email = config.get('admin_email', 'admin@example.org')
    admin.signin(email, deployment_password or admin_password('Open WebUI', base, email), 'admin')
    accounts = {u['email'].lower(): u for u in webui_users(admin)}
    workspaces = [w for w in plan['workspaces'] if w['user'] in config['users']]
    for ws in workspaces:
        pending = not apply and ws['virtual_key'] in pending_keys
        if not pending and not state.get('virtual_keys', {}).get(ws['virtual_key'], {}).get('secretKey'):
            raise RestoreError('Saved FortiAIGate virtual key missing for ' + ws['user'])
        if accounts.get(ws['user'], {}).get('role', 'user') != 'user':
            raise RestoreError('Existing Open WebUI account is not a normal user: ' + ws['user'])
    if not apply:
        admin.call('GET', '/openai/config')
        configure_tool_servers(admin, config.get('tool_servers', []), False)
        print('Open WebUI managed-connection preflight passed; no writes.', flush=True)
        return
    private = state.setdefault('openwebui', {})
    private.setdefault('users', {})
    if (not deployment_password and not private.get('initial_password') and
            any(not private['users'].get(ws['user'], {}).get('password') for ws in workspaces)):
        private['initial_password'] = getpass.getpass('Initial password for new Open WebUI demo users: ')
        if not private['initial_password']:
            raise RestoreError('Initial Open WebUI password is empty')
        save()
    tenants = []
    for ws in workspaces:
        email = ws['user']
        password = private['users'].get(email, {}).get('password') or private.get('initial_password')
        if not password:
            if email in accounts:
                raise RestoreError('Missing saved Open WebUI password for existing user: ' + email)
            password = 'Aa1!' + secrets.token_urlsafe(24)
        # Discover with this tenant's own key; an old-installation key fails before connection writes.
        gateway_client = client_factory(gateway)
        gateway_client.token = state['virtual_keys'][ws['virtual_key']]['secretKey']
        models = sorted({m['id'] for m in gateway_client.call('GET', '/models')['data']})
        expected = set(ws['models'] + ws['model_groups'])
        if set(models) != expected:
            raise RestoreError('Gateway model grants differ from plan: ' + email)
        if email not in accounts:
            private['users'][email] = {'password': password}
            save()
            name = next(u['name'] for u in plan['users'] if u['email'] == email)
            admin.call('POST', '/api/v1/auths/add', {'email': email, 'name': name, 'password': password, 'role': 'user'})
        user = client_factory(base)
        identity = user.signin(email, password, 'user')
        private['users'][email] = {'password': password, 'id': identity['id'], 'virtual_key_name': ws['virtual_key']}
        save()
        tenants.append({'email': email, 'id': identity['id'], 'workspace': ws['name'],
                        'default_tool_ids': config.get('default_tool_ids', {}).get(email, []),
                        'prefix': prefix_for(ws), 'key': gateway_client.token, 'models': models, 'client': user})
    current = admin.call('GET', '/openai/config')
    desired = merge_connections(current, tenants, gateway)
    if desired != current:
        admin.call('POST', '/openai/config/update', desired)
    actual = admin.call('GET', '/openai/config')
    subset(desired, actual)
    tools = config.get('tool_servers', [])
    if 'invoice_users' in state:
        tools = private_invoice_tools(plan, state, tenants)
    configure_models(admin, tenants)
    configure_tool_servers(admin, tools, True)
    if 'invoice_users' in state:
        verify_invoice_tools(tenants)
    verify_isolation(tenants)
    for tenant in tenants:
        verify_public_tool_servers(tenant['client'], tools)
        private['users'][tenant['email']]['managed_connection_verified'] = True
    private['connection_mode'] = 'admin_managed'
    private['status'] = 'complete'
    save()
    print('Open WebUI user-restricted connections and MCP access verified.', flush=True)
