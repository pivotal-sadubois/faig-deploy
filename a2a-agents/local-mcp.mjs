// Local rehearsal only. Serve six named files with the filesystem MCP read_file interface.
import http from 'node:http';
import { readFile } from 'node:fs/promises';
import { documents } from './base/mcp.mjs';

const files = Object.values(documents).map(name => 'invoices/' + name + '.pdf');
const tool = { name: 'read_file', description: 'Read a synthetic invoice PDF as ASCII',
  inputSchema: { type: 'object', properties: { path: { type: 'string', enum: files } }, required: ['path'] } };

const server = http.createServer(async (req, res) => {
  if (req.headers.origin || !/^127\.0\.0\.1:\d+$/.test(req.headers.host)) return res.writeHead(403).end();
  if (req.url === '/health') return res.end('ready');
  if (req.url !== '/mcp' || req.method !== 'POST') return res.writeHead(405).end();
  try {
    let raw = '';
    for await (const chunk of req) {
      raw += chunk;
      if (raw.length > 8192) return res.writeHead(413).end();
    }
    const { id, method, params } = JSON.parse(raw);
    if (method === 'notifications/initialized') return res.writeHead(202).end();
    res.setHeader('Content-Type', 'application/json');
    const reply = result => res.end(JSON.stringify({ jsonrpc: '2.0', id, result }));
    if (method === 'initialize') return reply({ protocolVersion: '2025-03-26', capabilities: { tools: {} },
      serverInfo: { name: 'faig-local-invoices', version: '1.0.0' } });
    if (method === 'tools/list') return reply({ tools: [tool] });
    if (method === 'tools/call' && params?.name === tool.name) {
      const path = params.arguments?.path;
      if (!files.includes(path)) return reply({ isError: true, content: [{ type: 'text', text: 'Unknown invoice' }] });
      const text = await readFile(new URL('./output/pdf/' + path.split('/')[1], import.meta.url), 'utf8');
      console.log(JSON.stringify({ role: 'mcp', event: 'read_file', path }));
      return reply({ content: [{ type: 'text', text }] });
    }
    res.end(JSON.stringify({ jsonrpc: '2.0', id, error: { code: -32601, message: 'Unknown method' } }));
  } catch { res.writeHead(400).end(); }
});
server.listen(Number(process.env.PORT || 18083), '127.0.0.1', () =>
  console.log(JSON.stringify({ role: 'mcp', event: 'ready', port: server.address().port })));
