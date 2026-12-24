"""Provision the payment demo's MCP route through FortiAIGate 8.0.3."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from restore_config import NoRedirect, RestoreError, items, subset

SERVERS = '/api/v1/admin/mcp-servers'
ENDPOINTS = '/api/v1/admin/mcp-endpoints'
KEYS = '/api/v1/admin/virtual-keys'
GUARDS = '/api/v1/admin/guardrails'
POLICIES = '/api/v1/admin/agent-policies'
# FortiAIGate server names allow [A-Za-z0-9_-] only. WebUI keeps its display name.
SERVER = 'mcp-file-server'
ENDPOINT = 'payment-demo'
KEY = 'payment-demo-webui-user'
GUARD = 'Payment Demo Action Guard'
POLICY = 'payment-demo-mcp'


def file_server(config):
    matches = [s for s in config['tool_servers'] if s.get('info', {}).get('id') == 'mcp-file-server']
    if len(matches) != 1 or matches[0].get('type') != 'mcp':
        raise RestoreError('Expected one MCP File Server in the demo plan')
    return matches[0]


def gateway_url(base, url):
    # Never forward a virtual key to an upstream URL or a redirected origin.
    if url.startswith('/') and not url.startswith('//'):
        url = base.rstrip('/') + url
    target = urllib.parse.urlsplit(url)
    if (target.scheme != 'https' or target.netloc != urllib.parse.urlsplit(base).netloc
            or not target.path.strip('/') or target.fragment or target.query):
        raise RestoreError('Unexpected FortiAIGate MCP endpoint URL. Check the portal external URL.')
    return url


def bind_webui(plan, state):
    """Keep subsequent full and WebUI-only restores on the saved gateway route."""
    route = state.get('payment_mcp')
    if route is None:
        return
    if not route.get('url') or not route.get('secretKey'):
        raise RestoreError('Incomplete payment MCP setup. Rerun the AWS payment installer.')
    server = file_server(plan['openwebui'])
    server.pop('compose_url', None)
    server.update(url=gateway_url(plan['admin_url'], route['url']),
                  auth_type='bearer', key=route['secretKey'])


def find(client, path, name, field='name'):
    rows = [row for row in items(client.request('GET', path)) if row[field] == name]
    if len(rows) > 1:
        raise RestoreError('Duplicate FortiAIGate records for ' + name)
    return rows[0] if rows else None


def ensure_resource(client, path, body, id_field='id'):
    existing = find(client, path, body['name'])
    if existing is None:
        print('Creating:', body['name'], flush=True)
        existing = client.request('POST', path, body)
        if not existing or not existing.get(id_field):
            existing = find(client, path, body['name'])
    else:
        print('Checking existing:', body['name'], flush=True)
    if not existing or not existing.get(id_field):
        raise RestoreError('Cannot verify the identifier for ' + body['name'])
    return client.request('GET', path + '/' + existing[id_field])


def verify_policy(binding, policy):
    subset(binding, policy, binding['name'])
    if (policy.get('workspace') or policy.get('workspaceId') or policy.get('humanApproval')
            or policy.get('sharedWorkspaces') or policy.get('sharedWorkspaceIds')):
        raise RestoreError('Unexpected workspace sharing or human approval on ' + binding['name'])


def verify_action_guard(guard, settings):
    subset(dict(settings, status='active'), guard, settings['name'])
    if guard.get('ownerWorkspaceId') or guard.get('pendingDeletion') or guard.get('hasPendingChange'):
        raise RestoreError('Expected an active system Action Guard without pending changes')


def ensure_action_policy(client, endpoint_id, detector_id, marker_id):
    """Add synthetic markers only to the payment demo's own Action Guard."""
    settings = dict(name=GUARD, target='mcp', detectorIds=[detector_id, marker_id],
                    denySuspiciousCharacters=False, description='Inspect payment demo tool calls')
    guard = ensure_resource(client, GUARDS, settings)
    upgrade = guard.get('detectorIds') == [detector_id]
    if upgrade:
        verify_action_guard(guard, dict(settings, detectorIds=[detector_id]))
        if guard.get('usedByPolicyCount') not in (0, 1) or guard.get('isDefault') is not False:
            raise RestoreError('Refusing to update a shared or default payment Action Guard')
    else:
        verify_action_guard(guard, settings)

    binding = dict(name=POLICY, inheritEndpoints=False, applyToAllOrg=False,
                   endpoints=[dict(id=endpoint_id, name=ENDPOINT)],
                   guardrails=[dict(id=guard['id'], name=GUARD)])
    body = dict(binding, description='Inspect Open WebUI payment demo calls',
                humanApproval=False, sharedWorkspaceIds=[])
    policy = ensure_resource(client, POLICIES, body, 'policyId')
    verify_policy(binding, policy)
    if upgrade:
        # Verify the binding first and recheck usage after a possibly interrupted install.
        path = GUARDS + '/' + guard['id']
        current = client.request('GET', path)
        verify_action_guard(current, dict(settings, detectorIds=[detector_id], usedByPolicyCount=1, isDefault=False))
        print('Adding payment demo markers to', GUARD, flush=True)
        client.request('PUT', path, settings)
        verify_action_guard(client.request('GET', path), settings)
    return policy['policyId']


def user_key(client, state, save, endpoint_id, owner_id, policy_id, *, name=KEY, slot='payment_mcp', policy=POLICY):
    """Save the one-time secret immediately. Never rotate or reuse an unrelated key."""
    old = find(client, KEYS, name, 'keyName')
    route = state.get(slot, {})
    if not owner_id:
        raise RestoreError('Missing MCP user identity')
    if route.get('ownerId') and route['ownerId'] != owner_id:
        raise RestoreError('Saved MCP owner changed. Refusing key reuse.')
    scope = dict(keyName=name, keyType='user', scope='global', useAllModelAccess=False,
                 providerAccess=[], modelGroups=[], useAllMcpAccess=False, mcpEndpointIds=[endpoint_id])
    if old is None:
        print('Creating MCP user key:', name, flush=True)
        body = dict(scope, workspaceId=None, projectId=None, assignedUserId=owner_id, policyIds=[],
                    mcpPolicyIds=[policy_id], mcpPermissions={}, mcpRemovedServerIds=[],
                    budgetWindows=dict.fromkeys(['hourly', 'daily', 'weekly', 'monthly']),
                    tpm=None, rpm=None, expiresAt=None)
        # Preserve the previous ownerless key and its one-time secret on upgrade.
        if route and (slot != 'payment_mcp' or route.get('ownerId') or 'payment_mcp_service' in state):
            raise RestoreError('Saved MCP key missing from the portal. Refusing rotation.')
        result = client.request('POST', KEYS, body)
        if not result.get('secretKey'):
            raise RestoreError('MCP user key response lacks a secret. Inspect the portal.')
        if route:
            state['payment_mcp_service'] = route
        route = state[slot] = dict(id=result['id'], ownerId=owner_id, secretKey=result['secretKey'])
        save()
    elif old['id'] != route.get('id') or not route.get('secretKey'):
        raise RestoreError('Existing MCP user key does not match private state. Refusing rotation.')
    path = KEYS + '/' + route['id']
    expected = dict(scope, id=route['id'], owner={'id': owner_id})
    detail = client.request('GET', path)
    # Upgrade only the saved, previously unprotected demo key. Never replace a custom policy.
    if old is not None and detail.get('mcpPolicyIds') == []:
        subset(expected, detail, 'MCP user key')
        print('Assigning MCP policy:', policy, flush=True)
        client.request('PUT', path, {'mcpPolicyIds': [policy_id]})
        detail = client.request('GET', path)
    # Build 0082 accepts IDs on write but returns {id, assignedByOrg} on read.
    assignments = detail.get('mcpPolicyIds')
    if isinstance(assignments, list):
        assignments = [item.get('id') if isinstance(item, dict) else item for item in assignments]
    if assignments != [policy_id]:
        raise RestoreError('Expected only ' + policy + ' on ' + name + '. Check MCP policy assignments.')
    subset(expected, detail, 'MCP user key')
    return route


class SessionHelperOnly(RestoreError):
    """The gateway authenticated the caller but advertised no upstream tools."""


def verify_tools(url, key, tool_name='read_file'):
    """Check streamable HTTP discovery before changing the Open WebUI integration."""
    opener = urllib.request.build_opener(NoRedirect())
    headers = {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
               'Accept': 'application/json, text/event-stream'}

    def rpc(method, params, notify=False):
        try:
            return send(method, params, notify)
        except urllib.error.HTTPError as error:
            raise RestoreError(f'MCP gateway {method}: HTTP {error.code}. '
                               'Check the MCP gateway log for caller identity or upstream errors.') from None

    def send(method, params, notify):
        body = dict(jsonrpc='2.0', method=method, params=params)
        if not notify:
            body['id'] = str(uuid4())
        request = urllib.request.Request(url, json.dumps(body).encode(), headers)
        with opener.open(request, timeout=20) as response:
            if notify:
                return
            if method == 'initialize' and response.headers.get('Mcp-Session-Id'):
                headers['Mcp-Session-Id'] = response.headers['Mcp-Session-Id']
            if response.headers.get_content_type() == 'text/event-stream':
                for line in response:
                    if line.startswith(b'data:'):
                        message = json.loads(line[5:])
                        if message.get('id') == body['id']:
                            break
                else:
                    raise RestoreError('Missing MCP event for ' + method)
            else:
                message = json.load(response)
            if message.get('id') != body['id'] or 'result' not in message:
                raise RestoreError('MCP gateway rejected ' + method)
            return message['result']

    try:
        info = rpc('initialize', dict(protocolVersion='2025-03-26', capabilities={},
                                      clientInfo=dict(name='payment-demo', version='1.0')))
        headers['MCP-Protocol-Version'] = info['protocolVersion']
        rpc('notifications/initialized', {}, True)
        catalog = rpc('tools/list', {})
        tools = catalog.get('tools', [])
        names = [tool['name'] for tool in tools]
        if names == ['faig__get_gtw_session_id'] and not catalog.get('nextCursor'):
            raise SessionHelperOnly('FortiAIGate returned only the session helper. '
                                    'Check endpoint access and upstream discovery for ' + tool_name)
        if sum(name == tool_name or name.endswith('_' + tool_name) for name in names) != 1:
            raise RestoreError('Expected exactly one FortiAIGate MCP tool named ' + tool_name)
        print('Verified FortiAIGate MCP tool discovery:', len(tools), flush=True)
    finally:
        if 'Mcp-Session-Id' in headers:
            try:
                with opener.open(urllib.request.Request(url, headers=headers, method='DELETE'), timeout=5):
                    pass
            except OSError:
                pass  # Session termination is optional for streamable HTTP.


def verify_endpoint(endpoint, server_id, allow_all_workspaces, name=ENDPOINT, server_name=SERVER):
    """Check both attachment representations before provisioning a service key."""
    subset({'name': name}, endpoint, 'MCP endpoint')
    ids = endpoint.get('attachedServerIds')
    servers = endpoint.get('servers')
    if ids is None and servers is None:
        raise RestoreError(f'Missing server list on {name}')
    if ids is not None and ids != [server_id]:
        raise RestoreError(f'Unexpected attachedServerIds on {name}. Expected only ' + server_name)
    if servers is not None and [row['id'] for row in servers] != [server_id]:
        raise RestoreError(f'Unexpected servers on {name}. Expected only ' + server_name)
    if endpoint.get('workspaceId') or endpoint.get('workspace'):
        raise RestoreError(f'{name} belongs to a workspace. Expected a global endpoint.')
    if endpoint.get('sharedWorkspaces') or endpoint.get('sharedWorkspaceIds'):
        raise RestoreError(f'Unexpected explicit workspace shares on {name}')
    if not isinstance(endpoint.get('applyToAllOrg'), bool):
        raise RestoreError(f'Cannot verify {name} workspace sharing')
    if endpoint['applyToAllOrg'] and not allow_all_workspaces:
        raise RestoreError(f'FortiAIGate reports {name} shared with all workspaces. '
                           'The demo plan requires private sharing.')


def ensure_server_tools(client, server, required, *, exclusive=False):
    """Populate the static catalog for private MCP servers before issuing keys."""
    path = SERVERS + '/' + server['id']
    name = server['name']

    def catalog(record):
        tools = record.get('availableTools') or []
        if not isinstance(tools, list) or any(not isinstance(t, dict) or not t.get('name') for t in tools):
            raise RestoreError('Invalid MCP tool catalog for ' + name)
        names = [t['name'] for t in tools]
        if exclusive and names and names != [required]:
            raise RestoreError('Unexpected tools on ' + name + '. Expected only ' + required)
        return names

    if required in catalog(server):
        return
    print('Discovering MCP server tools:', name, flush=True)
    result = client.request('POST', path + '/discover')
    if isinstance(result, dict) and result.get('skippedToolCount'):
        raise RestoreError('FortiAIGate skipped tools during discovery for ' + name)
    refreshed = client.request('GET', path)
    subset({k: server[k] for k in ('id', 'name', 'connectionUrl', 'authType')}, refreshed, name)
    if required not in catalog(refreshed):
        raise RestoreError(f'{name} discovery did not publish {required}. '
                           'Check MCP Servers → Discover and the private upstream connection.')


def configure_gateway(client, plan, state, save, platform, token, *, ensure_owner, detector_id, marker_id, per_user=False):
    upstream = file_server(plan['openwebui'])['url']
    compose = platform == 'compose'
    if compose and not re.fullmatch('[0-9a-f]{64}', token):
        raise RestoreError('Missing or invalid Compose MCP token')
    settings = dict(name=SERVER, transport='http', connectionUrl=upstream, verifyTls=compose,
                    authType='api_key' if compose else 'none', identityScheme='none')
    body = dict(settings, authenticationValue=token) if compose else settings
    server = ensure_resource(client, SERVERS, body)
    # Build 0082 reads back "user" for the API-key upstream. Keep the stored credential.
    expected = settings
    if compose and server.get('identityScheme') in ('user', 'none'):
        expected = dict(settings, identityScheme=server['identityScheme'])
    subset(expected, server, 'MCP File Server')
    if not compose:
        ensure_server_tools(client, server, 'read_file')
    endpoint = ensure_resource(client, ENDPOINTS, dict(name=ENDPOINT, audience='',
                               attachedServerIds=[server['id']], applyToAllOrg=False, sharedWorkspaceIds=[]))
    verify_endpoint(endpoint, server['id'], plan.get('allow_payment_endpoint_all_workspaces') is True)
    url = gateway_url(plan['admin_url'], endpoint['remoteUrl'])
    if endpoint.get('auth', {}).get('allowDefaultUserKeys') is False:
        raise RestoreError('payment-demo does not allow default user keys. Check endpoint authentication.')
    policy_id = ensure_action_policy(client, endpoint['id'], detector_id, marker_id)
    if per_user:
        return dict(url=url, endpointId=endpoint['id'], serverId=server['id'], policyId=policy_id)
    owner_id = ensure_owner(endpoint['id'], server['id'])
    route = user_key(client, state, save, endpoint['id'], owner_id, policy_id)
    verify_tools(url, route['secretKey'])
    route.update(url=url, endpointId=endpoint['id'], serverId=server['id'])
    save()
    print('Open WebUI MCP endpoint:', url, flush=True)


# FortiAIGate 8.0.3 manages the caller's virtual key when creating a custom agent.
AGENTS = '/api/v1/admin/agents'
CALLER = 'invoice-assistant'
RECEIVER = 'payment-approval'
REVIEW = 'invoice-review'


def ensure_invoice_agent(client, state, save, endpoint_id, server_id, policy_id):
    """Issue one managed agent key and refuse adoption or rotation on a mismatch."""
    agent = find(client, AGENTS, CALLER, 'agentName')
    saved = state.get('invoice_agent')
    access = dict(agentName=CALLER, agentType='custom', creationPortal='org',
                  modelIds=[], llmPolicyIds=[], policyIds=[policy_id], workspaceId=None,
                  applyToAllOrg=False, sharedWorkspaceIds=[], mcpServerIds=[server_id],
                  endpointIds=[endpoint_id], mcpEndpointIds=[endpoint_id])
    if agent is None:
        if saved is not None:
            raise RestoreError('Saved invoice-assistant is missing. Refusing key rotation.')
        body = dict(access, mcpPermissions={}, mcpEndpointRemovedServerIds={},
                    mcpEndpointPermissions={endpoint_id: {}})
        result = client.request('POST', AGENTS, body)
        agent = result['agent']
        if not result.get('secretKey'):
            raise RestoreError('FortiAIGate returned no invoice-assistant secret. Check Agents.')
        saved = state['invoice_agent'] = dict(agentId=agent['agentId'], keyId=agent['virtualKeyId'],
                                             secretKey=result['secretKey'])
        save()
    if not saved or not saved.get('secretKey') or agent['agentId'] != saved.get('agentId'):
        raise RestoreError('Invoice Assistant does not match private state. Refusing key reuse.')
    # Build 0082 lists identity and sharing only. The detail response expands grants.
    subset(dict(agentId=saved['agentId'], virtualKeyId=saved['keyId']), agent, CALLER)
    detail = client.request('GET', AGENTS + '/' + saved['agentId'])
    subset(dict(agentId=saved['agentId'], agentName=CALLER, agentType='custom', creationPortal='org',
                virtualKey={'id': saved['keyId']}, workspace=None, applyToAllOrg=False, sharedWorkspaces=[],
                modelIds=[], llmPolicies=[], policies=[{'policyId': policy_id}], inheritMcpServers=False,
                mcpServers=[{'id': server_id}], endpoints=[{'id': endpoint_id}], mcpEndpointIds=[endpoint_id],
                mcpEndpoints=[{'id': endpoint_id, 'serverIds': [server_id]}]), detail, CALLER)
    return saved


def configure_invoice_review(client, state, save, platform, detector_ids, allow_sharing, *, per_user=False):
    """Inspect the handoff on a separate endpoint, leaving WebUI's route intact."""
    upstream = {'compose': 'http://payment:8081/mcp',
                'eks': 'http://payment.faig-a2a.svc.cluster.local:8081/mcp'}[platform]
    settings = dict(name=RECEIVER, transport='http', connectionUrl=upstream,
                    verifyTls=False, authType='none', identityScheme='none')
    server = ensure_resource(client, SERVERS, settings)
    subset(settings, server, RECEIVER)
    ensure_server_tools(client, server, 'review_invoice', exclusive=True)
    endpoint = ensure_resource(client, ENDPOINTS, dict(name=REVIEW, audience='',
                               attachedServerIds=[server['id']], applyToAllOrg=False, sharedWorkspaceIds=[]))
    verify_endpoint(endpoint, server['id'], allow_sharing, REVIEW, RECEIVER)
    url = gateway_url(client.base, endpoint['remoteUrl'])
    if url == state.get('payment_mcp', {}).get('url'):
        raise RestoreError('Review and WebUI endpoints must be separate')
    settings = dict(name='Invoice Review Action Guard', description='Inspect agent invoice handoffs',
                    target='mcp', detectorIds=detector_ids, denySuspiciousCharacters=False)
    guard = ensure_resource(client, GUARDS, settings)
    verify_action_guard(guard, settings)
    binding = dict(name='invoice-review-mcp', inheritEndpoints=False, applyToAllOrg=False,
                   endpoints=[dict(id=endpoint['id'], name=REVIEW)],
                   guardrails=[dict(id=guard['id'], name=guard['name'])])
    policy = ensure_resource(client, POLICIES, dict(binding, description='Payment Approval only',
                             humanApproval=False, sharedWorkspaceIds=[]), 'policyId')
    verify_policy(binding, policy)
    route = ensure_invoice_agent(client, state, save, endpoint['id'], server['id'], policy['policyId'])
    if per_user:
        # The registered agent key has no human owner on build 0082.
        return dict(url=url, endpointId=endpoint['id'], serverId=server['id'], policyId=policy['policyId'])
    verify_tools(url, route['secretKey'], 'review_invoice')
    route.update(url=url, endpointId=endpoint['id'])
    save()
