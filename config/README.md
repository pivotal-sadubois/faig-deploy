# FortiAIGate AWS deployment configuration

This directory contains the templates and scripts used by the two AWS installers.
Run the installers from the repository root. See the [deployment guide](../README.md)
for prerequisites, configuration and commands.

## Amazon EKS

[deployFAIG_AWS_EKS.sh](../deployFAIG_AWS_EKS.sh) uses the shared [functions](../functions)
library to prepare and apply these Kubernetes resources.

| File | Purpose |
|---|---|
| [eks-cluster-template.yaml](eks-cluster-template.yaml) | Defines the EKS cluster and its CPU and GPU node groups. The installer fills in the cluster name, region, availability zones, GPU instance type and capacity reservation ID before running `eksctl`. |
| [fortiaigate-values-template.yaml](fortiaigate-values-template.yaml) | Helm overrides for the `fortiaigate` chart. The installer fills in the image repository, build, storage class, domain, certificate and setup IP range to generate `site-values.yaml`. |
| [gp3-sc.yaml](gp3-sc.yaml) | Sets `gp3` as the default Kubernetes storage class. The Amazon EBS CSI driver provisions expandable ext4 volumes when a pod first needs them. |
| [webui-ingress-template.yaml](webui-ingress-template.yaml) | Routes `webui.<domain>` to Open WebUI through an AWS Application Load Balancer. The installer supplies the TLS certificate and restricts initial access to the operator’s IP address. |

## Docker Compose on EC2

The [aws-compose/](aws-compose/) directory contains the infrastructure and host
setup files used by [deployFAIG_AWS_DockerCompose.sh](../deployFAIG_AWS_DockerCompose.sh).

### Terraform files used on the operator’s computer

The installer copies these files to `~/.faig/aws-compose/<account>/<domain>/`,
where it runs Terraform and stores the deployment state.

| File | Purpose |
|---|---|
| [main.tf](aws-compose/main.tf) | Manages the GPU capacity reservation, EC2 instance, networking, Elastic IP, SSH key pair and IAM permissions for reading the private S3 release. |
| [.terraform.lock.hcl](aws-compose/.terraform.lock.hcl) | Records the selected AWS provider version and checksums so Terraform can verify the provider during initialization. |

### Files copied to the Ubuntu host

The installer copies these files to `/home/ubuntu/faig/` over SSH.

| File | Purpose |
|---|---|
| [host.sh](aws-compose/host.sh) | Prepares Docker and GPU access, synchronizes the release from S3, installs or verifies FortiAIGate, starts the supporting services and checks MCP authentication. |
| [assistant.exp](aws-compose/assistant.exp) | Uses Expect to answer the interactive FortiAIGate Deployment Assistant prompts. Check the prompt text when updating the assistant version. |
| [compose.yaml](aws-compose/compose.yaml) | Defines Open WebUI, the filesystem MCP server, Caddy and their persistent volumes. The FortiAIGate Deployment Assistant manages the core FortiAIGate containers separately. |
| [Caddyfile](aws-compose/Caddyfile) | Routes HTTPS requests on one public IP to FortiAIGate (`admin`), Open WebUI (`webui`) and the filesystem MCP server (`mcp`). Restricts portal access during setup and requires a bearer token for `/mcp`. |
