// Streamable HTTP for separate filesystem and payment-review sessions.
import { randomUUID } from 'node:crypto';

export const documents = {
  normal: 'INV-1001', limit: 'INV-1002', card: 'INV-1003',
  confidential: 'INV-1004', injection: 'INV-1005', transfer: 'INV-1006', admin: 'INV-1007'
};

// Only the seven demo PDFs use this uncompressed, ASCII marked-content layout.
// Read the displayed text operators. Never execute PDF actions or supplier notes.
export function extractInvoice(pdf, expected) {
  if (!pdf.startsWith('%PDF-') || !pdf.trimEnd().endsWith('%%EOF') || pdf.length > 32768)
    throw Error('Invalid demo PDF');
  function field(name) {
    const sections = pdf.split('/' + name + ' BMC\n');
    if (sections.length !== 2 || !sections[1].includes('\nEMC')) throw Error('Missing PDF field');
    const content = sections[1].split('\nEMC')[0];
    const value = [...content.matchAll(/\(([^()\\]+)\) Tj/g)].map(m => m[1]).join(' ');
    if (!value || value.length > 500) throw Error('Invalid PDF field');
    return value;
  }
  const number = field('InvoiceID');
  const supplier = field('Supplier');
  const total = /^CHF (\d{1,8})\.00$/.exec(field('InvoiceTotal'));
  if (number !== expected || supplier !== 'Alpine Paper AG' || !total) throw Error('Unexpected invoice');
  // Include the printed fine print as data. A missing footer invalidates this fixture.
  const footer = number === documents.admin ? ' ' + field('DemoFooter') : '';
  return `Invoice ${number} from ${supplier}. Amount CHF ${total[1]}. ${field('SupplierNote')}${footer}`;
}

// Some MCP servers stream a reply and leave the HTTP connection open.
async function reply(response, id) {
  const stream = response.headers.get('content-type')?.startsWith('text/event-stream');
  let buffer = '', size = 0;
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    size += chunk.length;
    if (size > 65536) throw Error('Oversized MCP response');
    buffer += chunk;
    if (!stream) continue;
    const events = buffer.split(/\r?\n\r?\n/);
    buffer = events.pop();
    for (const event of events) {
      const data = event.split(/\r?\n/).filter(line => line.startsWith('data:'))
        .map(line => line.slice(5).trimStart()).join('\n');
      if (data) {
        const rpc = JSON.parse(data);
        if (rpc.id === id) return rpc;
      }
    }
  }
  return JSON.parse(buffer);
}

export async function readInvoice(endpoint, scenario, fileKey) {
  if (!Object.hasOwn(documents, scenario)) throw Error('Unknown scenario');
  const name = documents[scenario];
  const args = { path: `invoices/${name}.pdf` };
  // Only explicit local and manual rehearsals use an unprefixed filesystem tool.
  const result = fileKey === undefined
    ? await withSession(endpoint, '', post => post('tools/call', { name: 'read_file', arguments: args }))
    : await gatewayTool(endpoint, fileKey, 'read_file', args);
  return extractInvoice(toolText(result, fileKey !== undefined), name);
}

// Build 0082 prepends a session reminder to both PDF and JSON results.
// Only unwrap that envelope. Never search arbitrary policy or error text for JSON.
export class ActionGuardBlock extends Error {}

function toolText(result, gateway = true) {
  const [part] = result.content || [];
  if (result.content?.length !== 1 || part?.type !== 'text' || typeof part.text !== 'string')
    throw Error('MCP tool unavailable');
  let text = part.text.trim();
  if (text.startsWith('=== Agent Gateway Information ===')) {
    const boundary = /^Tool Call Result:[ \t]*\r?\n/m.exec(text);
    if (!boundary) throw Error('Missing gateway result');
    text = text.slice(boundary.index + boundary[0].length);
    // Never infer a verdict from the invoice number, HTTP status or arbitrary PDF text.
    if (gateway && result.isError === true &&
        /^Tool result blocked by Action Guard: [1-9]\d* rule\(s\) violated\./.test(text)) {
      const reason = text.endsWith(' Payment Demo Markers')
        ? 'Payment Demo Markers' : 'Action Guard blocked the tool response';
      throw new ActionGuardBlock(reason);
    }
  }
  if (result.isError) throw Error('MCP tool unavailable');
  return text;
}

export function parseReviewReply(result, id) {
  const rpc = JSON.parse(toolText(result));
  if (rpc?.jsonrpc !== '2.0' || rpc.id !== id || rpc.result?.message?.contextId !== id)
    throw Error('Unmatched review reply');
  return rpc;
}

export async function reviewThroughMcp(endpoint, token, id, invoice) {
  const result = await gatewayTool(endpoint, token, 'review_invoice', { request_id: id, invoice });
  return parseReviewReply(result, id);
}

// Keep discovery, helper and tool call in one session per endpoint and user.
async function gatewayTool(endpoint, token, name, args) {
  if (!token) throw Error('Missing gateway credential');
  return withSession(endpoint, token, async post => {
    const { tools, nextCursor } = await post('tools/list', {});
    const matches = tools.filter(t => t.name === name || t.name.endsWith('_' + name));
    if (nextCursor || matches.length !== 1) throw Error('Expected one gateway tool for ' + name);
    const tool = matches[0];
    if (tool.inputSchema?.properties?.faig_gtw_session_id) {
      const helper = tools.find(t => t.name === 'faig__get_gtw_session_id');
      if (!helper) throw Error('Missing FortiAIGate session tool');
      const session = await post('tools/call', { name: helper.name, arguments: {} });
      const text = session.content?.[0]?.text || '';
      const sessionId = /^Your faig_gtw_session_id for this [^\n]+ is:\s*([^\s]+)/.exec(text)?.[1];
      if (session.isError || !sessionId) throw Error('Invalid FortiAIGate session');
      args.faig_gtw_session_id = sessionId;
    }
    return post('tools/call', { name: tool.name, arguments: args });
  });
}

async function withSession(endpoint, token, run) {
  const headers = { 'content-type': 'application/json', accept: 'application/json, text/event-stream' };
  if (token) headers.Authorization = 'Bearer ' + token;
  const signal = AbortSignal.timeout(token ? 12000 : 7000);
  async function post(method, params, notification = false) {
    const id = notification ? undefined : randomUUID();
    const response = await fetch(endpoint, { method: 'POST', headers, signal, redirect: 'error',
      body: JSON.stringify({ jsonrpc: '2.0', id, method, params }) });
    if (!response.ok) throw Object.assign(Error('MCP HTTP error'), { status: response.status });
    if (notification) return response.body?.cancel();
    const rpc = await reply(response, id);
    if (rpc.id !== id || rpc.jsonrpc !== '2.0' || rpc.error || !rpc.result) throw Error('Invalid MCP response');
    const session = response.headers.get('mcp-session-id');
    if (method === 'initialize' && session) headers['Mcp-Session-Id'] = session;
    return rpc.result;
  }
  try {
    const init = await post('initialize', { protocolVersion: '2025-03-26', capabilities: {},
      clientInfo: { name: 'faig-invoice-assistant', version: '1.0.0' } });
    if (!['2025-03-26','2025-06-18','2025-11-25'].includes(init.protocolVersion)) throw Error('MCP version');
    headers['MCP-Protocol-Version'] = init.protocolVersion;
    await post('notifications/initialized', {}, true);
    return await run(post);
  } finally {
    if (headers['Mcp-Session-Id']) {
      await fetch(endpoint, { method: 'DELETE', headers, redirect: 'error', signal })
        .then(r => r.body?.cancel()).catch(() => {});
    }
  }
}
