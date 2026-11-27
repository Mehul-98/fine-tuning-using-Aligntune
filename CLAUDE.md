# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

A day-by-day workflow that fine-tunes **Qwen/Qwen2.5-0.5B-Instruct** for IT-ticket triage (JSON output: `category`, `priority`, `summary`) using the `aligntune` Python package (a wrapper over TRL + PEFT). SFT on Day 4 produces a LoRA adapter; DPO on Day 5 refines it from preference pairs built off a held-out pool.

Training scripts run on **CPU by default** (laptop rehearsal); set `ALIGNTUNE_DEVICE=gpu` (plus optional `DEVICE_MAP` / `PRECISION` overrides) to opt into the GPU path. The `platform/` tree is the EKS runbook — see `day7-gpu-training-pipeline.md` for the GPU workflow. Both paths share the same `day*.py` scripts.

## Repository layout (orient here first)

- `make_tickets_v2.py` — synthetic ticket generator. Writes `data/tickets_{train,eval,pool}.jsonl` + `data/manifest.json` with SHA256s, template-disjointness check, and a 4-gram Jaccard leakage bound between splits. `make_tickets.py` is an older 80-row smoke generator kept only for `tickets_tiny.jsonl` / Day 3.
- `day3_sft_smoke.py` — 64-sample smoke SFT; proves the environment works.
- `day4_sft_train.py` — real SFT run → `out/sft-day4/adapter`.
- `day4_eval.py` — evaluates a `(base [+ adapter], mode, system)` combination against `data/tickets_eval.jsonl`, writes `results/{name}.json`, `results/{name}_predictions.jsonl`, `results/{name}_failures.jsonl`, and logs to MLflow.
- `day4_compare.py` — one-line-per-run table across every `results/*.json`, plus a partial PASS/FAIL gate (`json_valid ≥ 0.98`, `macro-F1 ≥ base + Δ`).
- `day4_breakdown.py` — per-ticket-type priority accuracy, category confusions, weakest templates for one named run.
- `day5_merge_sft.py` — folds the SFT LoRA into the base weights → `out/sft-day4-merged` (needed because DPO starts *from* this and uses it as the frozen reference).
- `day5_make_pairs.py` — builds `data/dpo_pairs.jsonl` from the **pool** split only. `chosen` = gold JSON. `rejected` = the sft-day4 model's wrong output when it failed (stored under `source="model_failure"`), otherwise a deterministic corruption (`priority_shift`, `category_confusable`, `category_invented`, `env_rule_inverted`). Runs a leakage check against the eval split and exits non-zero on `LEAKAGE_FAIL`.
- `day5_dpo_train.py` — DPO over the pairs → `out/dpo-day5/adapter`. Reads `DAY5_BETA`, `DAY5_LR`, `DAY5_EPOCHS`, `DAY5_MAX_STEPS`, `DAY5_SFT_WEIGHT`, `DAY5_OUT`, `DAY5_RUN` from env.
- `day5_paired.py` — paired per-ticket comparison of two named runs (defaults `sft-day4` vs `dpo-day5`): counts flips, two-sided exact sign-test p.
- `day5_log_lineage.py` — single MLflow run that records data/adapter SHA256s and headline deltas between SFT and DPO.
- `data/`, `results/`, `pool_runs/`, `out/` — artifacts; `mlflow.db` + `mlruns/` — MLflow backing store.
- `platform/aws/*.sh`, `platform/aws/cfn/`, `platform/aws/eks/`, `platform/k8s/*.yaml` — untested EKS / cost-guard bring-up scripts. See the AWS section below.

## Running the pipeline

The `aligntune` package is installed into `.venv/`. Activate it once:

```bash
source .venv/bin/activate
```

End-to-end order (CPU-only, each step is idempotent for the paths it writes):

```bash
python make_tickets_v2.py                                         # regenerate data/ (seeded)
python day4_sft_train.py                                          # out/sft-day4/adapter
python day4_eval.py --name base-plain                             # baseline
python day4_eval.py --name base-fewshot --mode fewshot
python day4_eval.py --name sft-day4 --adapter out/sft-day4/adapter
python day4_compare.py sft-day4 base-fewshot 0.10                 # table + gate
python day5_merge_sft.py                                          # out/sft-day4-merged
# Score the merged SFT model on the pool split before building pairs:
python day4_eval.py --name pool-sft-day4 --adapter out/sft-day4/adapter \
    --eval-file data/tickets_pool.jsonl
mv results/pool-sft-day4* pool_runs/                              # day5_make_pairs reads from here
python day5_make_pairs.py                                         # data/dpo_pairs.jsonl (+ leakage gate)
python day5_dpo_train.py                                          # out/dpo-day5/adapter
python day4_eval.py --name dpo-day5 --base out/sft-day4-merged --adapter out/dpo-day5/adapter
python day5_paired.py sft-day4 dpo-day5
python day5_log_lineage.py
```

Common knobs:

- **Single eval override**: `day4_eval.py --limit 20 --batch-size 4 --max-new-tokens 90 --experiment day4-eval`.
- **Short Day-3 system prompt**: pass `--system short` to replay the Day-3 adapter's training conditions; Day 4+ uses `--system long` (the canonical `SYSTEM_LONG` from `make_tickets_v2.py` — the *same* string Day 5 embeds into pair prompts).
- **DPO ablations**: `DAY5_BETA=0.05 DAY5_SFT_WEIGHT=0.0 DAY5_OUT=out/dpo-day5-nosft python day5_dpo_train.py`.

MLflow UI:

```bash
mlflow ui --backend-store-uri sqlite:///mlflow.db
```

Experiments: `day3-sft-smoke`, `day4-sft`, `day4-eval`, `day5-dpo`.

## Things that are easy to get wrong

- **This directory is not its own git repo.** `git rev-parse --show-toplevel` from inside `aligntune-project/` returns `/Users/mrastogi` — an unrelated repo that tracks the home directory. Do not `git commit` here expecting it to version `aligntune-project`; initialize a repo first if that is what the user wants.
- **The unsloth import is blocked unconditionally.** Every entry script starts with the same preamble:
  ```python
  sys.modules["unsloth"] = None
  sys.modules["unsloth_zoo"] = None
  os.environ.setdefault("PURE_TRL_MODE", "1")
  os.environ.setdefault("TRL_ONLY_MODE", "1")
  os.environ.setdefault("DISABLE_UNSLOTH_FOR_TRL", "1")
  ```
  The `sys.modules["unsloth"] = None` line is **load-bearing**: it forces `ImportError` if anything in the `aligntune` package tries to import `unsloth`, so the TRL path is taken. Keep this preamble on any new training/eval script, and do not reorder it below `from aligntune...`.
- **Device/precision are env-driven.** Immediately after the preamble, each training/eval script reads:
  ```python
  _DEVICE = os.environ.get("ALIGNTUNE_DEVICE", "cpu")
  if _DEVICE == "cpu":
      os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
  _DEVICE_MAP = os.environ.get("DEVICE_MAP", "cpu" if _DEVICE == "cpu" else "auto")
  _PRECISION  = os.environ.get("PRECISION",  "fp32" if _DEVICE == "cpu" else "bf16")
  ```
  CPU rehearsal is the default (no env set → same behaviour as before). The training pod on EKS sets `ALIGNTUNE_DEVICE=gpu`, which flips `device_map` to `auto` and precision to `bf16`.
- **`day5_dpo_train.py` monkey-patches `trl.DPOConfig` *only on CPU*.** `aligntune==0.1.35` never sets `use_cpu=True`, and `trl==1.7.1` defaults `bf16=True`, which raises on a CPU box. The `CpuDPOConfig` subclass (sets `use_cpu=True`, `bf16=False`, `fp16=False`) is now **gated behind `if _DEVICE == "cpu":`** — on GPU, vanilla `trl.DPOConfig` is used and bf16 is what we want on the A10G.
- **DPO reference model = the merged SFT weights.** `day5_dpo_train.py` sets `model_name="out/sft-day4-merged"`, so `day5_merge_sft.py` must run first. `out/sft-day4-merged/` is the DPO *reference* (adapter disabled) and the *starting point* for the new LoRA.
- **`day5_make_pairs.py` reads `pool_runs/pool-sft-day4_predictions.jsonl`, not `results/`.** That file is the sft-day4 model's predictions on the **pool** split (300 tickets) — produce it with `day4_eval.py --eval-file data/tickets_pool.jsonl` then move/rename. The script asserts predictions cover the pool exactly.
- **Data split invariants.** Templates are disjoint across train/eval/pool (69 train-side, 23 eval-side, no overlap); `day5_make_pairs.py` additionally enforces zero exact-text overlap and `max_4gram_jaccard < 0.6` between pair prompts (= pool tickets) and the eval split. Regenerating `data/` changes every SHA256 in `data/manifest.json` and invalidates every downstream artifact.
- **Results naming is the join key.** `day4_eval.py --name foo` is what MLflow runs, result JSON, prediction JSONL, and `day4_compare.py` / `day5_paired.py` all key off. Reuse an existing name only when you mean to overwrite.

## AWS / EKS scripts (`platform/aws`, `platform/k8s`)

Every shell script here is labelled `[AWS, untested]` in its header. They are a staged runbook for building a disposable EKS cluster with a GPU node group and a cost-reaper Lambda — nothing in the Python training loop consumes any of this yet.

- `aws/env.sh` is sourced by every other `aws/*.sh` and must not be executed. Account-specific overrides go in `aws/local.env` (git-ignored; it already contains `ALERT_EMAIL` and `EXPECTED_ACCOUNT_ID`).
- Sequence: `00-preflight.sh` (read-only, also writes `aws/quota.env`) → `01-deploy-storage.sh` → `02-deploy-guard.sh` → `03-create-cluster.sh` → `04-install-addons.sh`. `gpu-up.sh N` / `gpu-down.sh` scale the `gpu-a10g` node group in place. `teardown.sh [--all] --yes` tears down.
- There is an automatic reaper Lambda (6-hour TTL on GPU nodes) only when `GUARD_REAPER=yes`. If an SCP denies Lambda/IAM, set `GUARD_REAPER=no` and rely on `reaper-local.sh` + `session-end.sh` instead. `session-end.sh` scales GPUs to 0 and lists every still-running instance — run it before closing the laptop.
- `stack-lib.sh` is the shared helper for CloudFormation stack handling. Its `stack_failures` function decodes `sts:DecodeAuthorizationMessage` blobs to name the denied action and maps common denies to the exact env-var workaround (`GUARD_REAPER=no`, `GUARD_ALARMS=no`, `BUCKET_LIFECYCLE=no`, existing-VPC mode, …).
- If `EXISTING_VPC_ID` is set in `local.env`, eksctl re-uses that VPC and its private subnets (default path for the shared sandbox account); if empty, eksctl creates its own VPC (needs `ec2:CreateVpc` and friends — often SCP-denied).

Do not run anything under `platform/aws/` speculatively: `03-create-cluster.sh` starts the EKS clock at roughly \$0.28/hour and `gpu-up.sh` adds \$1.23/hour per g5.2xlarge.
