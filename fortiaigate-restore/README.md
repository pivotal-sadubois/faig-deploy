# FortiAIGate payment demo restore

The AWS installers run this directory’s restore code automatically. From the
repository root, choose one command. Both can provision billable GPU capacity.

```bash
./deployFAIG_AWS_DockerCompose.sh --deploy_payment_demo
# Or on EKS
./deployFAIG_AWS_EKS.sh --deploy_payment_demo
```

The installer reads the administrator credentials from `~/.faig/config`,
prepares the Python environment and applies the tenant plan. It also configures
the private agents and user-specific MCP routes. See the
[payment demo guide](../README_PAYMENT.md) for the full workflow.

## Directory guide

| File or directory | Purpose |
|---|---|
| [demo-tenants-plan.yaml](demo-tenants-plan.yaml) | Users, workspaces, models, routing, budgets and policies |
| [provision_demo.py](provision_demo.py) | Preflight, provisioning and verification |
| [restore_config.py](restore_config.py) | Shared API client, authentication, validation and private state helpers. Its standalone command runs the legacy Tax Authority restore. |
| [restore_state.py](restore_state.py) | Private state paths and verified migration from older checkouts |
| [payment_mcp.py](payment_mcp.py) | FortiAIGate MCP endpoints, action guards and per-user keys |
| [openwebui_demo.py](openwebui_demo.py) and [managed_webui.py](managed_webui.py) | Open WebUI accounts, model isolation and tool access |
| [requirements.txt](requirements.txt) | Python dependencies for the local virtual environment |
| [tests/](tests/) | Offline tests. Run `.venv/bin/python -B -m unittest discover -s tests` from this directory. |
| [legacy/](legacy/README.md) | Tax Authority restore and personal Open WebUI connection support |

## Private local data

Both AWS installers reuse passwords, virtual keys and deployment identity in
`~/.faig/restore/demo-created-credentials.json`. The legacy command uses
`~/.faig/restore/created-virtual-keys.json`. Rollback files and previous
credentials live under `~/.faig/restore/backups/`. Directories are owner-only
(0700) and credential files use 0600. Back up this directory securely.

The payment installer migrates older checkouts with local credential files.
For a manual upgrade, run `.venv/bin/python restore_state.py --migrate` from
this directory after creating the virtual environment. It verifies all copies
before removing originals and stops on conflicting contents. An identical
copy is safe to resume. Run migration from the old checkout before moving
to a fresh clone.

Bundled plans show example URLs offline. Live commands use `ROUTE53_DOMAIN`
and `FAIG_DEMO_ADMIN` from `~/.faig/config`. Use literal values in that file.
The synthetic demo user addresses are independent of the deployment domain.
Custom plans use their own portal settings and keep separate credentials under
`~/.faig/restore/plans/` keyed by absolute plan path. Moving a custom plan
changes that path. Check its saved keys before applying again.

## Manual checks and recovery

Run these commands from `fortiaigate-restore/`. The first command previews the
plan offline. The second contacts the configured portals without applying changes.
Review your domain and administrator in `~/.faig/config` before connecting.

```bash
# Only needed if the installer has not prepared the environment
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

.venv/bin/python provision_demo.py
.venv/bin/python provision_demo.py --check
```

Use `.venv/bin/python provision_demo.py --apply` for a standalone restore.
For a complete payment deployment, rerun the AWS installer above so the
platform-specific MCP and agent configuration is included.

### Optional Keychain setup for manual commands

On macOS, optionally run this once in Terminal to save or update the two
administrator passwords in your login Keychain.

```bash
.venv/bin/python provision_demo.py --save-passwords
```

Enter each password at the local prompt. This command exits without connecting
to either service. The owner-only file `~/.faig/faig_password` contains only
Keychain references. Keep passwords out of this file. Both restore scripts
look up the matching application, HTTPS URL and account automatically.
An unregistered target or missing Keychain item prompts for manual entry.
If a password changes, rerun setup. To stop automatic lookup, rename the
reference file. To remove the passwords, delete the corresponding
`faig-deploy/` entries in Keychain Access.

## Restore behavior

With `single_workspace_membership: true`, the plan rejects duplicate workspace
assignments before login. The system administrator owns Finance and Ben owns
Engineering. Marketing uses `workspace_owner: none` so Clara stays a member
and the Finance administrator is not assigned twice.

The supplied plan sets `project_api_version: "8.0.3"`. Project creation sends
the name, description, workspace ID, budget and policy IDs. Model grants remain
on workspaces and virtual keys. Older plans without the setting use the 8.0.2
project format. The read-only preflight cannot validate a project POST.

With `virtual_key_binding: scoped`, workspace keys follow the verified workspace
default credentials. Global keys bind explicitly to enabled provider credential IDs.
Existing virtual keys are never rotated by this setting.

Full `--check` lists planned keys missing from the gateway for creation during
`--apply`. On 8.0.3 it also checks each pending owner's effective model and
group grants in the target workspace or global scope. Missing dependencies
defer that check until installation. Missing grants stop the check before
Open WebUI. An existing key with a missing local
secret or mismatched ID blocks the restore. `--openwebui-only` requires saved keys.

If owners lack grants, assign the corresponding access profiles in the portal
or explicitly enable demo role provisioning with
`.venv/bin/python provision_demo.py --apply --provision-owner-access`.
This full restore can create organization-level inference roles and profiles
for locally invited demo users. These grants extend beyond the individual
workspace key. Use this option only if that scope is appropriate. It keeps
David's viewer permissions, refuses custom roles and existing access profiles
on the user, and rechecks effective access before creating any keys.
The default `--apply` leaves roles unchanged.

The demo provisioner checks the scanning license, provider model catalog, DLP
labels and OWASP bundle before writing. It creates missing objects and checks
existing objects instead of replacing them. It leaves Tax Authority and existing
virtual keys alone. It creates new users by accepting API invitations locally;
no email is sent by this script. Generated user passwords and one-time key
secrets are saved with owner-only permissions to `~/.faig/restore/demo-created-credentials.json`.
It never rotates an existing key to recover a missing secret. Provider catalog
presence does not establish AWS regional entitlement; no billable chat tests are
sent. David retains `org_admin_viewer` while requesting a global user inference
key; if the deployed API disallows this combination, the run stops without
elevating his organization role.

The real Bedrock provider uses **London (`eu-west-2`)**, where AWS lists all nine
demo models. Its original slug `bedrock-eu-north-1` and credential name are kept
to preserve existing references. Stockholm does not offer Ministral 8B or Gemma
3 12B; including them there causes intermittent `budget-chat` upstream errors.
Preflight now also uses the AWS CLI with the configured Bedrock credentials to
check the region's foundation models and inference profiles. A provider endpoint
change is applied in place, retaining every model UUID and credential ID, with
an owner-only backup. This is distinct from replacing a provider's model list.
On build0055, changing only the provider endpoint leaves the existing credential's
AWS signing region unchanged. The provisioner therefore resends the same configured
IAM keys under the same credential ID once per configured region; it does not
rotate virtual keys. The completed region refresh is recorded privately under
`provider_credential_regions`. Model-catalog presence checks alone cannot verify
that an existing credential's signing region is synchronized; test actual gateway
inference after a region migration.

To apply only this provider/signing-region repair without modifying workspaces,
policies, users, or Open WebUI connections:

```bash
.venv/bin/python provision_demo.py --apply --providers-only
```

The same `provision_demo.py --apply` command provisions Open WebUI **v0.13.4**, **v0.14.0** or **v0.14.3**
with `openwebui.connection_mode: admin_managed`. Anna, Ben and Clara are normal
users. Each has a separate server-side OpenAI-compatible connection using their
own FortiAIGate virtual key. Keys stay on the Open WebUI server. Requests follow
browser → Open WebUI → FortiAIGate, so browser-to-gateway CORS is not required.

Connections use stable prefixes `faig-demo-<virtual-key-name>` so identical
upstream names cannot collide. Each discovered model has an admin-owned model
record whose only read grant is its intended user's ID. The chat displays clean
upstream model names. The provisioner preserves unrelated connections, requires
exact gateway model grants, verifies saved keys and model grants, and tests that
other users' models are absent from the list and denied on both chat API routes.
It also verifies that non-admins cannot read provider keys and that unrestricted
OpenAI API passthrough is disabled. Isolation failures stop the run.

The initial demo password is read from the private credentials file under
`openwebui.initial_password`; if absent, it is requested privately. Existing
passwords are not reset. The optional Keychain setup covers the administrator
password only. No Helm reinstall is required. To finish only this
part using this installation's saved FortiAIGate keys:

```bash
.venv/bin/python provision_demo.py --apply --openwebui-only
```

### MCP access

`openwebui.tool_servers` configures the **MCP File Server** integration.
The [AWS payment demo](../README_PAYMENT.md#open-webui-through-fortiaigate)
registers this server in FortiAIGate. The installer stores each person's
`files` and `review` routes under `invoice_users` in the private credentials
file. Managed restores restrict each file connection to that user's verified
Open WebUI ID. The agent uses a separate user-owned review key. Both keys
are scoped to one endpoint each and have no model grants. Rerun the AWS
payment installer to complete any incomplete discovery or assignment.
Previous shared credentials and the registered agent key are preserved.

The following direct addresses apply to standalone restores without a saved gateway.
When the WebUI hostname resolves to the Elastic IP in local Compose Terraform
state, the restore uses `compose_url` (`http://filesystem-mcp:8123/mcp`).
Otherwise it uses the EKS `url` (`http://filesystem-mcp.filesystem-mcp-server.svc.cluster.local:8123/mcp`).
On a different Mac without Terraform state, set `url` to the correct internal
address and remove `compose_url` to pin the route. The integration uses
connection ID `mcp-file-server` with a public read access grant. The
existing Bearer auth selection has an empty key. Both the full apply and
`--openwebui-only` merge it into Admin Settings → Integrations by its stable ID,
preserving other integrations and existing extra fields. Duplicate IDs stop the
run. API readback verifies settings, and each demo user's session verifies tool
visibility and MCP tool discovery. Verification does not call file tools or
read/write server files. The MCP server itself must already be deployed; this
configuration does not deploy its Kubernetes service or storage.

## Custom demo detectors

**OWASP LLM Top 10 2025 Customized** is saved in `demo-tenants-plan.yaml`
as a full detector `definition`, preserving all six rules, descriptions,
conditions, exemptions, and enabled states from the live portal. The Prompt
Injection rule exempts `MCP File Server usage`; Excessive Agency and Unauthorized
Action Prevention is disabled, matching the saved portal configuration.
`PoC Compliance Bundles` uses this custom detector instead of the built-in OWASP
bundle. The `compliance-strict` policy attaches that guardrail on input for
Finance and Marketing. `bedrock-secured` retains PoC Input/Output Protection for
Finance, Engineering, and Marketing. These definitions are recreated by
`provision_demo.py --apply` on a fresh installation; existing objects are
verified before proceeding.

The demo plan's `custom_detectors` includes **block requests for medical
diagnosis** (description `Block Medical Diagnostic`), a blocking Natural Language
detector with enabled `Rule 1`. Its exact criteria are `The prompt ask for
medical diagnosis` and exemption `The Promt only ask what the term means`.
Both `protection.input.additional_detectors` and
`protection.output.additional_detectors` attach it to the corresponding PoC
Protection guardrail, retaining all three original detectors in each. Existing
detectors are matched by name and verified semantically, ignoring rule/condition
IDs generated by the portal; action, enabled status and criterion text must
still match. A rerun verifies the manually created detector rather than creating
a duplicate.

## AWS credentials

The script reads the following literal assignments directly from `~/.faig/config`:

```bash
BEDROCK_ACCESS_KEY_ID="your-access-key-id"
BEDROCK_SECRET_ACCESS_KEY="your-secret-access-key"
```

Optional `export` prefixes and trailing comments are supported. Other settings in that file are ignored. The file is parsed, never executed or sourced. No environment-variable export is needed and credentials are not displayed or copied into YAML. Both values are checked before any configuration writes. They are sent to FortiAIGate when creating/updating the configured Bedrock credential.

Change `aws_credentials_file` in YAML if necessary. This version uses the two long-term IAM credential fields above; temporary AWS session credentials need an additional session-token field and are not implemented here.
