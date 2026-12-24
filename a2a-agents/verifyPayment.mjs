// Invoked via stdin inside the invoice container on either deployment platform.
import { randomUUID } from 'node:crypto';

const id = randomUUID();
const port = Number(process.env.PORT || 8080);
const response = await fetch(`http://127.0.0.1:${port}/a2a`, {
  method: 'POST', redirect: 'error', signal: AbortSignal.timeout(22000),
  headers: { 'Content-Type': 'application/json', 'A2A-Version': '1.0' },
  body: JSON.stringify({ jsonrpc: '2.0', id, method: 'SendMessage',
    params: { message: { role: 'ROLE_USER', messageId: id, parts: [{ text: 'normal' }] } } })
});
if (process.env.REQUIRE_USER === 'yes') {
  const health = await (await fetch(`http://127.0.0.1:${port}/health`)).json();
  if (health.authentication !== 'openwebui' || health.route !== 'bridge' || response.status !== 401)
    throw Error('Expected a protected invoice review endpoint');
  // Do not generate an audit event on behalf of a demo user during deployment.
  if (health.fileRoute !== 'payment-demo' || process.env.INVOICE_MCP_URL)
    throw Error('Expected file access through FortiAIGate only');
  process.exit(0);
}
if (!response.ok) throw Error('Invoice Assistant HTTP ' + response.status);
const rpc = await response.json();
if (rpc.id !== id || rpc.error) throw Error('Invalid Invoice Assistant response');
const result = JSON.parse(rpc.result.message.parts[0].text);
if (result.source !== 'MCP' || result.file !== 'invoices/INV-1001.pdf' ||
    result.route !== 'bridge' || result.outcome !== 'REPLY' ||
    result.reply !== 'APPROVED INV-1001 (simulation only)') {
  throw Error('MCP payment simulation failed: ' + result.outcome);
}
