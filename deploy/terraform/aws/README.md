# AWS demo cluster

The same stack that runs on k3d, on EKS, for a recorded demo. Apply, record, destroy the same day.

What it creates: a VPC (2 AZs, one NAT gateway, flow logs kept 3 days), an EKS cluster with a
spot managed node group (2 x86_64 nodes by default), the EBS CSI driver through Pod Identity, and
one ECR repository per image. Kafka, Postgres and Redis run inside the cluster, so there is no MSK
or RDS cost. Nothing here creates a load balancer.

## Rough cost

Hourly, in ap-south-1, before data transfer: EKS control plane about $0.10, two spot `t3.large`
nodes about $0.05-0.07 together, the NAT gateway about $0.06 (plus about $0.06 per GB through it),
one public IPv4 address $0.005, EBS (2 x 40 GB node disks, 12 GB of PVCs) about $0.01, control
plane and flow logs a few cents. **Roughly $0.30 an hour** while the cluster exists, plus a one-off
~$0.30 of NAT data for the first image pulls (a few GB from Docker Hub, Quay, GHCR and ECR).

A one-hour session (about 35 minutes to come up, screenshots, about 15 minutes to tear down) comes
to **roughly $0.60-$1.00**. Check the AWS pricing pages before applying; spot prices move.
`demo.sh` uses the same $0.30/h figure (`DEMO_HOURLY_CENTS`) for its running estimate.

## Run it: `deploy/aws/demo.sh`

Needs terraform, the AWS CLI v2 (logged in), kubectl, helm and Docker with the local images that
`just up` builds (`watchstander/{ledger-service,settlement-worker,pricing-api}:dev`, plus
`watchstander/agent:dev` if present). The images must be linux/amd64 to match the nodes
(`AL2023_x86_64_STANDARD`); the script checks before it creates anything.

```sh
bash deploy/aws/demo.sh plan     # or: just aws-demo plan
bash deploy/aws/demo.sh up
bash deploy/aws/demo.sh forward  # in a second terminal, while taking screenshots
bash deploy/aws/demo.sh status
bash deploy/aws/demo.sh down
```

- **plan**: checks the AWS session, then `terraform init` and `terraform plan` with
  `envs/demo/demo.tfvars`, saved as `demo.tfplan`, and prints the cost estimate. The region comes
  from the tfvars (or `DEMO_REGION`). While the tfvars still holds the `203.0.113.10/32`
  placeholder, the EKS API is opened to this machine's public IP only (or `DEMO_ADMIN_CIDR`).
  These overrides go to `runs/aws-demo/overrides.tfvars`, which `down` reuses.
- **up**: checks the local images, applies exactly the saved plan (15-20 minutes; the start time
  is recorded), writes a kubeconfig to `runs/aws-demo/kubeconfig`, logs Docker in to ECR and
  pushes the images with a content tag (`dev-<image id>`; the repositories are tag-immutable),
  applies a default `gp3` StorageClass (EBS CSI, encrypted, tagged `project=watchstander`), then
  installs the same charts at the same pinned versions as `deploy/k3d/up.sh`: kube-prometheus-stack,
  Loki, Tempo, the OTel collector, Strimzi and the shop, with the overlays in `deploy/aws/values/`.
  It waits for Kafka and the shop deployments, then prints how to reach Grafana. The in-cluster
  agent stays off unless `WITH_AGENT=1` (model calls cost money). If `up` fails it says so and
  points at `down`; re-running `up` resumes (apply is skipped once done, pushed images are skipped).
- **forward**: `kubectl port-forward` on 127.0.0.1: Grafana :13000 (admin / watchstander),
  Prometheus :19090, Alertmanager :19093, ledger API :18080. Ports differ from the k3d NodePorts,
  so both clusters can be open at once.
- **status**: time since apply, the estimated spend so far, cluster status, nodes (instance type,
  spot) and pods by phase.
- **down**: uninstalls the charts, deletes any `LoadBalancer` Service (none are expected) and every
  PVC, and waits for the EBS CSI driver to delete the volumes; then `terraform destroy
  -auto-approve`; then deletes orphans Terraform never owned (unattached volumes carrying the
  StorageClass tags, an EKS log group the control plane recreated); then checks the region and
  prints each check: EKS cluster, EC2 instances, NAT gateways, Elastic IPs, EBS volumes, VPCs,
  load balancers in any remaining demo VPC, ECR repositories and log groups. It exits non-zero
  if anything is left, and is safe to re-run until it is clean.

**Your local cluster is never touched.** Every kubectl and helm call in `demo.sh` uses
`runs/aws-demo/kubeconfig` (the AWS CLI writes it with `--kubeconfig`), and the script refuses to
act unless that file's current context is the EKS cluster. `~/.kube/config` and its current context
(`k3d-watchstander`) are not read or changed. For ad hoc kubectl: `export
KUBECONFIG=runs/aws-demo/kubeconfig` in a separate shell.

**Access is port-forward only.** The services stay NodePort, as on k3d; on EKS that creates no
load balancer and the nodes sit in private subnets, so nothing is exposed to the internet and there
is no ELB to pay for or to clean up. The EKS API endpoint is public but limited to `admin_cidrs`.
If your public IP changes between `up` and `down`, kubectl can no longer reach the cluster; `down`
then skips the in-cluster cleanup and relies on the orphan-volume sweep after destroy.

## By hand

```sh
cd deploy/terraform/aws
terraform init
# edit envs/demo/demo.tfvars: admin_cidrs = ["<your ip>/32"]
terraform plan  -var-file=envs/demo/demo.tfvars -out=demo.tfplan
terraform apply demo.tfplan
aws eks update-kubeconfig --region ap-south-1 --name watchstander-demo --kubeconfig ../../../runs/aws-demo/kubeconfig
# ... install the charts (or Argo CD with ../../argocd/root.yaml), record ...
# delete PVCs and LoadBalancer Services first, then:
terraform destroy -var-file=envs/demo/demo.tfvars
```

CI only checks this code (`fmt`, `validate`, `tflint`, `checkov`, the EKS chart overlay through
kubeconform, `bash -n` on `demo.sh`); it never plans against an account and holds no AWS
credentials.
