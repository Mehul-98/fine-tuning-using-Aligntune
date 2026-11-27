import os, sys, time
sys.modules["unsloth"] = None
sys.modules["unsloth_zoo"] = None
os.environ.setdefault("PURE_TRL_MODE", "1")
os.environ.setdefault("TRL_ONLY_MODE", "1")
os.environ.setdefault("DISABLE_UNSLOTH_FOR_TRL", "1")
# Device gate: default CPU so laptop rehearsals keep working. Set ALIGNTUNE_DEVICE=gpu in the
# training pod to use the A10G (this flips DEVICE_MAP=auto and PRECISION=bf16 defaults below).
_DEVICE = os.environ.get("ALIGNTUNE_DEVICE", "cpu")
if _DEVICE == "cpu":
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
_DEVICE_MAP = os.environ.get("DEVICE_MAP", "cpu" if _DEVICE == "cpu" else "auto")
_PRECISION = os.environ.get("PRECISION", "fp32" if _DEVICE == "cpu" else "bf16")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("MLFLOW_TRACKING_URI", "sqlite:///mlflow.db")
os.environ.setdefault("MLFLOW_EXPERIMENT_NAME", "day4-sft")

from aligntune.core.backend_factory import create_sft_trainer

EPOCHS = int(os.environ.get("DAY4_EPOCHS", "2"))
OUT = os.environ.get("DAY4_OUT", "out/sft-day4")
t0 = time.time()
trainer = create_sft_trainer(
    model_name="Qwen/Qwen2.5-0.5B-Instruct",
    dataset_name="data/tickets_train.jsonl",
    backend="trl",
    output_dir=OUT,
    num_epochs=EPOCHS,
    batch_size=4,
    learning_rate=2e-4,
    max_seq_length=384,
    attn_implementation="sdpa",
    precision=_PRECISION,
    device_map=_DEVICE_MAP,
    use_peft=True, lora_r=16, lora_alpha=32,
    lora_target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    loggers=["mlflow"],
    logging_steps=10,
)
trainer.train()
trainer.save_model(f"{OUT}/adapter")
print(f"SFT_OK device={_DEVICE} precision={_PRECISION} train+save wall seconds: {time.time() - t0:.0f}; unsloth actually imported:", sys.modules.get("unsloth") is not None)
