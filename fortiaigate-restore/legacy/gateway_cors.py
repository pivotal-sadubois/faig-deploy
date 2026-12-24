"""Configure narrowly scoped Open WebUI CORS on an AWS ALB ingress.

Reference: AWS Load Balancer Controller listener-attributes and fixed-response
action annotations. HTTPS response headers apply to this ingress's listener;
the origin is exact, no cookie credentials are allowed, and only the gateway
path gets an OPTIONS handler. Backend authentication remains unchanged.
"""
import copy
import json
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from restore_config import RestoreError, backup_path, save_private


PREFIX = 'alb.ingress.kubernetes.io/'
LISTENER = PREFIX + 'listener-attributes.HTTPS-443'
ACTION = 'openwebui-cors-preflight'


def parse_attributes(value):
    result = {}
    for part in re.split(r'(?<!\\),', value or ''):
        if not part.strip():
            continue
        if '=' not in part:
            raise RestoreError('Malformed existing ALB listener attributes')
        key, val = part.split('=', 1)
        result[key.strip()] = val.replace('\\,', ',').strip()
    return result


def desired_ingress(current, gateway_host, origin):
    desired = copy.deepcopy(current)
    spec = desired['spec']
    annotations = desired['metadata'].setdefault('annotations', {})
    if spec.get('ingressClassName') != 'alb' or annotations.get(PREFIX + 'group.name'):
        raise RestoreError('Expected a dedicated ALB ingress; refusing shared-listener CORS changes')
    listeners = json.loads(annotations.get(PREFIX + 'listen-ports', '[]'))
    if {'HTTPS': 443} not in listeners:
        raise RestoreError('Expected HTTPS listener on port 443')
    rules = [r for r in spec['rules'] if r.get('host') == gateway_host]
    if len(rules) != 1:
        raise RestoreError('Gateway hostname does not uniquely match ingress')
    paths = rules[0]['http']['paths']
    if not any(p.get('path') == '/ai' and p['backend'].get('service', {}).get('name') == 'llm-gateway' for p in paths):
        raise RestoreError('Expected /ai route to llm-gateway is missing')
    values = parse_attributes(annotations.get(LISTENER, ''))
    updates = {
        'routing.http.response.access_control_allow_origin.header_value': origin,
        'routing.http.response.access_control_allow_methods.header_value': 'GET,POST,OPTIONS',
        'routing.http.response.access_control_allow_headers.header_value': 'Authorization,Content-Type',
        # AWS accepts only "true" or an empty reset value, not "false".
        # Empty keeps Access-Control-Allow-Credentials absent.
        'routing.http.response.access_control_allow_credentials.header_value': '',
        'routing.http.response.access_control_max_age.header_value': '600',
    }
    previous_origin = values.get('routing.http.response.access_control_allow_origin.header_value')
    if previous_origin and previous_origin != origin:
        raise RestoreError('A different CORS origin is already configured; refusing to overwrite it')
    values.update(updates)
    annotations[LISTENER] = ','.join(k + '=' + v.replace(',', '\\,') for k, v in values.items())
    annotations[PREFIX + 'actions.' + ACTION] = json.dumps({
        'type': 'fixed-response', 'fixedResponseConfig': {
            'contentType': 'text/plain', 'statusCode': '200', 'messageBody': 'CORS preflight'}}, separators=(',', ':'))
    annotations[PREFIX + 'conditions.' + ACTION] = json.dumps([
        {'field': 'http-request-method', 'httpRequestMethodConfig': {'values': ['OPTIONS']}},
        {'field': 'http-header', 'httpHeaderConfig': {'httpHeaderName': 'Origin', 'values': [origin]}}
    ], separators=(',', ':'))
    route = {'path': '/ai/openai/v1', 'pathType': 'Prefix', 'backend': {
        'service': {'name': ACTION, 'port': {'name': 'use-annotation'}}}}
    existing = [p for p in paths if p['backend'].get('service', {}).get('name') == ACTION]
    if existing and existing != [route]:
        raise RestoreError('Existing CORS route differs from the managed route')
    if not existing:
        paths.insert(0, route)
    return desired


def kubectl(config, *args):
    command = ['kubectl', '--context', config['context'], '-n', config['namespace'], *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RestoreError('Gateway CORS kubectl command failed; check current cluster access and controller events')
    return result.stdout


def ensure_gateway_cors(plan, directory, apply=False):
    config = plan.get('gateway_cors', {})
    if not config.get('enabled') or not plan.get('openwebui', {}).get('enabled'):
        return
    origin = plan['openwebui']['url'].rstrip('/')
    host = urlsplit(plan['admin_url']).hostname
    current = json.loads(kubectl(config, 'get', 'ingress', config['ingress'], '-o', 'json', '--request-timeout=20s'))
    desired = desired_ingress(current, host, origin)
    before_annotations = current['metadata'].get('annotations', {})
    changed_annotations = {k: v for k, v in desired['metadata']['annotations'].items() if before_annotations.get(k) != v}
    if not changed_annotations and desired['spec']['rules'] == current['spec']['rules']:
        print('Gateway CORS ingress already configured.', flush=True)
        return
    if not apply:
        print('Gateway CORS ingress requires an update for origin ' + origin, flush=True)
        return
    backup = backup_path(directory, 'gateway-cors-before.json')
    if not backup.exists():
        save_private(backup, current)
    patch = [{'op': 'test', 'path': '/metadata/resourceVersion', 'value': current['metadata']['resourceVersion']}]
    if 'annotations' not in current['metadata']:
        patch.append({'op': 'add', 'path': '/metadata/annotations', 'value': {}})
    for key, value in changed_annotations.items():
        escaped = key.replace('~', '~0').replace('/', '~1')
        patch.append({'op': 'add', 'path': '/metadata/annotations/' + escaped, 'value': value})
    if desired['spec']['rules'] != current['spec']['rules']:
        patch.append({'op': 'replace', 'path': '/spec/rules', 'value': desired['spec']['rules']})
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / 'patch.json'
        file.write_text(json.dumps(patch))
        kubectl(config, 'patch', 'ingress', config['ingress'], '--type=json', '--patch-file', str(file))
    print('Gateway CORS ingress patched; waiting for the load-balancer controller to reconcile.', flush=True)
