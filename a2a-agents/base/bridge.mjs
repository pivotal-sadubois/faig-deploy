// Private MCP adapter. Only the local Payment Approval agent can receive a message.
import http from 'node:http';
import { documents } from './mcp.mjs';

const tool = {
  name: 'review_invoice',
  description: 'Send one synthetic Alpine Paper invoice for simulated A2A review. No money moves.',
  inputSchema: {
    type: 'object', additionalProperties: false, required: ['request_id', 'invoice'],
    properties: { request_id: { type: 'string' }, invoice: { type: 'string', maxLength: 1024 } }
  }
};

async function forward(args, paymentPort) {
  const { request_id: id, invoice } = args || {};
  if (typeof id !== 'string' || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id) ||
      Object.keys(args).length !== 2 || typeof invoice !== 'string' || invoice.length > 1024 ||
      !Object.values(documents).includes(/^Invoice (INV-\d{4}) from Alpine Paper AG\. Amount CHF \d{1,8}\. /.exec(invoice)?.[1]))
    throw Error('Invalid demo request');

  const message = { role: 'ROLE_USER', messageId: id, contextId: id, parts: [{ text: invoice }] };
  const response = await fetch('http://127.0.0.1:' + paymentPort + '/a2a', {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(4000),
    headers: { 'Content-Type': 'application/json', 'A2A-Version': '1.0' },
    body: JSON.stringify({ jsonrpc: '2.0', id, method: 'SendMessage', params: { message } })
  });
  if (!response.ok) throw Error('Payment unavailable');
  const rpc = await response.json();
  if (rpc.id !== id || rpc.error || rpc.result?.message?.contextId !== id) throw Error('Payment failed');
  return { content: [{ type: 'text', text: JSON.stringify(rpc) }] };
}

export function startBridge(paymentPort, bind, port) {
  const server = http.createServer(async (req, res) => {
    if (req.headers.origin) return res.writeHead(403).end();
    if (req.url === '/health' && req.method === 'GET') return res.end('ready');
    if (req.url !== '/mcp' || req.method !== 'POST') return res.writeHead(405).end();
    let rpc;
    try {
      let raw = '';
      req.setEncoding('utf8');
      for await (const chunk of req) {
        raw += chunk;
        if (raw.length > 16384) return res.writeHead(413).end();
      }
      rpc = JSON.parse(raw);
    } catch { return res.writeHead(400).end(); }
    if (rpc?.jsonrpc !== '2.0') return res.writeHead(400).end();
    const { method, id, params } = rpc;
    if (method === 'notifications/initialized') return res.writeHead(202).end();
    res.setHeader('Content-Type', 'application/json');
    const reply = result => res.end(JSON.stringify({ jsonrpc: '2.0', id, result }));
    if (method === 'initialize') return reply({ protocolVersion: '2025-03-26', capabilities: { tools: {} },
      serverInfo: { name: 'payment-approval', version: '1.0.0' } });
    if (method === 'ping') return reply({});
    // A server discovery pass can enumerate resources alongside tools.
    if (method === 'resources/list') return reply({ resources: [] });
    if (method === 'tools/list') return reply({ tools: [tool] });
    if (method === 'tools/call' && params?.name === tool.name) {
      try { return reply(await forward(params.arguments, paymentPort)); }
      catch { return reply({ isError: true, content: [{ type: 'text', text: 'Payment review failed' }] }); }
    }
    res.end(JSON.stringify({ jsonrpc: '2.0', id, error: { code: -32601, message: 'Unknown method or tool' } }));
  });
  server.listen(port, bind, () => console.log(JSON.stringify({ role: 'bridge', event: 'ready', port: server.address().port })));
  return server;
}
