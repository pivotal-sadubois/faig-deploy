# Legacy restore tools

Run the commands below from `fortiaigate-restore/` using its virtual environment.
For the payment demo follow the [current restore guide](../README.md).

## Tax Authority restore

The default plan is [fortiaigate-config.yaml](fortiaigate-config.yaml).
Review the target before connecting. The normal legacy apply generates new keys
on each run. The optional `apply_missing.py` helper changes that behavior to
check for existing objects. Preview its plan with
`.venv/bin/python -m legacy.apply_missing --dry-run`.

Python 3.10+ and PyYAML are required. On your Mac:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
vi legacy/fortiaigate-config.yaml
.venv/bin/python restore_config.py --dry-run
.venv/bin/python restore_config.py --check
.venv/bin/python restore_config.py --apply
```

If PyYAML is already installed in your Python environment, use `python3 restore_config.py` directly. Running without flags defaults to the offline preview.

- `--dry-run`: validate YAML and show the plan; no login, file-credential read or API writes.
- `--check`: use Keychain or prompt for the portal password, read the target, validate the admin/scanning license, and read the AWS credentials file. No configuration writes or key creation.
- `--apply`: run those checks, restore configured objects and create a fresh virtual key.

The bundled YAML uses example URLs for offline previews. Live runs derive
both portals and the admin email from ROUTE53_DOMAIN and FAIG_DEMO_ADMIN
in ~/.faig/config. For a custom YAML, set connection.base_url without /ui,
connection.username and organization.external_url explicitly. Bootstrap the
administrator and activate a compatible scanning license before applying.


If preflight stops with `GET /api/v1/admin/users: HTTP 403`, no configuration writes have started. Verify that the account has the `super_admin` role and that the deployment has a valid license in the portal's Licenses page. The script identifies the portal's known deployment-license denial explicitly; other 403 responses require checking both permissions and licensing. Run `--check` again after correcting the portal state, then `--apply` once it passes.

## Add a model

Append a Bedrock model ID under the relevant provider's `models`:

```yaml
models:
  - id: eu.anthropic.claude-sonnet-4-6
  - id: eu.anthropic.claude-haiku-4-5-20251001-v1:0
```

Listed models default to `enabled: true`. Set `enabled: false` to disable a listed model. Optional `public_name` overrides the generated gateway model name; optional `description` adds its description. The underlying Bedrock ID must be valid, available and entitled in the configured AWS region; the example does not establish regional availability.

Unlisted existing provider models and credentials are preserved. On a fresh target, models omitted from this minimal configuration are left at catalog defaults. The previous four disabled model entries were omitted because no custom configuration was needed for them. To explicitly control their enabled state, list them with `enabled: false`.

Workspace and key grants use all enabled models from their listed providers, so new enabled models become available through those grants.

## Add an AI detector

Add another item under `detectors`:

```yaml
- name: Internal Documents
  description: Block disclosure of internal documents
  action: block
  rules:
    - name: Confidential content
      violate_if:
        - The request discloses confidential internal documents.
      exempt_if:
        - The request only asks for a general definition.
```

Then add `Internal Documents` to the appropriate guardrail's `detectors` list. Policies refer to guardrails by name; a detector only protects traffic when connected through a guardrail and policy.

Each rule supports `enabled: false`, multiple `violate_if` criteria and optional `exempt_if` criteria. Detector action defaults to `block`; names/descriptions and rule text are editable. This minimal schema supports natural-language AI detectors; regex and managed-detector authoring are not implemented. Unknown referenced names and duplicate resource names fail validation before connecting.

The original tax rule text includes embedded double quotation marks. YAML preserves them exactly; remove the embedded quotes if you want to change the actual criterion text.

## New virtual keys

Every `--apply` performs a POST to `/api/v1/admin/virtual-keys` for every `virtual_keys` entry. It does not recover, reuse or update a key from the backup.

`name_prefix: OpenWebUI` produces a unique name such as `OpenWebUI-20261020-150000-a1b2c3d4`. A UTC timestamp plus random suffix prevents name collisions across reruns.

The full key secret is displayed immediately after creation:

```text
NEW VIRTUAL KEY: OpenWebUI-...
Secret: <new secret returned by the API>
```

It is also saved with owner-only permissions in `~/.faig/restore/created-virtual-keys.json` for the bundled plan, including keys from earlier runs. Update OpenWebUI with the new secret. Existing virtual keys are left in place. Do not rerun `--apply` merely to redisplay a secret: that creates another key; use the locally saved file instead.

Keys default to service keys within their configured workspace, with unlimited budgets and no key-specific rate limit/expiry. Optional key settings: `tpm`, `rpm`, `expires_at` (ISO timestamp), and `budgets` with `hourly`, `daily`, `weekly`, `monthly` amounts. All configured workspace providers must also be granted on that workspace.

Policies assigned to the key's workspace or to the organization are inherited automatically. The script excludes these from the key's direct `policyIds` to avoid the API rejecting duplicate assignments with HTTP 422; other listed policies are assigned directly.

If a key was created but the run stopped during its verification, use `--settings-only --apply` to finish the remaining settings without creating another key. This mode skips all provider, detector, guardrail, workspace, policy and key operations. It does not re-verify the previously created key. Retrieve its secret from `~/.faig/restore/created-virtual-keys.json`.

## Other optional settings

Workspaces support optional `budget` and `budget_cycle`; omitted budgets are unlimited. Organization optional settings include `description`, `budget`, `budget_cycle`, `default_user_budget` and `default_user_budget_cycle`.

Guardrails support `deny_suspicious_characters`. Policies support `output_guardrails`, `response_scan_mode` (default `post_stream`) and `apply_to_organization` (default false). Existing policies on a matched workspace are retained during the initial workspace update, before the policy step establishes the configured assignments.

Omitted standalone settings sections are not written. SSO, licenses, built-in detector packs, price-cache data, historical spending and logs are not included in YAML and are not changed. No target objects are deleted. Configuration is applied to the named resource matches; unrelated objects are preserved.

## Verification and limits

The original populated values were read from your API export. Payload formats were derived from the deployed portal frontend. Reference IDs are looked up or obtained from creation responses, never copied from the backup. Provider/workspace updates use current concurrency tokens. Writes are checked with GET requests; failures stop the run. Changes are not transactional, and write requests are not automatically retried.

## Personal Open WebUI connections

Legacy `connection_mode: personal` is retained only for verified v0.13.3;
v0.13.4 removed that feature. The managed mode skips the legacy ingress CORS
configuration entirely.

When `gateway_cors.enabled` is true, the personal connection workflow first configures the
dedicated ALB ingress named in the plan. It adds HTTPS listener response headers
for the exact Open WebUI origin and a fixed OPTIONS response only for
`/ai/openai/v1` with a matching Origin header. Bearer authentication on actual
gateway requests is unchanged, and cross-origin cookie credentials are not
enabled. Other ingress routes and listener attributes are preserved. The original
ingress is backed up to `~/.faig/restore/backups/gateway-cors-before.json`; updates use a resource-version
check. Legacy CORS changes are disabled by default. Set the verified cluster context before enabling them.
After a new deployment, review that context and ingress before applying. Helm
upgrades may replace ingress paths or annotations; rerun this provisioner to
reconcile them. Load-balancer reconciliation is asynchronous: if CORS is reported
pending immediately after a patch, allow the controller to finish and rerun.
