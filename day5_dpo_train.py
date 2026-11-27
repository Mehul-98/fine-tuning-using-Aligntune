import os, sys, time, resource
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
os.environ.setdefault("MLFLOW_TRACKING_URI", "sqlite:///mlflow.db")
os.environ.setdefault("MLFLOW_EXPERIMENT_NAME", "day5-dpo")

import trl
from aligntune.core.backend_factory import create_rl_trainer

# CPU-only monkey-patch. AlignTune 0.1.35's DPO path never sets use_cpu, and TRL 1.7.1 defaults
# bf16=True which raises on a CPU box. On a GPU node, TRL's native defaults are correct and
# bf16=True is what we want on the A10G.
if _DEVICE == "cpu":
    _DPOConfig = trl.DPOConfig

    class CpuDPOConfig(_DPOConfig):
        def __post_init__(self):
            self.use_cpu = True
            self.bf16 = False
            self.fp16 = False
            super().__post_init__()

    trl.DPOConfig = CpuDPOConfig

BETA = float(os.environ.get("DAY5_BETA", "0.1"))
LR = float(os.environ.get("DAY5_LR", "3e-5"))
EPOCHS = int(os.environ.get("DAY5_EPOCHS", "2"))
MAX_STEPS = int(os.environ.get("DAY5_MAX_STEPS", "-1"))
OUT = os.environ.get("DAY5_OUT", "out/dpo-day5")
SFT_W = float(os.environ.get("DAY5_SFT_WEIGHT", "1.0"))  # >0 adds a gold-answer NLL term to the DPO loss
LOSS = dict(loss_type=["sigmoid", "sft"], loss_weights=[1.0, SFT_W]) if SFT_W > 0 else {}
t0 = time.time()
trainer = create_rl_trainer(
    model_name="out/sft-day4-merged",
    dataset_name="data/dpo_pairs.jsonl",
    algorithm="dpo",
    backend="trl",
    output_dir=OUT,
    num_epochs=EPOCHS,
    max_steps=MAX_STEPS,
    batch_size=4,
    gradient_accumulation_steps=2,
    learning_rate=LR,
    beta=BETA,
    max_seq_length=512,
    max_prompt_length=384,
    attn_implementation="sdpa",
    precision=_PRECISION,
    device_map=_DEVICE_MAP,
    use_peft=True, lora_r=16, lora_alpha=32,
    lora_target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    loggers=["mlflow"],
    report_to=["mlflow"],
    run_name=os.environ.get("DAY5_RUN", "dpo-day5"),
    logging_steps=1,
    save_steps=100000,
    seed=42,
    **LOSS,
)
trainer.train()
trainer.save_model(f"{OUT}/adapter")
peak_gb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 ** 3 if sys.platform == "darwin" else 1024 ** 2)
print(f"DPO_OK device={_DEVICE} precision={_PRECISION} beta={BETA} lr={LR} epochs={EPOCHS} sft_weight={SFT_W} wall seconds: {time.time() - t0:.0f}; peak RSS {peak_gb:.1f} GB; unsloth actually imported:", sys.modules.get("unsloth") is not None)
