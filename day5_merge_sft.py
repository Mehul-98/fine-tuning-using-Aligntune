"""Fold the sft-day4 LoRA into the base weights so DPO can start from it (and use it as its frozen reference)."""
import os, sys, time
sys.modules["unsloth"] = None
sys.modules["unsloth_zoo"] = None
_DEVICE = os.environ.get("ALIGNTUNE_DEVICE", "cpu")
if _DEVICE == "cpu":
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

BASE = os.environ.get("DAY5_MERGE_BASE", "Qwen/Qwen2.5-0.5B-Instruct")
ADAPTER = os.environ.get("DAY5_MERGE_ADAPTER", "out/sft-day4/adapter")
OUT = os.environ.get("DAY5_MERGE_OUT", "out/sft-day4-merged")
_DTYPE = torch.bfloat16 if _DEVICE == "gpu" else torch.float32
_DEVICE_MAP = os.environ.get("DEVICE_MAP", "cpu" if _DEVICE == "cpu" else "auto")
t0 = time.time()
tok = AutoTokenizer.from_pretrained(BASE)
model = AutoModelForCausalLM.from_pretrained(BASE, torch_dtype=_DTYPE, device_map=_DEVICE_MAP)
model = PeftModel.from_pretrained(model, ADAPTER).merge_and_unload()
model.save_pretrained(OUT, safe_serialization=True)
tok.save_pretrained(OUT)
print(f"MERGE_OK device={_DEVICE} -> {OUT} in {time.time() - t0:.0f}s; unsloth actually imported:", sys.modules.get("unsloth") is not None)
