"""Day 4 eval: score a model (base or base+LoRA adapter) on the held-out ticket split; log to MLflow."""
import argparse, json, os, re, sys, time
sys.modules["unsloth"] = None
sys.modules["unsloth_zoo"] = None
os.environ.setdefault("PURE_TRL_MODE", "1")
os.environ.setdefault("TRL_ONLY_MODE", "1")
os.environ.setdefault("DISABLE_UNSLOTH_FOR_TRL", "1")
_DEVICE = os.environ.get("ALIGNTUNE_DEVICE", "cpu")
if _DEVICE == "cpu":
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
_DEVICE_MAP = os.environ.get("DEVICE_MAP", "cpu" if _DEVICE == "cpu" else "auto")
_PRECISION = os.environ.get("PRECISION", "fp32" if _DEVICE == "cpu" else "bf16")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

CATS = ["network", "identity_access", "storage", "compute", "database", "monitoring", "security", "other"]
PRIOS = ["P1", "P2", "P3", "P4"]
SYSTEM_LONG = (
    "You are an IT support triage assistant. Read the ticket and reply with ONLY a JSON object "
    "with keys category, priority, summary. category is one of: network, identity_access, storage, "
    "compute, database, monitoring, security, other. priority is one of P1 (outage), P2 (major "
    "degradation), P3 (minor or workaround exists), P4 (low urgency or request). "
    "summary is at most 40 words."
)
SYSTEM_SHORT = "Classify and summarize the ticket as JSON."  # the Day 3 adapter was trained with this


def parse(text):
    """Return (strict_ok, lenient_obj_or_None)."""
    t = text.strip()
    try:
        return True, json.loads(t)
    except Exception:
        pass
    m = re.search(r"\{.*?\}", t, flags=re.S)
    if m:
        try:
            return False, json.loads(m.group(0))
        except Exception:
            pass
    return False, None


def schema_ok(o):
    return (isinstance(o, dict) and o.get("category") in CATS and o.get("priority") in PRIOS
            and isinstance(o.get("summary"), str) and o["summary"].strip() != "")


def toks(s):
    return re.findall(r"[a-z0-9]+", s.lower())


def rouge_l_f1(pred, ref):
    a, b = toks(pred), toks(ref)
    if not a or not b:
        return 0.0
    dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a)):
        for j in range(len(b)):
            dp[i + 1][j + 1] = dp[i][j] + 1 if a[i] == b[j] else max(dp[i][j + 1], dp[i + 1][j])
    l = dp[-1][-1]
    if l == 0:
        return 0.0
    p, r = l / len(a), l / len(b)
    return 2 * p * r / (p + r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--adapter", default=None, help="path to a LoRA adapter dir (omit for the base model)")
    ap.add_argument("--mode", choices=["plain", "fewshot"], default="plain")
    ap.add_argument("--system", choices=["long", "short"], default="long")
    ap.add_argument("--eval-file", default="data/tickets_eval.jsonl")
    ap.add_argument("--train-file", default="data/tickets_train.jsonl", help="source of the few-shot examples")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--max-new-tokens", type=int, default=90)
    ap.add_argument("--base", default="Qwen/Qwen2.5-0.5B-Instruct")
    ap.add_argument("--experiment", default="day4-eval")
    ap.add_argument("--tracking-uri", default="sqlite:///mlflow.db")
    a = ap.parse_args()

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from sklearn.metrics import f1_score

    system = SYSTEM_LONG if a.system == "long" else SYSTEM_SHORT
    rows = [json.loads(l) for l in open(a.eval_file)]
    if a.limit:
        rows = rows[:a.limit]

    shots = []
    if a.mode == "fewshot":
        seen = set()
        for l in open(a.train_file):
            m = json.loads(l)["messages"]
            gold = json.loads(m[2]["content"])
            if gold["category"] in ("network", "identity_access", "database", "security", "other") and gold["category"] not in seen:
                seen.add(gold["category"])
                shots += [{"role": "user", "content": m[1]["content"]}, {"role": "assistant", "content": m[2]["content"]}]
            if len(seen) == 5:
                break

    tok = AutoTokenizer.from_pretrained(a.base, padding_side="left")
    _dtype = torch.bfloat16 if _PRECISION == "bf16" else torch.float32
    _dm = None if _DEVICE_MAP == "cpu" else _DEVICE_MAP   # leave CPU unconstrained; else place on GPU
    model = AutoModelForCausalLM.from_pretrained(a.base, dtype=_dtype, device_map=_dm)
    if a.adapter:
        from peft import PeftModel
        model = PeftModel.from_pretrained(model, a.adapter).merge_and_unload()
    model.eval()

    prompts = []
    for r in rows:
        msgs = [{"role": "system", "content": system}] + shots + [{"role": "user", "content": r["ticket"]}]
        prompts.append(tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False))
    order = sorted(range(len(rows)), key=lambda i: len(prompts[i]))
    outs = [None] * len(rows)
    t0 = time.time()
    for s in range(0, len(order), a.batch_size):
        idx = order[s:s + a.batch_size]
        enc = tok([prompts[i] for i in idx], return_tensors="pt", padding=True)
        if _DEVICE_MAP != "cpu":
            enc = {k: v.to(model.device) for k, v in enc.items()}
        with torch.no_grad():
            g = model.generate(**enc, max_new_tokens=a.max_new_tokens, do_sample=False, pad_token_id=tok.pad_token_id)
        for k, i in enumerate(idx):
            outs[i] = tok.decode(g[k][enc["input_ids"].shape[1]:], skip_special_tokens=True)
        print(f"  generated {min(s + a.batch_size, len(order))}/{len(order)}  ({time.time() - t0:.0f}s)", flush=True)
    gen_seconds = time.time() - t0

    preds, fails = [], []
    for r, text in zip(rows, outs):
        strict, obj = parse(text)
        sch = schema_ok(obj)
        gold = r["gold"]
        pc = obj.get("category") if sch else "invalid"
        pp = obj.get("priority") if sch else "invalid"
        summ = obj["summary"] if sch else ""
        rec = {"id": r["id"], "template_id": r["template_id"], "ticket": r["ticket"], "gold": gold, "raw": text,
               "json_strict": strict, "schema_valid": sch, "pred_category": pc, "pred_priority": pp,
               "rougeL": rouge_l_f1(summ, gold["summary"]) if sch else 0.0, "summary_words": len(summ.split()),
               "flags": r.get("flags", {})}
        rec["category_ok"] = pc == gold["category"]
        rec["priority_ok"] = pp == gold["priority"]
        kinds = []
        if not strict:
            kinds.append("not_strict_json")
        if not sch:
            kinds.append("schema_invalid")
        elif not rec["category_ok"]:
            kinds.append("wrong_category")
        if sch and not rec["priority_ok"]:
            kinds.append("wrong_priority")
        if sch and rec["summary_words"] > 40:
            kinds.append("summary_too_long")
        rec["failure_kinds"] = kinds
        preds.append(rec)
        if kinds:
            fails.append(rec)

    n = len(preds)
    avg = lambda xs: sum(xs) / len(xs)
    within1 = avg([1.0 if p["pred_priority"] in PRIOS and abs(PRIOS.index(p["pred_priority"]) - PRIOS.index(p["gold"]["priority"])) <= 1 else 0.0 for p in preds])
    metrics = {
        "n": n,
        "json_valid_strict": avg([p["json_strict"] for p in preds]),
        "schema_valid": avg([p["schema_valid"] for p in preds]),
        "category_accuracy": avg([p["category_ok"] for p in preds]),
        "category_macro_f1": f1_score([p["gold"]["category"] for p in preds], [p["pred_category"] for p in preds], labels=CATS, average="macro", zero_division=0),
        "priority_accuracy": avg([p["priority_ok"] for p in preds]),
        "priority_within_one": within1,
        "summary_rougeL": avg([p["rougeL"] for p in preds]),
        "summary_le_40_words": avg([1.0 if p["schema_valid"] and p["summary_words"] <= 40 else 0.0 for p in preds]),
        "gen_seconds": gen_seconds,
        "sec_per_ticket": gen_seconds / n,
    }
    amb = [p for p in preds if p["flags"].get("ambiguous_category")]
    if amb:
        metrics["category_accuracy_ambiguous_subset"] = avg([p["category_ok"] for p in amb])

    os.makedirs("results", exist_ok=True)
    cfg = {"name": a.name, "base": a.base, "adapter": a.adapter, "mode": a.mode, "system": a.system, "eval_file": a.eval_file}
    json.dump({"config": cfg, "metrics": metrics}, open(f"results/{a.name}.json", "w"), indent=2)
    with open(f"results/{a.name}_predictions.jsonl", "w") as f:
        for p in preds:
            f.write(json.dumps(p) + "\n")
    with open(f"results/{a.name}_failures.jsonl", "w") as f:
        for p in fails:
            f.write(json.dumps(p) + "\n")

    import mlflow
    mlflow.set_tracking_uri(a.tracking_uri)
    mlflow.set_experiment(a.experiment)
    with mlflow.start_run(run_name=a.name):
        mlflow.log_params({k: str(v) for k, v in cfg.items()})
        mlflow.log_metrics({k: float(v) for k, v in metrics.items()})
        mlflow.log_artifact(f"results/{a.name}.json")
        mlflow.log_artifact(f"results/{a.name}_failures.jsonl")

    print(f"\n== {a.name}  (n={n}, {gen_seconds:.0f}s) ==")
    for k, v in metrics.items():
        print(f"  {k:34s} {v:.3f}" if isinstance(v, float) else f"  {k:34s} {v}")
    print("EVAL_OK; unsloth actually imported:", sys.modules.get("unsloth") is not None)


if __name__ == "__main__":
    main()
