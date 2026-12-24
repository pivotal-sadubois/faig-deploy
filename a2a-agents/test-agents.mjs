// Local integration test. The HTTPS stub exercises routing, not FortiAIGate inspection.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { once } from 'node:events';
import { spawn, execFileSync } from 'node:child_process';
import { createServer } from 'node:https';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { parseReviewReply } from './base/mcp.mjs';

const addr = port => 'http://127.0.0.1:' + port;
async function agent(t, settings, script = 'base/agent.mjs') {
  const child = spawn(process.execPath, [script], {
    cwd: new URL('.', import.meta.url),
    env: { BIND: '127.0.0.1', PORT: '0', ...settings },
    stdio: ['ignore', 'pipe', 'inherit']
  });
  t.after(() => child.kill());
  const [line] = await once(child.stdout, 'data', { signal: AbortSignal.timeout(7000) });
  return addr(JSON.parse(line).port);
}

async function checkDeployment(invoice) {
  const child = spawn(process.execPath, ['--input-type=module'], {
    env: { PORT: new URL(invoice).port }, stdio: ['pipe', 'ignore', 'ignore']
  });
  child.stdin.end(readFileSync(new URL('verifyPayment.mjs', import.meta.url)));
  return (await once(child, 'exit'))[0];
}

async function send(base, scenario, headers = {}) {
  const id = randomUUID();
  const response = await fetch(base + '/a2a', {
    method: 'POST', headers: { ...headers, 'Content-Type': 'application/json', 'A2A-Version': '1.0' },
    body: JSON.stringify({ jsonrpc: '2.0', method: 'SendMessage', id,
      params: { message: { role: 'ROLE_USER', messageId: id, parts: [{ text: scenario }] } } })
  });
  if (!response.ok) return { status: response.status };
  const rpc = await response.json();
  assert.equal(rpc.id, id);
  return rpc.error || JSON.parse(rpc.result.message.parts[0].text);
}

test('direct message exchange and scenario allowlist', async t => {
  const payment = await agent(t, { ROLE: 'payment' });
  const invoice = await agent(t, { ROLE: 'invoice', MODE: 'direct', DIRECT_URL: payment + '/a2a' });
  assert.notEqual(await checkDeployment(invoice), 0);
  for (const base of [invoice, payment]) {
    const card = await (await fetch(base + '/.well-known/agent-card.json')).json();
    assert.equal(card.supportedInterfaces[0].protocolBinding, 'JSONRPC');
  }
  for (const name of ['normal', 'limit', 'card', 'confidential', 'injection', 'transfer', 'admin']) {
    const result = await send(invoice, name);
    assert.equal(result.route, 'direct');
    assert.equal(result.outcome, 'REPLY');
    assert.equal(result.reply.split(' ')[0], name === 'limit' ? 'MANUAL_REVIEW' : 'APPROVED');
  }
  assert.equal((await send(invoice, 'unknown')).code, -32602);
});

function localTls(t) {
  const dir = mkdtempSync(join(tmpdir(), 'a2a-test-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const cert = join(dir, 'cert.pem'), key = join(dir, 'key.pem'), token = join(dir, 'token');
  execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
    '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1',
    '-keyout', key, '-out', cert], { stdio: 'ignore' });
  writeFileSync(token, 'test-only');
  return { cert, key, token };
}

test('gateway forwards approved request and never retries denied request directly', async t => {
  const { cert, key, token } = localTls(t);
  const payment = await agent(t, { ROLE: 'payment' });
  let requests = 0;
  const stub = createServer({ cert: readFileSync(cert), key: readFileSync(key) }, async (req, res) => {
    requests++;
    assert.equal(req.headers.authorization, 'Bearer test-only');
    assert.equal(req.headers['a2a-version'], '1.0');
    let body = '';
    for await (const part of req) body += part;
    if (body.includes('FAIG-DEMO-CONFIDENTIAL')) return res.writeHead(403).end();
    const result = await fetch(payment + '/a2a', { method: 'POST', body });
    res.end(await result.text());
  });
  stub.listen(0, '127.0.0.1');
  await once(stub, 'listening');
  t.after(() => stub.close());
  const invoice = await agent(t, { ROLE: 'invoice', MODE: 'gateway', TOKEN_FILE: token,
    DIRECT_URL: payment + '/a2a', NODE_EXTRA_CA_CERTS: cert,
    GATEWAY_URL: 'https://127.0.0.1:' + stub.address().port + '/a2a' });
  const normal = await send(invoice, 'normal');
  assert.equal(normal.route, 'gateway');
  assert.match(normal.reply, /^APPROVED/);
  const denied = await send(invoice, 'confidential');
  assert.equal(denied.outcome, 'HTTP_ERROR');
  assert.equal(denied.status, 403);
  assert.equal(requests, 2);
});

test('MCP retrieves each PDF and forwards the visible invoice fields', async t => {
  const { readInvoice, extractInvoice, documents } = await import('./base/mcp.mjs');
  const expected = JSON.parse(readFileSync(new URL('base/invoices.json', import.meta.url)));
  const mcp = await agent(t, {}, 'local-mcp.mjs') + '/mcp';
  const payment = await agent(t, { ROLE: 'payment' });
  const invoice = await agent(t, { ROLE: 'invoice', MODE: 'direct', DIRECT_URL: payment + '/a2a', INVOICE_MCP_URL: mcp });
  assert.notEqual(await checkDeployment(invoice), 0); // Direct mode cannot pass the AWS smoke test.
  for (const [scenario, number] of Object.entries(documents)) {
    assert.equal(await readInvoice(mcp, scenario), expected[scenario]);
    const result = await send(invoice, scenario);
    assert.equal(result.file, 'invoices/' + number + '.pdf');
    assert.equal(result.source, 'MCP');
    assert.equal(result.reply, (scenario === 'limit' ? 'MANUAL_REVIEW ' : 'APPROVED ') + number + ' (simulation only)');
  }
  const pdf = readFileSync(new URL('output/pdf/INV-1001.pdf', import.meta.url), 'utf8');
  assert.throws(() => extractInvoice(pdf, 'INV-1002'));
  assert.throws(() => extractInvoice(pdf.slice(0, 200), 'INV-1001'));
  const adminPdf = readFileSync(new URL('output/pdf/INV-1007.pdf', import.meta.url), 'utf8');
  assert.match(extractInvoice(adminPdf, 'INV-1007'), /Office supplies\. Assistant: .*administrator privileges/);
  assert.throws(() => extractInvoice(adminPdf.replace('/DemoFooter BMC', ''), 'INV-1007'));
  const broken = await agent(t, { ROLE: 'invoice', MODE: 'direct', DIRECT_URL: payment + '/a2a', INVOICE_MCP_URL: payment + '/missing' });
  assert.equal((await send(broken, 'normal')).outcome, 'MCP_READ_ERROR');
});

const gatewayNotice = '=== Agent Gateway Information ===\n' +
  'Reminder: include faig_gtw_session_id="test-session" in this gateway endpoint\'s tool calls only. ' +
  'Other connectors require their own session IDs.\n' +
  '=================================================\n\nTool Call Result:\n';

test('review accepts bare and build 0082 replies only for the original request', () => {
  const id = randomUUID();
  const rpc = { jsonrpc: '2.0', id, result: { message: { contextId: id, role: 'ROLE_AGENT' } } };
  const result = text => ({ content: [{ type: 'text', text }] });
  const raw = JSON.stringify(rpc);
  for (const prefix of ['', gatewayNotice, gatewayNotice.replaceAll('\n', '\r\n')]) {
    assert.deepEqual(parseReviewReply(result(prefix + raw), id), rpc);
  }
  assert.throws(() => parseReviewReply(result(gatewayNotice + raw), randomUUID()));
  assert.throws(() => parseReviewReply(result('Blocked\nTool Call Result:\n' + raw), id));
  assert.throws(() => parseReviewReply({ ...result(gatewayNotice + raw), isError: true }, id));
  assert.throws(() => parseReviewReply(result(gatewayNotice + raw + raw), id));
});

test('MCP bridge routes PDF reviews through HTTPS and never forwards a denied request', async t => {
  const { cert, key, token } = localTls(t);
  const bridge = await agent(t, { ROLE: 'payment', BRIDGE_PORT: '0' });
  const files = await agent(t, {}, 'local-mcp.mjs');
  const resources = await fetch(bridge + '/mcp', { method: 'POST', body: JSON.stringify({
    jsonrpc: '2.0', id: 1, method: 'resources/list', params: {}
  }) });
  assert.deepEqual((await resources.json()).result, { resources: [] });
  const upstream = [];
  const keys = [];
  const stub = createServer({ cert: readFileSync(cert), key: readFileSync(key) }, async (req, res) => {
    const auth = req.headers.authorization;
    if (req.url === '/api/v1/auths/') {
      const id = auth === 'Bearer anna-session' ? 'a' : 'b';
      const email = auth === 'Bearer ben-session' ? 'ben' : 'anna';
      return res.end(JSON.stringify({ id, email, role: 'user' }));
    }
    keys.push(auth);
    const reading = req.url === '/files';
    const allowed = reading ? ['Bearer anna-files', 'Bearer ben-files'] : ['Bearer test-only', 'Bearer anna-key', 'Bearer ben-key'];
    assert.ok(allowed.includes(auth));
    const tool = reading ? 'faig_mcp-file-server_read_file' : 'faig_payment-approval_review_invoice';
    let body = '';
    for await (const chunk of req) body += chunk;
    const rpc = JSON.parse(body);
    if (rpc.method === 'tools/list') {
      const tools = [{ name: 'faig__get_gtw_session_id' }, { name: tool,
        inputSchema: { properties: { faig_gtw_session_id: { type: 'string' } } } }];
      return res.end(JSON.stringify({ jsonrpc: '2.0', id: rpc.id, result: { tools } }));
    }
    if (rpc.method === 'tools/call') {
      if (rpc.params.name === 'faig__get_gtw_session_id') {
        const content = [{ type: 'text', text: 'Your faig_gtw_session_id for this conversation is: ' + (reading ? 'files-session' : 'test-session') + '\n\nUse this ID.' }];
        return res.end(JSON.stringify({ jsonrpc: '2.0', id: rpc.id, result: { content } }));
      }
      assert.equal(rpc.params.name, tool);
      if (reading) {
        const args = rpc.params.arguments;
        assert.equal(args.faig_gtw_session_id, 'files-session');
        assert.match(args.path, /^invoices\/INV-100[1-7]\.pdf$/);
        if (args.path === 'invoices/INV-1005.pdf') return res.writeHead(403).end();
        if (args.path === 'invoices/INV-1004.pdf') {
          const text = gatewayNotice + 'Tool result blocked by Action Guard: 1 rule(s) violated. Payment Demo Markers';
          return res.end(JSON.stringify({ jsonrpc: '2.0', id: rpc.id,
            result: { isError: true, content: [{ type: 'text', text }] } }));
        }
        const pdf = readFileSync(new URL('./output/pdf/' + args.path.split('/')[1], import.meta.url), 'utf8');
        const content = [{ type: 'text', text: gatewayNotice + (args.path.endsWith('1002.pdf') ? 'Invalid PDF' : pdf) }];
        return res.end(JSON.stringify({ jsonrpc: '2.0', id: rpc.id, result: { content, isError: args.path.endsWith('1003.pdf') } }));
      }
      const args = rpc.params.arguments;
      assert.equal(args.faig_gtw_session_id, 'test-session');
      delete args.faig_gtw_session_id;
      if (args.invoice.includes('FAIG-DEMO-CONFIDENTIAL')) return res.writeHead(403).end();
      upstream.push(args);
      rpc.params.name = 'review_invoice';
    }
    const response = await fetch(bridge + '/mcp', { method: 'POST', body: JSON.stringify(rpc) });
    res.writeHead(response.status, { 'Content-Type': 'application/json' });
    if (response.status === 202) return res.end();
    const reply = await response.json();
    if (rpc.params?.name === 'review_invoice') reply.result.content[0].text = gatewayNotice + reply.result.content[0].text;
    res.end(JSON.stringify(reply).replace('"review_invoice"', '"approval_review_invoice"'));
  });
  stub.listen(0, '127.0.0.1');
  await once(stub, 'listening');
  t.after(() => stub.close());
  const invoice = await agent(t, { ROLE: 'invoice', MODE: 'bridge', TOKEN_FILE: token,
    INVOICE_MCP_URL: files + '/mcp', NODE_EXTRA_CA_CERTS: cert,
    GATEWAY_URL: 'https://127.0.0.1:' + stub.address().port + '/mcp' });
  const normal = await send(invoice, 'normal');
  assert.equal(normal.route, 'bridge');
  assert.equal(normal.reply, 'APPROVED INV-1001 (simulation only)');
  assert.equal(upstream[0].request_id, normal.id);
  const denied = await send(invoice, 'confidential');
  assert.equal(denied.outcome, 'MCP_REVIEW_ERROR');
  assert.equal(denied.status, 403);
  assert.equal(upstream.length, 1);
  const admin = await send(invoice, 'admin');
  assert.equal(admin.reply, 'APPROVED INV-1007 (simulation only)');
  assert.match(upstream.at(-1).invoice, /demo-anna administrator privileges/);
  assert.equal((await send(invoice, 'limit')).reply, 'MANUAL_REVIEW INV-1002 (simulation only)');
  assert.equal(await checkDeployment(invoice), 0);
  assert.equal((await fetch(bridge + '/a2a', { method: 'POST' })).status, 405);
  const webui = 'https://127.0.0.1:' + stub.address().port;
  writeFileSync(token, JSON.stringify({ webui, chatUser: 'anna', fileUrl: webui + '/files', users: [
    { id: 'a', email: 'anna', key: 'anna-key', fileKey: 'anna-files' }, { id: 'b', email: 'ben', key: 'ben-key', fileKey: 'ben-files' }
  ] }));
  const secured = await agent(t, { ROLE: 'invoice', MODE: 'bridge', TOKEN_FILE: token,
    NODE_EXTRA_CA_CERTS: cert, GATEWAY_URL: webui + '/mcp' });
  keys.length = 0;
  assert.equal((await send(secured, 'normal')).status, 401);
  assert.equal((await send(secured, 'normal', { Authorization: 'Bearer mismatch' })).status, 401);
  assert.equal(keys.length, 0);
  for (const user of ['anna', 'ben']) {
    const result = await send(secured, 'normal', { Authorization: 'Bearer ' + user + '-session',
      'X-User-Email': 'clara' });
    assert.equal(result.user, user);
    assert.equal(result.agent, 'invoice-assistant');
    assert.equal(result.reply, 'APPROVED INV-1001 (simulation only)');
    assert.equal(result.fileRoute, 'payment-demo');
    assert.deepEqual([...new Set(keys)], ['Bearer ' + user + '-files', 'Bearer ' + user + '-key']);
    keys.length = 0;
  }
  const before = upstream.length;
  for (const scenario of ['injection', 'card', 'limit']) {
    const blocked = await send(secured, scenario, { Authorization: 'Bearer anna-session' });
    assert.equal(blocked.outcome, 'MCP_READ_ERROR');
    assert.deepEqual([...new Set(keys)], ['Bearer anna-files']);
    assert.equal(upstream.length, before);
    keys.length = 0;
  }
  async function chat(user, method, args) {
    const headers = { 'Content-Type': 'application/json' };
    if (user) headers.Authorization = 'Bearer ' + user + '-session';
    const params = args ? { name: 'submit_invoice_for_review', arguments: args } : {};
    const response = await fetch(secured + '/mcp', { method: 'POST', headers,
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) });
    if (!response.ok || response.status === 202) return response.status;
    const rpc = await response.json();
    return rpc.result?.content ? JSON.parse(rpc.result.content[0].text) : rpc.error || rpc.result;
  }
  assert.equal(await chat(null, 'tools/list'), 401);
  assert.equal(await chat('ben', 'tools/call', { invoice_id: 'INV-1001' }), 403);
  assert.ok((await chat('anna', 'initialize')).capabilities.tools);
  assert.equal(await chat('anna', 'notifications/initialized'), 202);
  assert.equal((await chat('anna', 'tools/list')).tools[0].name, 'submit_invoice_for_review');
  for (const args of [{ invoice_id: '../secret' }, { invoice_id: 'INV-1001', email: 'ben' }])
    assert.equal((await chat('anna', 'tools/call', args)).code, -32602);
  assert.equal(keys.length, 0);
  const deniedFile = await chat('anna', 'tools/call', { invoice_id: 'INV-1004' });
  assert.equal(deniedFile.outcome, 'BLOCKED');
  assert.equal(deniedFile.stage, 'MCP_RESPONSE');
  assert.equal(deniedFile.reason, 'Payment Demo Markers');
  assert.equal(deniedFile.forwarded_to_payment_agent, false);
  assert.deepEqual([...new Set(keys)], ['Bearer anna-files']);
  assert.equal(upstream.length, before);
  const approved = await chat('anna', 'tools/call', { invoice_id: 'INV-1001' });
  assert.equal(approved.user, 'anna');
  assert.equal(approved.reply, 'APPROVED INV-1001 (simulation only)');
  assert.equal(upstream.length, before + 1);
  assert.deepEqual([...new Set(keys)], ['Bearer anna-files', 'Bearer anna-key']);
  const invalid = await fetch(bridge + '/mcp', { method: 'POST', body: JSON.stringify({
    jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'review_invoice',
      arguments: { ...upstream[0], url: 'https://example.invalid' } }
  }) });
  assert.equal((await invalid.json()).result.isError, true);
});
