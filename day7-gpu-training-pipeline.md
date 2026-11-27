# Day 7 runbook: first GPU training run on the cluster — image, MLflow, Argo, the SFT→DPO pipeline

Audience: you, Mehul, the moment Day 6 finishes with a Ready cluster, two t3.large CPU nodes, the NVIDIA device plugin installed, and the GPU node group sitting at 0 nodes.

Account facts (Mehul, 25 Nov 2026): the manager's written approval of the sandbox account is in hand. Budget **$1,000** (hard cap **$800**). **No spot instances.** Region **us-east-1**. GPU for all planning: **g5.2xlarge** (8 vCPU, 32 GiB, one A10G 24 GB, **$1.212/h on demand**, **$1.23/h with disk and NAT data**). The org SCP `p-cjfrhuux` denies `lambda:CreateFunction` and (almost certainly) `ec2:CreateVpc`/`ec2:CreateInternetGateway`, so the cluster was created in **existing-VPC mode** against `vpc-01dce3203678b4e27`. On-Demand G and VT quota (`L-DB2E81BA`) is **768 vCPU** — not a limit.

What this runbook does: proves one real GPU run through the **same Day-4/Day-5 pipeline you already ran on CPU**, but inside the cluster, using S3 for artifacts and in-cluster MLflow for tracking. What it does **not** do: vLLM serving, benchmark matrix, multi-node training, DLBacktrace, TabTune. Those are later days.

**Cost expectation for Day 7 end-to-end if you finish in one sitting: ≈ $8 to $12** (3–5 GPU hours + ~2 hours of extra cluster clock; the cluster was already running after Day 6). A forgotten GPU node costs **about $30/day**. The end-of-session checklist in section 10 is not optional.

---

## 0. What you get, and what it costs

| Step | What runs | Time | Cost added |
|---|---|---|---|
| 1 | Verify starting state (reads only) | 5 min | $0 |
| 2 | GPU smoke test (1 node, `nvidia-smi`) | 10 min of GPU time | ≈ $0.21 |
| 3 | Build the training image, push to ECR | 20–40 min of your time; ~5 min of cluster time | ≈ $0.02 (NAT data for one pull) |
| 4 | Install MLflow on the cluster (Postgres + S3 artifacts) | 15 min | $0 extra (runs on existing CPU nodes) |
| 5 | Install Argo Workflows | 10 min | $0 |
| 6 | Port the Day-4/Day-5 scripts to pipeline steps | 2–4 hours of your time, off-cluster | $0 |
| 7 | Submit the first Argo run (SFT only, 20 steps, CPU) | 10 min | $0 |
| 8 | First real GPU run: SFT→eval→merge→make-pairs→DPO→eval→gate | **2–4 GPU hours** | **≈ $3 to $6** |
| 9 | Compare GPU numbers against the CPU baseline from Day 5 | 10 min | $0 |
| 10 | End-of-session teardown | 5 min | saves $6.7/day of idle cluster, $29/day of a forgotten node |

**Clock reminder.** The cluster itself burns **≈ $0.28/h (~$6.7/day)** sitting idle. A g5.2xlarge **$1.23/h** on top when any GPU node is up. Day 7 adds nothing that is expensive when idle — the risk is a forgotten GPU node, not forgotten add-ons. The GPU node group lives at 0 nodes outside of runs.

---

## 1. Starting state (verify before you begin)

Run `aws/status.sh`. Expected shape (**[AWS, untested]**, from Day 6):

```
clusters:
  aligntune  ACTIVE  version=1.34  endpoint=https://... (public, restricted to __MY_IP__/32)
node groups:
  cpu        ACTIVE  desired=2  min=2  max=3  t3.large
  gpu-a10g   ACTIVE  desired=0  min=0  max=2  g5.2xlarge   ttl-hours=6
running instances tagged project=aligntune:
  i-...  t3.large  running  (2 CPU nodes)
  i-...  t3.large  running
billables that survive a cluster delete:
  (none of ours; the 4 NAT gateways listed are the sandbox's own)
```

Separately check:

```bash
kubectl get nodes
# 2 Ready nodes, label role=cpu, no role=gpu row yet
kubectl -n kube-system get pods -l name=nvidia-device-plugin-ds
# empty — the DaemonSet exists but has no GPU node to schedule on
kubectl -n kube-system get deploy ebs-csi-controller
# 2/2 Available
```

Also confirm on your laptop:

```bash
cd /Users/mrastogi/aligntune-project
source .venv/bin/activate
python -c "import json; m = json.load(open('results/sft-day4.json')); print(m['metrics']['category_macro_f1'])"
# 0.958 — your CPU baseline
```

Three things must all be true before you move on:
1. `aws/status.sh` shows a green `aligntune` cluster and 0 GPU nodes.
2. `kubectl get nodes` is Ready.
3. The CPU `sft-day4` and `dpo-day5` numbers in `results/` match what the Day 5 run printed. (They are the baseline this day validates against.)

If any of those is wrong, **stop** and fix it before you start the GPU clock.

---

## 2. GPU smoke test (10 minutes, ≈ $0.21)

The device plugin was installed in Day 6 §7 but has no GPU node to run on yet. This step scales one node up, verifies `nvidia-smi` runs in a pod, and scales back down. If this does not produce a UUID line, **do not** move on — the rest of the day is wasted if the device plugin is wrong.

```bash
cd /Users/mrastogi/aligntune-project/platform/aws
./gpu-up.sh 1
# 3 to 8 minutes; prints "GPU_UP 1 node(s). Run gpu-down.sh when finished."
```

Then:

```bash
kubectl apply -f ../k8s/03-gpu-smoke.yaml
kubectl -n argo wait --for=condition=Ready pod/gpu-smoke --timeout=120s
kubectl -n argo logs gpu-smoke
# Expected:
# GPU 0: NVIDIA A10G (UUID: GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx)
kubectl -n argo delete pod gpu-smoke
```

**Scale back down immediately**, even if you plan to keep going — image pull in step 3 does not need a GPU node:

```bash
./gpu-down.sh
```

Decisions here:
- No UUID in the logs → `kubectl -n kube-system logs -l name=nvidia-device-plugin-ds`; the plugin version is pinned in Day 6 §7 (`v0.20.2`). An ImagePullBackOff means the NAT route is broken; a `nvml` error means the AMI/driver combination is wrong. Fix before anything else.
- Smoke took longer than 8 minutes to get the GPU node Ready → `aws eks describe-nodegroup --cluster-name aligntune --nodegroup-name gpu-a10g --query 'nodegroup.health'`. Likely `InsufficientInstanceCapacity` in `us-east-1a`; try `us-east-1b` or `c` by recreating the group (Day 6 §6.1 and pitfalls §11).

---

## 3. Build the training image, push to ECR (20–40 min)

The repo has no Dockerfile yet; write one. Image goal: `python 3.11 + CUDA 12.4 + torch 2.13 + aligntune 0.1.35 + trl 1.7.1 + the `day*.py` scripts`. The pinned stack is already in your `requirements.txt`.

Create `docker/Dockerfile.train`:

```dockerfile
# [AWS, untested] Training image. One image, one role.
FROM nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/root/.cache/huggingface \
    TOKENIZERS_PARALLELISM=false \
    # Keep the TRL-only path. The AlignTune wheel vendors unsloth files that are AGPL;
    # we do not execute them (see guide §9). The Python preamble in each day script
    # additionally sets sys.modules["unsloth"] = None.
    PURE_TRL_MODE=1 TRL_ONLY_MODE=1 DISABLE_UNSLOTH_FOR_TRL=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3.11 python3.11-venv python3-pip git ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && ln -s /usr/bin/python3.11 /usr/local/bin/python \
 && ln -s /usr/bin/python3.11 /usr/local/bin/python3

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --upgrade pip \
 && python -m pip install -r requirements.txt

COPY day3_sft_smoke.py day4_sft_train.py day4_eval.py day4_compare.py day4_breakdown.py \
     day5_make_pairs.py day5_merge_sft.py day5_dpo_train.py day5_paired.py day5_log_lineage.py \
     make_tickets.py make_tickets_v2.py tickets_tiny.jsonl /app/

# The container reads inputs from and writes outputs to S3; mounting a local data/ dir is for dev only.
ENTRYPOINT ["python"]
```

Also create `.dockerignore`:

```
.venv/
__pycache__/
mlruns/
mlflow.db*
out/
results/
pool_runs/
data/
*.log
.git/
```

Build **amd64** (the cluster nodes are amd64; your laptop is arm64, so a plain `docker build` would push an unusable image):

```bash
docker buildx create --use --name aligntune 2>/dev/null || true
docker buildx inspect --bootstrap

# use the aws/env.sh values:
cd /Users/mrastogi/aligntune-project
. platform/aws/env.sh    # pulls ACCOUNT_ID, AWS_REGION, bucket/repo names

REGISTRY="${ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
REPO="aligntune/train"    # created by Day 6 §4 in the storage stack (note the slash — ECR allows path-style names)
TAG="0.1.$(git rev-parse --short HEAD 2>/dev/null || echo untagged)"

aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin "$REGISTRY"

docker buildx build \
  --platform linux/amd64 \
  --file docker/Dockerfile.train \
  --tag "${REGISTRY}/${REPO}:${TAG}" \
  --tag "${REGISTRY}/${REPO}:latest" \
  --push \
  .
```

Expected size: **8–10 GB** (torch + CUDA). ECR storage is $0.10 per GB-month ≈ **$1/month** per build if you keep both tags. Delete old tags monthly:

```bash
aws ecr list-images --repository-name "$REPO" --filter tagStatus=TAGGED
aws ecr batch-delete-image --repository-name "$REPO" --image-ids imageTag=0.1.<old>
```

**Store the image URI** somewhere the pipeline can read it (an env var, or write it into `platform/aws/local.env`):

```bash
echo "export TRAIN_IMAGE=${REGISTRY}/${REPO}:${TAG}" >> platform/aws/local.env
```

**Pitfall**: `docker buildx build --push` is a single step; if it fails after the long Python install, the layers are cached and a retry is cheap. If you build without `--push` and then `docker push` separately, the push itself takes 10–20 minutes over home internet for a fresh 9 GB image. Both are fine; one is less typing.

---

## 4. Install MLflow on the cluster (Postgres on PVC + S3 artifacts)

The `mlflow@mlflow` IRSA role is already defined in `platform/aws/eks/irsa.yaml.tmpl` (lines 23–34). It can `GetObject`/`PutObject` on `s3://${BUCKET}/mlflow/*`. If Day 6 §6.3 ran `eksctl create iamserviceaccount -f aws/.rendered/irsa.yaml`, the service account already carries the `eks.amazonaws.com/role-arn` annotation. Verify:

```bash
kubectl -n mlflow get sa mlflow -o yaml | grep role-arn
# eks.amazonaws.com/role-arn: arn:aws:iam::<account>:role/eksctl-aligntune-addon-iamserviceaccount-...
```

If the namespace does not exist, create it and re-run only the mlflow part:

```bash
kubectl create namespace mlflow
eksctl create iamserviceaccount --config-file platform/aws/.rendered/irsa.yaml --include=mlflow
```

Now deploy Postgres and the MLflow server. Create `deploy/mlflow/mlflow.yaml`:

```yaml
# [AWS, untested] Postgres on a 20 Gi gp3 PVC; MLflow 3.18 server; port 5000 only inside the cluster.
# EBS CSI driver was installed with the cluster (Day 6 §6.1 addons list).
apiVersion: v1
kind: Secret
metadata: { name: mlflow-db, namespace: mlflow }
type: Opaque
stringData:
  POSTGRES_USER: mlflow
  POSTGRES_PASSWORD: change-me-local-only
  POSTGRES_DB: mlflow
---
apiVersion: v1
kind: Service
metadata: { name: postgres, namespace: mlflow }
spec:
  clusterIP: None
  selector: { app: postgres }
  ports: [{ port: 5432, name: postgres }]
---
apiVersion: apps/v1
kind: StatefulSet
metadata: { name: postgres, namespace: mlflow }
spec:
  serviceName: postgres
  replicas: 1
  selector: { matchLabels: { app: postgres } }
  template:
    metadata: { labels: { app: postgres } }
    spec:
      nodeSelector: { role: cpu }
      containers:
      - name: postgres
        image: postgres:16.4
        envFrom: [{ secretRef: { name: mlflow-db } }]
        ports: [{ containerPort: 5432 }]
        readinessProbe:
          exec: { command: ["pg_isready", "-U", "mlflow"] }
          initialDelaySeconds: 10
        volumeMounts:
        - { name: data, mountPath: /var/lib/postgresql/data, subPath: pgdata }
  volumeClaimTemplates:
  - metadata: { name: data }
    spec:
      accessModes: [ReadWriteOnce]
      storageClassName: gp3
      resources: { requests: { storage: 20Gi } }
---
apiVersion: apps/v1
kind: Deployment
metadata: { name: mlflow, namespace: mlflow }
spec:
  replicas: 1
  selector: { matchLabels: { app: mlflow } }
  template:
    metadata: { labels: { app: mlflow } }
    spec:
      serviceAccountName: mlflow               # IRSA: can write s3://<bucket>/mlflow/*
      nodeSelector: { role: cpu }
      containers:
      - name: mlflow
        image: ghcr.io/mlflow/mlflow:v3.18.0
        command: ["bash","-lc"]
        args:
        - |
          set -e
          # Install BOTH psycopg drivers so a URI edit between postgresql:// (loads psycopg v3)
          # and postgresql+psycopg2:// (loads psycopg2) cannot crash the pod again.
          pip install --quiet 'psycopg[binary]' psycopg2-binary boto3
          exec mlflow server \
            --host 0.0.0.0 --port 5000 \
            --workers 2 \
            --backend-store-uri "postgresql://mlflow:${POSTGRES_PASSWORD}@${POSTGRES_HOST}:5432/mlflow" \
            --default-artifact-root "s3://${S3_BUCKET}/mlflow"
        envFrom:
        - secretRef: { name: mlflow-db }            # supplies POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB
        env:                                        # single env list (duplicate-key bug fixed)
        - { name: POSTGRES_HOST,              value: "postgres.mlflow.svc.cluster.local" }
        - { name: S3_BUCKET,                  value: "aligntune-__ACCOUNT_ID__-us-east-1" }
        - { name: AWS_REGION,                 value: "us-east-1" }
        - { name: AWS_STS_REGIONAL_ENDPOINTS, value: "regional" }
        ports: [{ containerPort: 5000 }]
        readinessProbe:
          httpGet: { path: /health, port: 5000 }
          initialDelaySeconds: 90                   # allow pip install to finish before health probe
          periodSeconds: 10
          failureThreshold: 6
        resources:
          requests: { cpu: "200m", memory: "1Gi" }
          limits:   { cpu: "1",    memory: "3Gi" }  # 2 gunicorn workers fit under this; 5-worker default OOMs at 2Gi
---
apiVersion: v1
kind: Service
metadata: { name: mlflow, namespace: mlflow }
spec:
  type: ClusterIP
  selector: { app: mlflow }
  ports: [{ port: 5000, name: http, targetPort: 5000 }]
```

Replace `__ACCOUNT_ID__`:

```bash
sed -i.bak "s/__ACCOUNT_ID__/${ACCOUNT_ID}/g" deploy/mlflow/mlflow.yaml
kubectl apply -f deploy/mlflow/mlflow.yaml
kubectl -n mlflow rollout status sts/postgres --timeout=180s
kubectl -n mlflow rollout status deploy/mlflow --timeout=180s
```

Smoke-test from your laptop. **Use local port 15000, not 5000** — recent macOS versions (Monterey+) run AirPlay Receiver on port 5000, which silently steals the bind and returns `403` for unknown paths. Either forward on 15000 or disable AirPlay Receiver in System Settings → General → AirDrop & Handoff. Also note: MLflow 3.x uploads artifacts **client-direct** to S3 (not proxied through the server), so your laptop's `.venv` needs `boto3` locally — `pip install boto3` in the venv.

```bash
kubectl -n mlflow port-forward svc/mlflow 15000:5000 &
PF_PID=$!
sleep 3                                   # wait for "Forwarding from 127.0.0.1:15000 -> 5000"
curl -s http://127.0.0.1:15000/health && echo    # expect "OK"
MLFLOW_TRACKING_URI=http://127.0.0.1:15000 python -c "
import mlflow, tempfile, pathlib
mlflow.set_experiment('day7-ping')
with mlflow.start_run(run_name='ping') as run:
    mlflow.log_metric('ok', 1.0)
    p = pathlib.Path(tempfile.gettempdir()) / 'hello.txt'
    p.write_text('mlflow + s3 ok')
    mlflow.log_artifact(str(p))           # proves client→S3 direct upload works
    print('MLFLOW_OK run_id:', run.info.run_id)
"
kill $PF_PID 2>/dev/null

# Verify the artifact actually landed in S3:
aws s3 ls "s3://aligntune-${ACCOUNT_ID}-us-east-1/mlflow/" --recursive --region us-east-1 | tail -5
```

**Pitfall**: PVC stays `Pending`. Day 6 pitfalls §11 covers it: the EBS CSI controller needs its IRSA role (the cluster file `platform/aws/eks/cluster-existing-vpc.yaml.tmpl:35` requests `ebsCSIController: true`). `kubectl -n kube-system get pods -l app=ebs-csi-controller` must be `Running`.

**Pitfall**: MLflow pod CrashLoopBackOff with `botocore.exceptions.NoCredentialsError` — the SA annotation did not land. Re-run `eksctl create iamserviceaccount ... --include=mlflow` and `kubectl rollout restart -n mlflow deploy/mlflow`.

---

## 5. Install Argo Workflows (10 min)

```bash
kubectl create namespace argo || true
# Pin a tested version. v3.5.x works with Kubernetes 1.34. The guide §0.2 uses v4.1.6;
# that is fine too (I did not test it against 1.34; check the compatibility note on their release page first).
ARGO_VERSION="v3.5.11"
kubectl apply -n argo \
  -f https://github.com/argoproj/argo-workflows/releases/download/${ARGO_VERSION}/install.yaml

kubectl -n argo rollout status deploy/workflow-controller --timeout=180s
kubectl -n argo rollout status deploy/argo-server --timeout=180s
```

Bind IRSA on the pipeline service account (already defined in `platform/aws/eks/irsa.yaml.tmpl:10`). It has read/write on `s3://${BUCKET}/*` — this is what Argo uses to write workflow artifacts and your `day*.py` scripts use for datasets and adapters.

```bash
kubectl -n argo get sa pipeline -o yaml | grep role-arn
# must show eks.amazonaws.com/role-arn: ...
# If missing:
eksctl create iamserviceaccount --config-file platform/aws/.rendered/irsa.yaml --include=pipeline
```

Point Argo at an S3 artifact repository. Create `deploy/argo/artifact-repo.yaml`:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: artifact-repositories
  namespace: argo
  annotations:
    workflows.argoproj.io/default-artifact-repository: aligntune-s3
data:
  aligntune-s3: |
    archiveLogs: true
    s3:
      endpoint: s3.us-east-1.amazonaws.com
      bucket: aligntune-__ACCOUNT_ID__-us-east-1
      keyFormat: "argo/{{workflow.name}}/{{pod.name}}"
      useSDKCreds: true
```

```bash
sed -i.bak "s/__ACCOUNT_ID__/${ACCOUNT_ID}/g" deploy/argo/artifact-repo.yaml
kubectl apply -f deploy/argo/artifact-repo.yaml
```

Switch argo-server to `--auth-mode=server` so dev clients don't need to carry a token on every request. The default `client` mode returns `{"code":16,"message":"token not valid"}` on `curl /api/v1/version`. In `server` mode the server trusts its own in-cluster SA.

```bash
kubectl -n argo patch deployment argo-server --type='json' -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/args","value":["server","--auth-mode=server"]}
]'
kubectl -n argo rollout status deploy/argo-server --timeout=120s
```

Install the CLI (if you have not already) and smoke-test. **Use local port 12746, not 2746** — not that 2746 collides with anything, but it keeps the AirPlay-adjacent port-shifting pattern consistent across the runbook.

```bash
brew install argo
kubectl -n argo port-forward svc/argo-server 12746:2746 &
sleep 3    # wait for "Forwarding from 127.0.0.1:12746 -> 2746"
curl -ks https://127.0.0.1:12746/api/v1/version | python -m json.tool   # expect JSON version block
# UI at https://127.0.0.1:12746 (self-signed cert in dev; accept once)
argo -n argo list     # empty on a fresh install
```

**Pitfall**: `argo submit` immediately fails with `AccessDenied: s3://...`. The SA was added, but the pod picking up the IRSA credential requires `AWS_STS_REGIONAL_ENDPOINTS=regional` and the sidecar `eks-pod-identity-webhook` in `kube-system` — these come with the cluster by default, but if you disabled it, a workflow step never sees the IRSA token. Confirm: `kubectl -n kube-system get pods -l app.kubernetes.io/name=aws-pod-identity-webhook`.

---

## 6. Port the Day-4/Day-5 scripts to pipeline steps

The scripts are now env-driven. **Default is still CPU** — your laptop keeps working with no changes. Set `ALIGNTUNE_DEVICE=gpu` in the pod env to unlock the GPU path.

### Env vars the scripts read

| Variable | CPU default | GPU default | Effect |
|---|---|---|---|
| `ALIGNTUNE_DEVICE` | `cpu` | set to `gpu` | Flips device_map/precision defaults; disables the DPO monkey-patch |
| `DEVICE_MAP` | `cpu` | `auto` | Passed into `create_sft_trainer` / `create_rl_trainer` / `AutoModelForCausalLM.from_pretrained` |
| `PRECISION` | `fp32` | `bf16` | Same |
| `DAY5_MERGE_BASE` / `_ADAPTER` / `_OUT` | hard-coded local paths | override in the pod | Lets `day5_merge_sft.py` run against pod-local paths that the Argo step prefetched |
| `MLFLOW_TRACKING_URI` | `sqlite:///mlflow.db` | `http://mlflow.mlflow.svc.cluster.local:5000` | `day4_eval.py` and `day5_log_lineage.py` already read this; no code change needed |

### What each script now does

| File | Changed |
|---|---|
| `day4_sft_train.py` | Device gate after the unsloth preamble; `create_sft_trainer(precision=_PRECISION, device_map=_DEVICE_MAP, ...)`; `SFT_OK` log line includes device/precision for debugging |
| `day4_eval.py` | Same device gate; model load uses `dtype=torch.bfloat16 + device_map="auto"` on GPU; generation loop moves `enc` tensors to `model.device` when on GPU |
| `day5_dpo_train.py` | Device gate; **`CpuDPOConfig` monkey-patch is now gated behind `if _DEVICE == "cpu":`** — on GPU, vanilla `trl.DPOConfig` is used (bf16=True, use_cpu=False); `create_rl_trainer(precision=_PRECISION, device_map=_DEVICE_MAP, ...)` |
| `day5_merge_sft.py` | Device gate; `BASE`/`ADAPTER`/`OUT` via env; dtype = `torch.bfloat16` on GPU, `torch.float32` on CPU |

The `sys.modules["unsloth"] = None` block stays untouched in all four files — it keeps the TRL-only path forced regardless of device (see guide §9 for the licensing reason).

### Data and artifact I/O between steps

The scripts still read local paths (`data/tickets_train.jsonl`, `out/sft-day4/adapter`, etc.). The Argo step's shell wraps each `python day*.py` with `aws s3 cp` before and after:

```bash
# step shell inside the pod (see §7 WorkflowTemplate)
mkdir -p data out
aws s3 cp --recursive s3://${BUCKET}/runs/${RUN_ID}/data/ ./data/
python day4_sft_train.py
aws s3 cp --recursive out/sft-day4/ s3://${BUCKET}/runs/${RUN_ID}/sft/
```

The `awscli` binary is in the image via `requirements-train.txt`. `boto3` is also there if you want a Python S3 shim instead.

### Resume

AlignTune 0.1.35 does not have SFT resume in the wheel; the commit `f53b41d` on `main` does (guide §3 Phase F2). If you want it, install from that commit in the Dockerfile:

```
RUN python -m pip install "git+https://github.com/Lexsi-Labs/aligntune@f53b41d"
```

DPO and GRPO still have no resume; keep those jobs under 2 hours so a lost pod is cheap.

---

## 7. The Argo WorkflowTemplate (declarative pipeline)

The template lives at `deploy/argo/pipeline.yaml` in the repo. One `WorkflowTemplate` named `aligntune-pipeline`, nine templates — one per DAG task — each with its own bash wrapper that does `aws s3 cp` pull → `python day*.py` → `aws s3 cp` push. Writing out each step rather than using a shared parameterized template means per-step failures land in a specific pod log and the S3 I/O is readable in the YAML.

### Task graph

```
prepare-data ─► sft ─┬─► eval-sft ──────────┐
                     ├─► merge ──────┐       ├─► gate
                     └─► eval-pool ─► make-pairs ─► dpo ─► eval-dpo ─┘
```

### S3 layout per run

All intermediate artifacts live under `s3://${BUCKET}/runs/${RUN_ID}/`:

| Prefix | Producer | Consumer |
|---|---|---|
| `data/` | prepare-data | sft, eval-sft, eval-pool, make-pairs, eval-dpo |
| `sft/` | sft | eval-sft, merge, eval-pool |
| `sft-merged/` | merge | dpo, eval-dpo |
| `pool-sft-day4/` | eval-pool | make-pairs |
| `pairs/` | make-pairs | dpo |
| `dpo/` | dpo | eval-dpo |
| `eval-sft/`, `eval-dpo/` | eval steps | gate |
| `gate/` | gate | (terminal) |

### Why CPU vs GPU per step

| Step | Node | Why |
|---|---|---|
| prepare-data, eval-sft, eval-pool, make-pairs, eval-dpo, gate | cpu | pure Python, S3 I/O, 300 inferences on 0.5B fit in CPU wall time <3 min |
| merge | cpu | one `AutoModelForCausalLM.from_pretrained` + `merge_and_unload` + save → ~30 s on a t3.large; keeps the GPU at 0 nodes between sft and dpo |
| sft, dpo | gpu | the only steps with trainer backward passes; must be on the A10G |

### Key env vars on every step

- `RUN_ID`, `BUCKET` — resolve S3 paths.
- `AWS_REGION=us-east-1`, `AWS_STS_REGIONAL_ENDPOINTS=regional` — IRSA token refresh via regional STS.
- `MLFLOW_TRACKING_URI=http://mlflow.mlflow.svc.cluster.local:5000` — eval runs log here.
- `ALIGNTUNE_DEVICE=gpu` + `DEVICE_MAP=auto` + `PRECISION=bf16` on GPU steps; `cpu` otherwise.
- `DAY5_LR=3e-5` on the dpo step — **never 5e-5**; Day 5 §5 observed collapse at that LR on this recipe.

### Apply the template

```bash
kubectl apply -f deploy/argo/pipeline.yaml
kubectl -n argo get workflowtemplate aligntune-pipeline
# NAME                  AGE
# aligntune-pipeline    <seconds>
```

The template is a passive definition — nothing starts until you `argo submit` a workflow from it (§8).

---

## 8. First GPU run (2–4 GPU hours, ≈ $3 to $6)

**Important**: EKS managed node groups do **not** autoscale on their own. A pending GPU pod will **not** start a node. You have two options:

1. **Manual scale, default path** (simplest): run `aws/gpu-up.sh 1` before submitting, let the DAG run, `aws/gpu-down.sh` after. This is what Day 6 planned; `ttl-hours=6` on the node group tag means the laptop reaper (`aws/reaper-local.sh`) scales it back if you forget.
2. **Install Cluster Autoscaler** (Helm chart, ~15 min extra). This lets Argo trigger a node start. Out of scope for this day; add it only if the "manual scale → submit" loop becomes a nuisance.

Default path:

```bash
cd /Users/mrastogi/aligntune-project/platform/aws
./gpu-up.sh 1          # ~5 minutes; brings a g5.2xlarge up
kubectl get nodes -l role=gpu     # Ready
cd ../..

# One-shot SFT-only rehearsal first (CPU, 20 steps, free):
argo -n argo submit --from WorkflowTemplate/aligntune-pipeline \
  --parameter run-id=rehearsal-$(date +%s) \
  --parameter image="${TRAIN_IMAGE}" \
  --parameter s3-bucket="aligntune-${ACCOUNT_ID}-us-east-1" \
  --parameter max-samples=64 \
  --watch
```

If the rehearsal goes green, submit the real GPU run:

```bash
argo -n argo submit --from WorkflowTemplate/aligntune-pipeline \
  --parameter run-id=gpu-first-$(date +%Y%m%d) \
  --parameter image="${TRAIN_IMAGE}" \
  --parameter s3-bucket="aligntune-${ACCOUNT_ID}-us-east-1" \
  --watch
```

Expected timeline on one A10G, bf16:

| Step | CPU wall (Day 5 observed) | GPU wall (expected) |
|---|---|---|
| prepare-data | ~5s | ~5s |
| sft (600 rows, 2 epochs) | ~5–7 min | **45–90 s** |
| eval-sft (150 rows) | 60 s | 60 s (CPU step; same) |
| merge | 10 s | 10 s |
| eval-pool (300 rows) | 2 min | 2 min (CPU) |
| make-pairs | 2 s | 2 s |
| dpo (300 pairs, 2 epochs) | ~15 min | **1–2 min** |
| eval-dpo | 60 s | 60 s |
| gate | 1 s | 1 s |
| **Total wall** | **~25 min** | **~10 min**, of which ≤ 3 min is GPU-bound |

So one run of SFT+DPO should be ≤ **~$0.15** of GPU time, and the dominant cost is the **15–20 min of a GPU node sitting between steps**. To cut that, schedule `sft` and `dpo` consecutively (the template already does; the GPU node stays for both). Expect ~**$1.50** of GPU per end-to-end run. Four rehearsals in a day → **≈ $6**.

**The moment the DAG finishes**, scale the GPU back:

```bash
cd platform/aws && ./gpu-down.sh
```

If the DAG is waiting on a GPU pod that never schedules, check `kubectl describe pod` for `FailedScheduling: 0/3 nodes are available: 2 node(s) didn't match Pod's node affinity, 1 node(s) had untolerated taint`. That means `gpu-up.sh` did not finish bringing the node up; `aws eks describe-nodegroup --cluster-name aligntune --nodegroup-name gpu-a10g --query 'nodegroup.health'`.

---

## 9. Validate GPU numbers against the CPU baseline (10 min)

The point of this day is **the platform runs the same workload with the same numbers**, not a new experiment. Pull the eval JSON from S3 and diff:

```bash
aws s3 cp "s3://aligntune-${ACCOUNT_ID}-us-east-1/runs/gpu-first-$(date +%Y%m%d)/sft/results/sft-day4.json" /tmp/sft-gpu.json
python -c "
import json, sys
cpu = json.load(open('results/sft-day4.json'))['metrics']
gpu = json.load(open('/tmp/sft-gpu.json'))['metrics']
keys = ['json_valid_strict','schema_valid','category_accuracy','category_macro_f1',
        'priority_accuracy','priority_within_one','summary_rougeL']
for k in keys:
    d = gpu[k] - cpu[k]
    flag = '  !!!' if abs(d) > 0.05 else ''
    print(f'{k:25s}  cpu={cpu[k]:.3f}  gpu={gpu[k]:.3f}  delta={d:+.3f}{flag}')
"
```

Expectation: every delta inside **±0.02** (bf16 vs fp32 numerical drift on a 0.5B model; verified elsewhere, not here). A delta over **±0.05** means something broke — the top suspects, in order:

1. The script accidentally ran on CPU inside the pod (check the pod logs for `unsloth actually imported: False` and the training wall seconds — should be under 2 min).
2. `PRECISION=bf16` combined with the AlignTune DPO example's `lr=5e-5` collapsed the adapter (guide §3 Phase C: **5e-5 collapses this recipe**; stable band is **1e-5 to 3e-5**). Re-run with `DAY5_LR=3e-5`.
3. The merged-SFT base path is wrong and DPO started from the raw base model. Check the `base_model` field in the `dpo-day5` run's `config` block.

Same diff for `dpo-day5.json` and `pool-sft-day4.json` for completeness.

---

## 10. End-of-session teardown (not optional)

Every session, before closing the laptop, run:

```bash
cd /Users/mrastogi/aligntune-project/platform/aws
./session-end.sh
```

It scales the GPU group to 0, waits up to 6 minutes until no g5 instance is `pending` or `running`, lists every still-running EC2 instance with `project` tag (ours) and without (not ours), and prints what `aws/reaper-local.sh --dry-run` would do. Expected final line when all is well:

```
GPU nodes: 0.  Running instances tagged project=aligntune: the 2 CPU nodes only.  SESSION_END_OK
```

Additional house-keeping once a week:

```bash
argo -n argo delete --older 7d       # keep MLflow for the history; drop Argo workflow CRDs
kubectl -n argo get workflows        # should be short
```

Stopping for more than a day:

```bash
./teardown.sh --yes                  # deletes the cluster; keeps S3 + ECR
# Re-run Day 6 §6.3 next time you want a cluster back
```

**Hard rule**: if the cumulative actual in `docs/cost-log.md` passes **$800**, run `teardown.sh --all --yes` and stop for the month. The guide §0.2 "staged plan with per-stage caps" is the budget contract.

---

## 11. Pitfalls

| Symptom | Meaning | Fix |
|---|---|---|
| GPU pod stuck `Pending`, `FailedScheduling` with `untolerated taint` | GPU node is at 0 and managed node groups do not autoscale | `aws/gpu-up.sh 1` first; or install Cluster Autoscaler |
| GPU pod stuck `Pending`, `0/3 nodes are available` and no `taint` reason | `role: gpu` label mismatch | `kubectl get nodes --show-labels | grep role=gpu` |
| `ImagePullBackOff` on the training image | ECR login expired on the node (12-hour auth), or the image is arm64 | Node restarts refresh the credential; rebuild with `--platform linux/amd64` |
| `NoCredentialsError` / `AccessDenied s3://...` in a workflow step | IRSA SA annotation missing or `aws-pod-identity-webhook` is down | `kubectl -n argo get sa pipeline -o yaml` and `kubectl -n kube-system get pods -l app.kubernetes.io/name=aws-pod-identity-webhook` |
| MLflow Postgres PVC `Pending` for minutes | EBS CSI controller not healthy | `kubectl -n kube-system get pods -l app=ebs-csi-controller`; re-check `ebsCSIController: true` in `cluster-existing-vpc.yaml.tmpl:35` |
| GPU run metrics 5+ points off the CPU baseline | precision drift from `lr=5e-5` (guide §3 Phase C) **or** the pod silently ran on CPU | set `DAY5_LR=3e-5`; check the pod logs for `unsloth actually imported:` and the training wall seconds |
| Argo UI 2746 shows `self-signed certificate` | Expected in dev | Accept the warning once; or `argo -n argo list` from the CLI instead |
| `kubectl top nodes` returns `Error: metrics not available` | metrics-server addon rollout not finished yet | Wait; `kubectl -n kube-system rollout status deploy/metrics-server` |
| Workflow step passes but MLflow has no run | The step did not have `MLFLOW_TRACKING_URI` set, or the cluster DNS for `mlflow.mlflow.svc.cluster.local` did not resolve | `kubectl exec -n argo <pod> -- nslookup mlflow.mlflow.svc.cluster.local` |
| NAT data cost spike on the bill | Fresh ECR image pull on every GPU node bring-up (9 GB × $0.045/GB ≈ $0.40) | Either keep the GPU node up between sibling steps (already how the template is written) or install an S3 VPC endpoint for ECR layers; **probably already present** — `aws/vpc-discover.sh` lists `vpce` endpoints |
| `argo submit` says `template not found` | Namespace or `WorkflowTemplate` wrong | `kubectl -n argo get workflowtemplate`; the submit flag is `--from WorkflowTemplate/aligntune-pipeline`, not the file path |

---

## 12. What is verified vs not

| Piece | Status |
|---|---|
| `day4_eval.py`, `day4_sft_train.py`, `day5_*` on CPU with the current numbers | **Verified** (Day 3–5 on your laptop; `results/sft-day4.json`, `results/dpo-day5.json`) |
| The CPU → GPU numbers match within ±0.02 on bf16 A10G | **Expected**, **not verified here** — the first GPU run is the verification |
| The Dockerfile pattern | **Verified** against the pinned stack (`torch==2.13.0`, `trl==1.7.1`, `aligntune==0.1.35`); a real build was not run |
| The MLflow deployment YAML against EKS 1.34 and the EBS CSI driver installed by Day 6 | **[AWS, untested]** |
| The Argo install at `v3.5.11` against EKS 1.34 | **[AWS, untested]** — their compatibility matrix is the source of truth |
| The WorkflowTemplate compiles and passes `argo lint` | **Not verified here**; run `argo -n argo lint deploy/argo/pipeline.yaml` before `submit` |
| The IRSA annotations on `pipeline@argo` and `mlflow@mlflow` carry the right role ARN | **Depends on Day 6 §6.3**; verified by `kubectl get sa ... -o yaml` |
| Everything that costs real AWS money | **[AWS, untested]** |

Everything in this runbook is first-run material. Expect at least one pod to fail the first time; the retries in the template catch a single transient; a second failure is a real problem — read `kubectl -n argo logs <pod>` and the pitfalls table before you re-submit. Do not spin the GPU up to "see what happens": the cost is small ($1.23/h) but the habit is bad.

---

## 13. What comes next (not in this runbook)

- **Day 8 (vLLM benchmark matrix)**: serve the SFT and DPO adapters with vLLM across g5.xlarge, g5.2xlarge, g6.xlarge, g6e.xlarge; p50/p95 latency, tokens/s, **$ per 1M tokens**. Guide §0.2 S6; **≈ $33 of GPU time**.
- **Day 9 (multi-node SFT + node-loss test)**: JobSet across 2× g5.2xlarge, terminate one node mid-run, confirm resume from checkpoint. Guide §0.2 S5; **≈ $38**.
- **Day 10 (GRPO)**: verifiable-reward RL on 0.5B and 1.5B. Guide §0.2 S4; **≈ $73**.
- **Day 11 (DLBacktrace, TabTune, tear down)**: optional interpretability stage in its own torch-2.6 image and a TabTune job; delete the cluster. Guide §0.2 S7; **≈ $25 and the cluster window ends**.

Each of these is its own runbook. Do not attempt them inside this one.
