# FortiAIGate – Automated AWS Deployment

Choose one target. Both installers configure FortiAIGate, Open WebUI, HTTPS,
DNS and a filesystem MCP server. Run the commands from the repository root.
With no arguments or `--help`, each script displays usage and exits before AWS login.

| Target | Prepare the release | Deploy | Tear down |
|---|---|---|---|
| [Docker Compose on EC2](#docker-compose-on-ec2) | `./uploadS3.sh --upload` | `./deployFAIG_AWS_DockerCompose.sh --deploy` | `./deployFAIG_AWS_DockerCompose.sh --destroy` |
| [Amazon EKS](#eks-deployment) | `./uploadECR.sh --upload` | `./deployFAIG_AWS_EKS.sh --deploy` | `./deployFAIG_AWS_EKS.sh --destroy` |

For the [payment demo](#payment-demo), use `--deploy_payment_demo` instead of `--deploy`. GPU reservations can incur charges even if setup fails.
**Compose teardown runs without confirmation and deletes all VM data.**

## Prerequisites

- Use Bash on macOS or Linux, AWS CLI v2 with an SSO profile, `jq`, `curl` and a public Route 53 hosted zone.
- For S3 uploads, install OpenSSL and `xxd`. The ECR uploader also checks for `eksctl` and `skopeo`.
- For Compose, install Terraform 1.7 or later, OpenSSH, `tar`, `uuidgen` and `shasum`. Have a matching SSH private and public key.
- For EKS, install `eksctl`, `kubectl`, Helm and `yq` v4.
- For the payment demo, include Python 3.10+ with `venv` support.

For a new checkout, start with an offline preview.

```bash
git clone https://github.com/pivotal-sadubois/faig-deploy.git
cd faig-deploy
./deployFAIG_AWS_DockerCompose.sh --dry-run
```

## AWS deployment configuration

The [deployment templates](config/README.md) live in `config/`. Keep your own
settings in `~/.faig/config`. The EKS installer renders
[fortiaigate-values-template.yaml](config/fortiaigate-values-template.yaml)
into `site-values.yaml` before calling Helm.

On the first command that needs configuration, the shared check creates `~/.faig/config` with mode `600` and
`~/.faig/licenses/`. It lists all missing settings for the selected command
and stops before AWS login. Edit the file and rerun the same command.
Existing files are preserved. Use `chmod 600 ~/.faig/config` for an older file.

**Migrating an existing config** — replace references such as `ECR_REGION=$AWS_REGION`
with explicit service regions, then remove `AWS_REGION`. The scripts ignore
the old default. GPU placement is independent of the three service regions.

Rename these settings in existing files, including references inside paths.
Define `FAIG_BUILD` before `FAIG_SOURCE_DIR` so Bash expands the correct build.

| Previous name | Current name |
|---|---|
| `ECR_FORTIAIGATE_TAG` | `FAIG_BUILD` |
| `ECR_FORTIAIGATE_SOURCE_DIR` | `FAIG_SOURCE_DIR` |
| `S3_BUCKED_NAME` | `S3_BUCKET_NAME` |

The scripts source `~/.faig/config` as Bash. Replace the example profile, bucket,
zone ID, domain and administrator email. Set the password before deploying,
including for the Compose dry run. Keep credentials and license files out of Git.

```bash
# AWS SSO
AWS_PROFILE="my-aws-sso-profile"

# Shared release selection for both uploaders and installers
FAIG_BUILD="build0082"
FAIG_SOURCE_DIR="$HOME/Documents/FAIG/$FAIG_BUILD"

# Private S3 release for Docker Compose
S3_REGION="eu-north-1"
S3_BUCKET_NAME="my-unique-faig-release-bucket"

# ECR registry and EKS storage
ECR_REGION="eu-north-1"
EKS_CLUSTER_NAME="eks-genai-fortiaigate"
EFS_STORAGE_CLASS="efs-sc-faig"
# ECR_STAGEDIR="/tmp/faig_$FAIG_BUILD"

# Public DNS for the application hostnames
ROUTE53_DNS_UPDATES=true
ROUTE53_REGION="eu-central-1"
ROUTE53_HOSTED_ZONE_ID="Z0123456789EXAMPLE"
ROUTE53_DOMAIN="faig.example.com"

# First administrator for both portals and one .lic file per GPU
FAIG_DEMO_ADMIN="admin@example.com"
FAIG_DEMO_PASSWORD=''
FAIG_LICENSE_DIR="$HOME/.faig/licenses"
# FAIG_ORGANIZATION="Fortidemo"

# Optional placement and access overrides
FAIG_GPU_REGIONS="eu-north-1 eu-south-2 eu-central-1 us-east-1 us-east-2 us-west-2"
# FAIG_OPERATOR_CIDR="192.0.2.1/32"     # defaults to your public IPv4 address
# FAIG_SSH_KEY="$HOME/.ssh/id_ed25519"  # Compose only, matching .pub required

# Payment demo only. Supply literal Bedrock credentials for the restore.
BEDROCK_ACCESS_KEY_ID=''
BEDROCK_SECRET_ACCESS_KEY=''
```

Use a unique password with at least eight characters, uppercase and lowercase
letters, a digit and a special character. Single-quote it in Bash. Place valid
`.lic` files in `FAIG_LICENSE_DIR`. The installers select them in filename order.

### Required settings by command

All commands below require `AWS_PROFILE`. The two installers also require
`ROUTE53_DNS_UPDATES=true`, `ROUTE53_REGION`, `ROUTE53_HOSTED_ZONE_ID`,
`ROUTE53_DOMAIN`, `FAIG_DEMO_ADMIN` and `FAIG_DEMO_PASSWORD` for deployment.

| Operation | Additional settings |
|---|---|
| `uploadS3.sh --upload` or `--dry-run` | `S3_REGION`, `S3_BUCKET_NAME` (or `--bucket NAME`), `FAIG_BUILD`, `FAIG_SOURCE_DIR` |
| `uploadECR.sh --upload` or `--dry-run` | `ECR_REGION`, `FAIG_BUILD`, `FAIG_SOURCE_DIR` |
| `uploadECR.sh --list` or `--delete` | `ECR_REGION`. Deletion also requires a previous successful upload. |
| `uploadS3.sh --list` or `--delete` | `S3_REGION`, `S3_BUCKET_NAME` (or `--bucket NAME`) and `FAIG_BUILD` |
| Compose deployment or preview | `S3_REGION`, `S3_BUCKET_NAME`, `FAIG_BUILD` |
| EKS deployment | `ECR_REGION`, `FAIG_BUILD`, `FAIG_SOURCE_DIR`, `EKS_CLUSTER_NAME` |
| Run either installer with `--deploy_payment_demo` | Also set `BEDROCK_ACCESS_KEY_ID` and `BEDROCK_SECRET_ACCESS_KEY` |
| Compose teardown | `ROUTE53_DOMAIN`, `ROUTE53_REGION` and saved Terraform state |
| EKS check, repair or teardown | Saved `~/.faig/deploy.stat` |

### Which region controls each service?

| Setting | Purpose |
|---|---|
| `ECR_REGION` | Registry used for ECR uploads and the EKS image URLs. |
| `S3_REGION` | Region of the private release bucket used by the S3 uploader and Compose host. |
| `ROUTE53_REGION` | CLI region for Route 53 record checks and changes. The hosted zone ID selects the zone. |
| `FAIG_GPU_REGIONS` | Space-separated search order for new EKS and Compose GPU reservations. The example shows the default order. |

GPU capacity can be in a different region from the release. EKS records the
selected `EKS_REGION`, `AZ` and `RESERVATION_ID` in `~/.faig/deploy.stat`.
Compose reuses placement from its Terraform state. Keep these files for reruns
and cleanup.

**Configuration details for existing installations**

- Set `S3_BUCKET_NAME` to a bucket name without `s3://` or a build prefix. A trailing slash is optional.
- Older configs may include `AWS_AZ`, `AWS_AVAILABILITY_ZONES`, `EKS_ODMD_NG_NODES` and `EKS_SPOT_NG_NODES`. These do not control the current GPU search. The demo restore reads the two Bedrock credentials above and does not require `BEDROCK_USERNAME`.
- `MCP_SERVER_PROSTRESQL` and `MCP_SERVER_KUBERNETES` belong to optional helpers that the EKS installer currently skips. Neither flag is needed for the filesystem MCP server.

## Prepare the release

Download the complete matching release from [Fortinet Support](https://support.fortinet.com/)
into `FAIG_SOURCE_DIR`. Keep the original filenames. For example,
`$HOME/Documents/FAIG/build0082/` contains these archives among others.

```text
FAIG_api-V8.0.3-build0082-FORTINET.tar
FAIG_postgresql-V8.0.3-build0082-FORTINET.tar
FAIG_redis-V8.0.3-build0082-FORTINET.tar
FAIG_helm_chart-V8.0.3-build0082-FORTINET.tar.gz
FAIG_deploy-docker-compose-cli-V8.0.3-build0082-FORTINET.tar.gz
```

Both uploaders read the build from `FAIG_BUILD`. Run the
[S3 upload](#upload-a-release-to-private-s3) for Compose or the
[ECR upload](#upload-release-images-to-ecr) for EKS. Keep the Helm archive
locally for EKS.

## Upload a release to private S3

The Bash uploader uses AWS CLI v2, jq, OpenSSL, xxd and standard shell utilities.

```bash
./uploadS3.sh --dry-run
./uploadS3.sh --upload
```

The offline preview lists local files only. The live run checks the S3 tools,
signs in with AWS SSO and verifies the account. It needs no EKS cluster, ECR
region, `eksctl` or `skopeo`. Both uploaders use `FAIG_BUILD` and
`FAIG_SOURCE_DIR` to locate the same release.

The uploader creates a missing bucket and enforces all four
S3 Block Public Access settings **across the entire bucket**, including any
`--bucket NAME` override. It preserves existing policies and authenticated grants.
Use a dedicated bucket owned by the signed-in account.

The script reads the build from `FAIG_BUILD`. With these settings, files go
directly under `s3://my-unique-faig-release-bucket/build0082/`. Each completed file shows
`[uploaded]`, `[verified]` for an existing match, or `[failed]`.

Rerun the same command after interruption. Matching size and checksum skip the upload.
New uploads use SHA-256. For older AES256 AWS CLI uploads, the script reconstructs
the MD5 ETag using the original part size. Different or unverifiable files are replaced
and checked again. Files over 64 MiB use multipart uploads. Keep `~/.faig/s3-uploads`
to resume verified parts on this machine. S3 charges for unfinished parts until
completion or cleanup. Consider a lifecycle rule to expire abandoned uploads.
Avoid concurrent runs for the same build. Failed transfers return a nonzero exit code.

### Manage files in S3

`./uploadS3.sh --list` lists matching FortiAIGate release files directly under
the configured `FAIG_BUILD/` prefix. `./uploadS3.sh --delete` shows the same
selection and asks for confirmation. It leaves the bucket, other builds,
nested folders and unrelated objects intact. Neither command changes bucket
settings or requires the local release directory.

## Upload release images to ECR

Set `FAIG_BUILD`, `FAIG_SOURCE_DIR` and `ECR_REGION` in
`~/.faig/config`. Preview the repository and both tags for each image offline, then upload.

```bash
./uploadECR.sh --dry-run
./uploadECR.sh --upload
```

The uploader reads the image basename and native tag from the Docker archive's
`RepoTags`. It preserves prefixes such as `fortiaigate/fortiaigate-postgresql`
that the archive filename omits. It skips Helm charts and creates missing
repositories. Both the build and native tags must match the archive's image configuration
digest for `[verified]`. A matching tag can supply the manifest to repair the other tag.
`[uploaded]` includes these repairs. Unrelated tags are preserved.

Rerun after a failure to retry incomplete images. The uploader replaces
`~/.faig/ecr-upload.stat` only after every image passes verification.

### Manage ECR repositories

`./uploadECR.sh --list` lists repositories under `fortiaigate/` in `ECR_REGION`.
`./uploadECR.sh --delete` displays the same selection and asks for confirmation.
**Confirming deletes the listed repositories and all their images across builds.**

## Docker Compose on EC2

`deployFAIG_AWS_DockerCompose.sh` uses Terraform to provision a dedicated VPC,
public subnet, Elastic IP, targeted GPU reservation, Ubuntu 22.04 EC2 host and
400 GiB encrypted gp3 root disk. It selects the AWS x86-64 Deep Learning Base
GPU AMI once and records its ID. Check the driver and toolkit versions against
your release support requirements. One g6e.4xlarge provides 128 GiB host memory,
16 vCPUs and one NVIDIA L40S shared between Triton and vLLM.

The installer targets **FortiAIGate 8.0.3 and Deployment Assistant 0.7.2**.
It reads the private S3 release uploaded by `uploadS3.sh`. It uses the vendor's
archive import, GPU detection, recovery export and Compose deployment. A small
Expect script supplies the answers because the assistant requires a terminal.
Automatic upgrades and downgrades are disabled.

Use a public Route 53 zone. The deployment takes over the three application
names at cutover, including active single-value A records and CNAMEs.
Use a different subdomain to keep an existing EKS deployment accessible.
The profile needs access to Route 53, EC2, IAM, SSM public parameters, account
region status and the S3 release. Load your SSH key into the agent if encrypted.

```bash
./deployFAIG_AWS_DockerCompose.sh --dry-run  # offline settings
./deployFAIG_AWS_DockerCompose.sh --deploy   # reserves capacity and applies Terraform
```

Terraform progress goes to `/tmp/error.log`. Each command replaces the log.
Failures print the diagnostics and stop the deployment. If staging fails,
rerun the deployment with the same state to refresh the scripts on the VM.

### GPU placement and recovery

Every online run starts with AWS SSO login using `AWS_PROFILE`. The offline
dry run requires no AWS session. EKS and Compose share the same regional
search and EC2 reservation functions. Compose requests only `g6e.4xlarge`.
Each attempt prints its zone and result. A confirmed capacity failure moves
the search to the next zone. A timeout or unknown error stops the search.

The installer saves a request token in the Compose state directory before
calling EC2. It imports the successful reservation into Terraform before
provisioning the VM. If interrupted, rerun the same command with the same
state directory. Leave `reservation.pending` intact so the script can find a
successful request or retry it with the original token. An unimported
reservation can already incur charges.

Rerun `./deployFAIG_AWS_DockerCompose.sh --deploy` after an interruption. It checks
the Terraform plan, GPU access, required S3 image sizes and assistant SHA-256.
It reuses the saved configuration and skips the assistant apply when the
installed build, portal URL, Compose services and local HTTPS check pass.
If services stopped, it runs the vendor Compose wrapper with `up -d` and
checks again. A conflicting installed build or URL stops the run for review.
Open WebUI, MCP, DNS and HTTPS checks run again on each deployment.

### Automatic DNS cutover

Terraform provisions the VM and Elastic IP. Once the services start and
FortiAIGate, Open WebUI and MCP respond locally, the installer uses the
shared EKS and Compose Route 53 helper. It switches `admin`, `webui` and
`mcp` to the Elastic IP in one change batch. Matching records are skipped.
Alias, IPv6, multi-value and routing-policy conflicts stop the cutover.
The previous records are saved under `~/.faig/aws-compose/<account>/<domain>/`.

The installer waits for Route 53, verifies the records and checks HTTPS
against the new IP. Local DNS caches can retain previous answers until the
old TTL expires. If checks fail, fix the cause and rerun the same command.

**Billing starts when capacity is reserved.** A failed installation can leave
billable resources. Rerun to resume in the same placement. Keep the local state
under `~/.faig/aws-compose/<account>/<domain>/`. The script refuses Terraform
plans that delete or replace resources during normal deployment.

### Portal setup and licenses

Caddy restricts both setup pages to your operator IP during onboarding.
Set `FAIG_DEMO_ADMIN` and `FAIG_DEMO_PASSWORD` in `~/.faig/config` for both
portals. Use a strong unique password with at least eight characters, uppercase,
lowercase, a digit and a special character. Single-quote the value for Bash.
Keep the plaintext file private with `chmod 600 ~/.faig/config`.
The organization defaults to `Fortidemo` unless you set `FAIG_ORGANIZATION`.
Changing these settings does not reset existing accounts.

Place one valid `.lic` file per GPU in `~/.faig/licenses` or set `FAIG_LICENSE_DIR`.
Setup imports files in filename order and verifies scanning. If activation is
delayed, rerun the normal deployment. A pending upload waits for confirmation
before another file is used. If an upload failed, check the Licenses page and
import the missing license manually before retrying. Existing manually
configured installations keep their licenses.

The same run restarts the FortiAIGate API, disables Open WebUI signup and
verifies both portals before opening the login pages to the internet.
SSH stays restricted to the operator IP. Sign in at `https://admin.<domain>/ui`
and `https://webui.<domain>`.

The filesystem MCP container serves only its own Docker volume at
`https://mcp.<domain>/mcp`. Use the bearer token in `/home/ubuntu/faig/mcp.token`
on the VM. Keep it private. The VM's instance role reads only the selected S3 prefix.

### Delete the Compose deployment

Back up the VM's Docker data and `~/faig/state/exports` before teardown.
`./deployFAIG_AWS_DockerCompose.sh --destroy` deletes the managed infrastructure
without confirmation, including the reservation and all VM data. It removes only
simple application A records that still point to the VM's Elastic IP.
Stopping EC2 alone leaves the reservation in place.

## EKS deployment

After uploading the images to ECR, run the installer from the repository root.

```bash
./deployFAIG_AWS_EKS.sh --deploy
```

The installer provisions an EKS cluster with GPU workers, EBS and EFS storage,
and Application Load Balancers with ACM certificates. It uses the local Helm
chart and pulls images from `ECR_REGION`. The GPU search tries `g6e.2xlarge`
and `g6e.4xlarge`.

Keep `EFS_STORAGE_CLASS` as the base name. For charts with shared database storage,
the EKS installer appends `-g10001` and provisions EFS access points with UID 1001,
GID 10001 and directory mode 770. Older dedicated layouts keep UID and GID 1001.
If `fortiaigate-storage` still uses another class, deployment stops before Helm.
Changing the class does not migrate existing data.

### EKS administrator and license setup

`./deployFAIG_AWS_EKS.sh --deploy` reads the same `FAIG_DEMO_ADMIN` and
`FAIG_DEMO_PASSWORD` settings as Compose before reserving capacity.
During deployment, both portal ingresses restrict access to your public
IPv4 address or `FAIG_OPERATOR_CIDR` (a single IPv4 /32). This can temporarily
restrict access during a rerun. Keep the same network connection until setup finishes.

The installer contacts each cluster load balancer directly using the portal
hostname for TLS. On a fresh installation it creates the FortiAIGate super
administrator and Open WebUI administrator. Current charts use the FortiAIGate
API to import one license per GPU in filename order from `FAIG_LICENSE_DIR`.
Only legacy charts with a node license map receive license files through Helm.

The installer requests public access after checking setup and confirming
Open WebUI signup is disabled. If setup fails, fix the reported problem and
rerun the installer. Recovery state is under `~/.faig/aws-eks/`, keyed by
the FortiAIGate namespace UID. Existing accounts are never reset. Manually
configured installations keep their existing licenses.

### Delete the EKS deployment or recover a failed deletion

Keep `~/.faig/deploy.stat` until cleanup succeeds. With a valid AWS session,
run `./deployFAIG_AWS_EKS.sh --check` to inspect the saved cluster stack in its
deployment region. The check makes no AWS changes.

If EKS is gone and the VPC is the only failed CloudFormation resource, run
`./deployFAIG_AWS_EKS.sh --repair-only`. This verifies the saved EFS security
group against the stack VPC, checks for attached network interfaces, removes
the matching unused group if present and retries that stack once. It preserves
deployment state and skips workload, storage and reservation deletion.

Running `./deployFAIG_AWS_EKS.sh --destroy` performs the full teardown,
including EFS data deletion and GPU reservation cleanup.

## Payment demo

Set the Bedrock credentials in `~/.faig/config` and choose **one** command.
Each runs the normal deployment and then restores the demo, so you can use
it on the first run or rerun it against the same deployment.

```bash
# Docker Compose on EC2
./deployFAIG_AWS_DockerCompose.sh --deploy_payment_demo

# Or Amazon EKS
./deployFAIG_AWS_EKS.sh --deploy_payment_demo
```

The installer restores users, workspaces, models, policies and Open WebUI
connections from [fortiaigate-restore/](fortiaigate-restore/README.md). It stages seven synthetic invoices
and connects Invoice Assistant and Payment Approval through the FortiAIGate
MCP gateway. Keep `~/.faig/restore/demo-created-credentials.json` private
and preserve it for reruns.

On the first payment demo run, both installers announce and create
`fortiaigate-restore/.venv` and install the dependencies from `requirements.txt`.
Subsequent runs reuse the environment. Git ignores it. If setup fails, follow
the [manual setup instructions](fortiaigate-restore/README.md#manual-checks-and-recovery).

When moving to another machine, recreate the virtual environment and transfer
the private restore data securely if you need access to an existing deployment.
Preserve the deployment state, SSH key and local configuration separately.
Never commit those files.

Sign in to `https://webui.<domain>` as `anna@fortidemo.ch`. In a new chat,
select a tool-capable model and confirm **Invoice Assistant** is enabled.
Ask **Use Invoice Assistant to submit INV-1001 for approval.** Check
**Logs → MCP Logs** in `https://admin.<domain>/ui` for the `read_file` and
`review_invoice` calls. No SSH tunnel is needed for the chat workflow.

See the [payment setup notes](README_PAYMENT.md) and the
[presenter guide](a2a-agents/payment_demo_guide.md) for expected results
and policy tests.
