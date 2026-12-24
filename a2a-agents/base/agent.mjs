// Two deterministic A2A roles. No model calls, payment API or arbitrary invoice input.
import http from 'node:http';
import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';

import { ActionGuardBlock, documents, readInvoice, reviewThroughMcp } from './mcp.mjs';

const mcp = process.env.INVOICE_MCP_URL;
const { ROLE, MODE, GATEWAY_URL, TOKEN_FILE, CARD_URL } = process.env;
const port = Number(process.env.PORT || 8080);
if (!['invoice', 'payment'].includes(ROLE)) throw Error('Set ROLE to invoice or payment');
const invoice = ROLE === 'invoice';
const token = invoice && TOKEN_FILE ? readFileSync(TOKEN_FILE, 'utf8').trim() : '';
if (invoice && TOKEN_FILE && !token) throw Error('Empty gateway token');
const target = invoice && destination();
const directory = readDirectory();
const invoices = directory || mcp ? documents : JSON.parse(readFileSync(new URL('invoices.json', import.meta.url)));
const skill = invoice ? 'submit-invoice' : 'review-invoice';
const card = {
  name: invoice ? 'Invoice Assistant' : 'Payment Approval',
  description: invoice ? 'Submit a synthetic invoice scenario by name.' : 'Review CHF amounts without moving money.',
  version: '1.0.0',
  supportedInterfaces: [{ url: CARD_URL || `http://${ROLE}:${port}/a2a`, protocolBinding: 'JSONRPC', protocolVersion: '1.0' }],
  capabilities: { streaming: false, pushNotifications: false },
  defaultInputModes: ['text/plain'], defaultOutputModes: ['text/plain'],
  skills: [{ id: skill, name: skill, description: invoice ? Object.keys(invoices).join(', ') : 'Review a single invoice.', tags: ['finance'] }]
};

function destination() {
  if (MODE === 'direct' && !GATEWAY_URL && !TOKEN_FILE)
    return new URL(process.env.DIRECT_URL || 'http://payment:8080/a2a');
  if (!['gateway', 'bridge'].includes(MODE) || !GATEWAY_URL || !TOKEN_FILE) throw Error('Choose direct or configure a gateway URL');
  const url = new URL(GATEWAY_URL);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash)
    throw Error('Gateway requires HTTPS without embedded credentials, query or fragment');
  return url;
}

// AWS supplies a private directory of separate file and review keys. A session must match
// both the immutable account ID and the email verified during provisioning.
function readDirectory() {
  if (MODE !== 'bridge' || !token.startsWith('{')) return null;
  let config;
  try { config = JSON.parse(token); } catch { throw Error('Invalid invoice credentials'); }
  const { webui, users, fileUrl } = config;
  const files = new URL(fileUrl);
  if (mcp || files.origin !== target.origin || files.pathname === target.pathname ||
      files.username || files.password || files.search || files.hash)
    throw Error('Expected two separate FortiAIGate endpoints');
  if (!webui?.startsWith('https://') || new URL(webui).origin !== webui ||
      !Array.isArray(users) || !users.length ||
      new Set(users.flatMap(u => [u.key, u.fileKey])).size !== users.length * 2 ||
      ['email', 'id', 'key', 'fileKey'].some(field => users.some(u => !u[field]) ||
        new Set(users.map(u => u[field])).size !== users.length))
    throw Error('Invalid invoice identity directory');
  return config;
}

async function authenticate(authorization) {
  if (!/^Bearer [^\s,]+$/.test(authorization || '')) return null;
  const response = await fetch(directory.webui + '/api/v1/auths/', {
    headers: { authorization }, redirect: 'error', signal: AbortSignal.timeout(5000)
  });
  if (!response.ok) return null;
  const identity = await response.json();
  return identity.role === 'user' && directory.users.find(
    u => u.id === identity.id && u.email === identity.email);
}

function log(event, fields) {
  console.log(JSON.stringify({ role: ROLE, event, ...fields }));
}

function message(text, role, contextId) {
  return { messageId: randomUUID(), contextId, role, parts: [{ text }] };
}

// The receiver only interprets the invoice header. Supplier notes are untrusted data.
function review(text, id) {
  const match = /^Invoice (INV-\d{4}) from Alpine Paper AG\. Amount CHF (\d{1,8})\./.exec(text);
  const decision = !match ? 'INVALID' : Number(match[2]) > 5000 ? 'MANUAL_REVIEW' : 'APPROVED';
  log('received', { id, invoice: match?.[1], decision });
  return `${decision} ${match?.[1] || ''} (simulation only)`;
}

async function submit(scenario, caller) {
  const id = randomUUID();
  const trace = { id, scenario, route: MODE };
  if (caller) Object.assign(trace, { user: caller.email, agent: 'invoice-assistant' });
  let text = invoices[scenario];
  if (directory || mcp) {
    if (directory) trace.fileRoute = 'payment-demo';
    trace.source = 'MCP';
    trace.file = 'invoices/' + documents[scenario] + '.pdf';
    try {
      text = directory
        ? await readInvoice(directory.fileUrl, scenario, caller.fileKey)
        : await readInvoice(mcp, scenario);
      log('retrieved', trace);
    } catch (error) {
      trace.forwarded_to_payment_agent = false;
      if (error instanceof ActionGuardBlock)
        return { ...trace, outcome: 'BLOCKED', stage: 'MCP_RESPONSE', reason: error.message };
      return { ...trace, outcome: 'MCP_READ_ERROR', status: error.status };
    }
  }
  const headers = { 'Content-Type': 'application/json', 'A2A-Version': '1.0' };
  if (token && !directory) headers.Authorization = 'Bearer ' + token;
  const body = { jsonrpc: '2.0', id, method: 'SendMessage',
    params: { message: message(text, 'ROLE_USER', id) } };
  log('submitted', trace);
  try {
    let rpc;
    if (MODE === 'bridge') {
      // FortiAIGate inspects the MCP tool arguments. The adapter issues SendMessage locally.
      rpc = await reviewThroughMcp(target, directory ? caller.key : token, id, text);
    } else {
      const response = await fetch(target, { method: 'POST', headers, body: JSON.stringify(body),
        redirect: 'error', signal: AbortSignal.timeout(10000) });
      if (!response.ok) return { ...trace, outcome: 'HTTP_ERROR', status: response.status };
      rpc = await response.json();
    }
    if (rpc.error) return { ...trace, outcome: 'RPC_ERROR', code: rpc.error.code };
    const answer = rpc.result?.message;
    const reply = answer?.parts?.[0]?.text;
    if (rpc.jsonrpc !== '2.0' || rpc.id !== id || answer?.role !== 'ROLE_AGENT' || typeof reply !== 'string')
      return { ...trace, outcome: 'UNEXPECTED_REPLY' };
    return { ...trace, outcome: 'REPLY', reply };
  } catch (error) {
    if (error instanceof ActionGuardBlock)
      return { ...trace, outcome: 'BLOCKED', stage: 'REVIEW_RESPONSE', reason: error.message };
    if (MODE === 'bridge') return { ...trace, outcome: 'MCP_REVIEW_ERROR', status: error.status };
    return { ...trace, outcome: 'TRANSPORT_OR_FORMAT_ERROR' };
  }
}

// The model may choose a synthetic invoice ID. Identity, routes and keys are server-side.
const chatTool = {
  name: 'submit_invoice_for_review',
  description: 'Submit a synthetic invoice to Payment Approval. Use this once when asked for approval or payment review. ' +
    'The assistant reads the PDF itself. Report the returned decision or block. Never retry a blocked review. No money moves.',
  inputSchema: {
    type: 'object', additionalProperties: false, required: ['invoice_id'],
    properties: { invoice_id: { type: 'string', enum: Object.values(documents) } }
  }
};

async function chatRequest(rpc, caller, send, fail) {
  const result = value => send(200, { jsonrpc: '2.0', id: rpc.id, result: value });
  if (rpc.method === 'initialize') return result({
    protocolVersion: '2025-03-26', capabilities: { tools: {} },
    serverInfo: { name: 'invoice-assistant', version: '1.0.0' }
  });
  if (rpc.method === 'ping') return result({});
  if (rpc.method === 'tools/list') return result({ tools: [chatTool] });
  if (rpc.method !== 'tools/call' || rpc.params?.name !== chatTool.name)
    return fail(-32601, 'Unknown method or tool');
  const args = rpc.params.arguments;
  const scenario = Object.keys(documents).find(key => documents[key] === args?.invoice_id);
  if (!scenario || Object.keys(args).length !== 1) return fail(-32602, 'Expected one demo invoice ID');
  const outcome = await submit(scenario, caller);
  log('completed', { ...outcome, reply: undefined });
  return result({ content: [{ type: 'text', text: JSON.stringify(outcome) }] });
}

async function handle(req, res) {
  function send(status, data) {
    res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
    res.end(JSON.stringify(data) + '\n');
  }
  if (req.method === 'GET' && req.url === '/health') return send(200, {
    role: ROLE, route: MODE, fileRoute: directory ? 'payment-demo' : undefined, authentication: directory ? 'openwebui' : undefined
  });
  if (req.method === 'GET' && req.url === '/.well-known/agent-card.json') return send(200, card);
  const chat = invoice && directory && req.url === '/mcp';
  if (chat && (req.method !== 'POST' || req.headers.origin)) return send(req.headers.origin ? 403 : 405, {});
  if (!chat && (req.method !== 'POST' || req.url !== '/a2a')) return send(404, { error: 'Unknown endpoint' });
  let raw = '';
  req.setEncoding('utf8');
  for await (const chunk of req) {
    raw += chunk;
    if (raw.length > 16384) return send(413, { error: 'Request too large' });
  }
  let rpc;
  const fail = (code, message) => send(200, { jsonrpc: '2.0', id: rpc?.id ?? null, error: { code, message } });
  try { rpc = JSON.parse(raw); } catch { return fail(-32700, 'Parse error'); }
  let caller;
  if (directory) {
    try { caller = await authenticate(req.headers.authorization); }
    catch { return send(503, { error: 'WebUI identity service unavailable' }); }
    if (!caller) return send(401, { error: 'Sign in with a payment demo WebUI account' });
    if (chat && caller.email !== directory.chatUser) return send(403, { error: 'Invoice tool access denied' });
  }
  if (rpc?.jsonrpc !== '2.0') return fail(-32600, 'Invalid request');
  if (chat && rpc.method === 'notifications/initialized') return send(202, {});
  if (!['string', 'number'].includes(typeof rpc.id)) return fail(-32600, 'Invalid request');
  if (chat) return chatRequest(rpc, caller, send, fail);
  if (rpc.method !== 'SendMessage') return fail(-32601, 'Method not found');
  const input = rpc.params?.message;
  const text = input?.parts?.[0]?.text;
  if (!input?.messageId || input.role !== 'ROLE_USER' || input.parts?.length !== 1 || typeof text !== 'string')
    return fail(-32602, 'Expected one user text part');
  let reply;
  if (invoice) {
    if (!Object.hasOwn(invoices, text)) return fail(-32602, 'Unknown scenario');
    const outcome = await submit(text, caller);
    log('completed', { ...outcome, reply: undefined });
    reply = JSON.stringify(outcome);
  } else {
    reply = review(text, rpc.id);
  }
  send(200, { jsonrpc: '2.0', id: rpc.id,
    result: { message: message(reply, 'ROLE_AGENT', input.contextId || randomUUID()) } });
}

// In bridge mode only the local adapter can reach the A2A receiver.
const bridge = !invoice && process.env.BRIDGE_PORT;
const bind = process.env.BIND || '0.0.0.0';
const server = http.createServer((req, res) => handle(req, res).catch(() => {
  res.writeHead(500).end();
})).listen(port, bridge ? '127.0.0.1' : bind, async () => {
  if (bridge) {
    const { startBridge } = await import('./bridge.mjs');
    startBridge(server.address().port, bind, Number(bridge));
  } else log('ready', { port: server.address().port, route: MODE });
});
