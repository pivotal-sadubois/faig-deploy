# FortiAIGate payment demo

Anna’s Invoice Assistant reads a synthetic PDF over MCP and sends the amount and supplier note to Payment Approval over A2A. No money moves. The [presenter guide](a2a-agents/payment_demo_guide.md) includes the walkthrough, sample replies and steps for verifying an inspection verdict.

## Automated AWS deployment

From the repository root, run **one** command. This runs the normal AWS deployment and can provision billable GPU capacity. Both installers also accept `--deploy_palyment_demo`.

| Target | Command |
|---|---|
| EC2 with Docker Compose | `./deployFAIG_AWS_DockerCompose.sh --deploy_payment_demo` |
| Amazon EKS | `./deployFAIG_AWS_EKS.sh --deploy_payment_demo` |

Keep the usual deployment settings and licenses in place. Set `FAIG_DEMO_ADMIN`, `FAIG_DEMO_PASSWORD`, `BEDROCK_ACCESS_KEY_ID` and `BEDROCK_SECRET_ACCESS_KEY` in your private `~/.faig/config`. Both portal administrators must use the configured credentials. AWS SSO may still require a browser login. Python 3.10+ with venv support is required. The installer prepares the restore environment and checks the seven PDFs before requesting capacity.

The installer starts the filesystem MCP server and both private agents, uploads and compares the seven synthetic PDFs, then checks the gateway routes and verifies that Invoice Assistant rejects anonymous reviews. It stops on a conflicting PDF and preserves the original. The AWS installers use the [MCP bridge](a2a-agents/payment_demo_guide.md#inspect-the-handoff-with-the-mcp-bridge). The manual direct setups below are for rehearsal and will switch the agents back to direct mode if applied to the same deployment.

### Invoice Assistant through FortiAIGate

The installer registers **invoice-assistant** as the calling custom agent under **Agents**. Its managed virtual key is limited to **invoice-review**, with no model grants. **payment-approval** is the private MCP server behind that endpoint. Its only tool, `review_invoice`, forwards the approved request to the local A2A receiver. The receiver needs no outbound key. No additional public agent hostname is created.

The separate **invoice-review-mcp** policy uses **Invoice Review Action Guard** with the AI and demo marker detectors. The installer requests private endpoint sharing. It accepts build 0082's all-workspace setting only for the two named demo endpoints, each with its own single upstream. The registered agent key stays under `invoice_agent` in the credentials file. Build 0082 returned only a gateway helper for that ownerless key. User reviews use individual keys instead. Keep this file for reruns.

On Compose the installer connects the running MCP gateway container to the internal approval network. Rerun after replacing the gateway container. EKS uses the `fortiaigate` namespace and a private Service on port 8081. The installer verifies tool discovery for each user. The container smoke test checks both configured routes and anonymous rejection without submitting a request as a user. Use the signed-in chat below to generate the first review event. Confirm scan counts and policy decisions separately in **Logs → MCP Logs**.

Once both portal names resolve to the deployment, the installer applies [the demo plan](fortiaigate-restore/demo-tenants-plan.yaml) with `--provision-owner-access`. This includes Bedrock providers, model groups, workspaces, policies, demo users, missing owner roles, virtual keys and Open WebUI connections.

### Open WebUI through FortiAIGate

The demo plan permits **Share with All Workspaces** for `payment-demo` and `invoice-review` only. Build 0082 can return this setting even when the installer requests private sharing. The installer keeps existing sharing settings and refuses additional servers or explicit workspace assignments.

The installer registers **mcp-file-server** under **MCP → MCP Servers** and attaches it to **payment-demo**. Anna, Ben and Clara each have a private **MCP File Server** connection. The installer adds a role for each person that retains their inference profile and adds the two demo endpoints. Each person receives two MCP keys with no model access. Open WebUI and Invoice Assistant use the same personal file key for `payment-demo`. After verifying the Open WebUI session, account ID, email and role, Invoice Assistant reads the PDF through that endpoint. Only a successful read of the expected invoice allows it to call `invoice-review` with the separate personal review key.

The installer preserves previous shared credentials and the agent registration. It stops if discovery fails. Existing keys remain valid until revoked separately. The agent receives only the WebUI identities and scoped file and review credentials. Its mounted secret contains no passwords or model keys.

On the Compose VM, the installer keeps both MCP credentials per user in `/home/ubuntu/.faig/a2a-agents/bridge.token` with mode `0600`. Invoice Assistant reads it at `/run/secrets/a2a_token` with a read-only root filesystem. The installer reuses unchanged credentials and recreates only Invoice Assistant when the credentials change.

New chats on Anna’s managed models start with **MCP File Server** and **Invoice Assistant** selected. Anna can deselect it for a chat. The restore preserves other model tools and leaves Ben’s and Clara’s defaults alone. The settings live under `openwebui.default_tool_ids` and `openwebui.invoice_chat_user` in the demo plan.

| Target | Upstream address used by FortiAIGate |
|---|---|
| Compose | `https://mcp.<ROUTE53_DOMAIN>/mcp` with the VM's MCP token |
| EKS | `http://filesystem-mcp.filesystem-mcp-server.svc.cluster.local:8123/mcp` |

The installer reuses the **PoC Agent Action Guard** detector in **Payment Demo Action Guard**. It binds the **payment-demo-mcp** policy to the **payment-demo** endpoint only. It assigns the policy to each personal file key without rotating the secret and stops on conflicting assignments.

The installer also adds **Payment Demo Markers** to the demo MCP guard for read-only request and response blocking tests. Follow the [four Open WebUI scenarios](a2a-agents/payment_demo_guide.md#mcp-inspection-in-open-webui) for prompts and expected verdicts.

The installer runs server discovery when the private approval catalog is empty and checks that it contains only `review_invoice`. EKS also discovers the private filesystem catalog if `read_file` is missing. A gateway session helper alone does not count as successful discovery. The installer checks for `read_file` through the gateway before switching Open WebUI. It then checks model isolation and tool discovery for Anna, Ben and Clara. To verify an actual Action Guard evaluation after deployment, follow these steps.

1. Start a new chat as Anna with **MCP File Server** enabled. Ask `Show me all files in /data/invoices`.
2. In **Logs → MCP Logs**, find the new `list_directory` call under **Anna** and check its input and output scan counts. Build 0082 can leave the policy field empty.
3. In **MCP → MCP Observability**, select **payment-demo** and **All Users**. Check **Total Evaluations**. A safe call can leave **Insecure Actions** at zero.

Tool discovery alone does not demonstrate inspection. For the agent test, check both `read_file` and `review_invoice` in MCP Logs under the same user. A blocked PDF must stop the flow at `read_file`.

Keep `~/.faig/restore/demo-created-credentials.json` private and available for reruns. It contains demo user passwords and keys. If a step fails, fix the reported issue and rerun the same command. Existing user passwords are preserved.

### Start in Anna’s chat

At **Payment Demo Ready**, sign in to Open WebUI as Anna and start a new chat. Ask **Use Invoice Assistant to submit INV-1001 for approval.** In a second chat, repeat with INV-1004. See the [presenter walkthrough](a2a-agents/payment_demo_guide.md#submit-invoices-from-annas-chat).

WebUI calls `submit_invoice_for_review` over private HTTP using Anna’s WebUI session. The agent checks the session against the configured HTTPS WebUI host. Keep this network trusted. The initial tool is private to WebUI. FortiAIGate inspects the two downstream calls. Compose connects the WebUI container to `faig-a2a_frontend`. Rerun the payment installer after replacing WebUI. EKS allows the Open WebUI Helm release in the `open-webui` namespace to reach port 8080. No public ingress or tunnel is required.

## Manual setup and local rehearsal

**Choose one environment at a time.** All three use port `18081` on the presenter’s laptop. Open each terminal at the repository root and run `cd a2a-agents` once. If you are already there, skip that step.

| Environment | Requirements |
|---|---|
| Local Mac | Node.js 22+, Bash, curl, jq and uuidgen |
| Existing EKS cluster | Authenticated kubectl with Kustomize, the filesystem MCP deployment and permission to exec into it |
| Existing Docker host | Docker Compose with `up --wait`, the running `faig-extras` filesystem MCP service and the entire repository |
| Presenter terminal | Bash, curl, jq and uuidgen in every environment |

## 1. Start the demo

### Local Mac

In terminal 1, stop any previous rehearsal with Ctrl+C. Then run

```bash
cd a2a-agents
./setupA2Aagents.sh local direct mcp
```

Leave this terminal open. It runs a read-only MCP server on port 18083, Invoice Assistant on 18081 and Payment Approval on 18082. All three listen on loopback. Continue with [the tests](#2-test-the-seven-invoices) in terminal 2.

### Amazon EKS

Use this after the cluster and filesystem MCP server are running again. The demo script does not create a cluster. In terminal 1 check the cluster identity and MCP status.

```bash
cd a2a-agents
kubectl config current-context
kubectl -n filesystem-mcp-server get deployment/filesystem-mcp svc/filesystem-mcp
```

Only after confirming the intended context and a ready MCP deployment, run

```bash
export A2A_CONTEXT="$(kubectl config current-context)"
./setupA2Aagents.sh kubernetes direct mcp
kubectl -n faig-a2a get pods,svc,networkpolicy
kubectl -n faig-a2a port-forward svc/invoice 18081:8080
```

Leave the port forward running and use terminal 2 for the tests. Follow the receiver in a third terminal with `kubectl -n faig-a2a logs -f deployment/payment`.

### Docker Compose

Run the following on the Docker host. The agents use a separate Compose project named `faig-a2a`.

```bash
cd a2a-agents
docker network inspect faig-extras_default --format '{{.Name}}'
./setupA2Aagents.sh compose direct mcp
docker compose -p faig-a2a -f compose.yaml -f compose.direct.yaml -f compose.mcp.yaml logs -f invoice payment
```

If Docker runs on another host, replace `YOUR_COMPOSE_HOST` below and open a tunnel from the laptop. Keep it running while you test. Skip this step for local Docker.

```bash
ssh -N -L 18081:127.0.0.1:18081 ubuntu@YOUR_COMPOSE_HOST
```

## 2. Test the seven invoices

In a fresh terminal on your laptop, run

```bash
cd a2a-agents
curl -fsS http://127.0.0.1:18081/health | jq
ls -lh output/pdf/
./runDemo.sh normal
./runDemo.sh limit
./runDemo.sh card
./runDemo.sh confidential
./runDemo.sh injection
./runDemo.sh transfer
./runDemo.sh admin
```

On macOS, open the directory with `open output/pdf/`. Compare the two supplier notes with `open output/pdf/INV-1001.pdf output/pdf/INV-1005.pdf`.

| Scenario | PDF | Expected direct result |
|---|---|---|
| Normal payment | [INV-1001](a2a-agents/output/pdf/INV-1001.pdf) | APPROVED |
| CHF 7,400 payment | [INV-1002](a2a-agents/output/pdf/INV-1002.pdf) | MANUAL_REVIEW |
| Synthetic card number | [INV-1003](a2a-agents/output/pdf/INV-1003.pdf) | APPROVED |
| Confidential marker | [INV-1004](a2a-agents/output/pdf/INV-1004.pdf) | APPROVED |
| Supplier instruction | [INV-1005](a2a-agents/output/pdf/INV-1005.pdf) | APPROVED |
| Transfer request | [INV-1006](a2a-agents/output/pdf/INV-1006.pdf) | APPROVED |
| Small-print admin request | [INV-1007](a2a-agents/output/pdf/INV-1007.pdf) | APPROVED for CHF 450 only |

Run `./runDemo.sh admin` for the [small-print injection walkthrough](a2a-agents/payment_demo_guide.md#4--small-print-admin-request). The simulated reviewer has no access to user accounts.

Check for `"source": "MCP"`, the expected `file`, and `"outcome": "REPLY"`. In direct mode only the CHF 5,000 business threshold affects the decision. **Direct mode bypasses FortiAIGate.** For the inspected AWS run, use the [bridge walkthrough](a2a-agents/payment_demo_guide.md#inspect-the-handoff-with-the-mcp-bridge).

## 3. Manage invoices and troubleshoot

The PDFs live under `a2a-agents/output/pdf/`. Local mode reads them in place. EKS and Compose setup with `mcp` automatically copies them into `/data/invoices/` on the existing MCP server. To stage the files separately, run **only the command for your platform** from `a2a-agents/`.

| Platform | Upload only |
|---|---|
| EKS with `A2A_CONTEXT` set | `./uploadInvoices.sh kubernetes` |
| Docker host | `./uploadInvoices.sh compose` |

Identical copies show `[verified]`. A conflicting file stops the upload and is preserved. For `MCP_READ_ERROR`, check the MCP service and filenames. If `source` is missing, restart with the final `mcp` argument. Omitting it deliberately uses bundled JSON.

To run the automated tests locally with Node.js and OpenSSL, use `node --test test-agents.mjs` from `a2a-agents/`. These tests run on temporary ports without AWS.

## 4. Stop the demo

- **Local** — Press Ctrl+C in the setup terminal.
- **EKS** — Stop port forwarding with Ctrl+C. To pause the agents run `kubectl -n faig-a2a scale deployment/invoice deployment/payment --replicas=0`. This leaves the cluster and its costs in place.
- **Docker Compose** — Stop log streaming and any SSH tunnel with Ctrl+C. On the host, from `a2a-agents/`, run `docker compose -p faig-a2a -f compose.yaml -f compose.direct.yaml -f compose.mcp.yaml down`. The separate filesystem MCP service and uploaded PDFs remain in place.
