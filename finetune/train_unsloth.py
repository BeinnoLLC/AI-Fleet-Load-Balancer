#!/usr/bin/env python3
"""LoRA fine-tune Qwen3-4B (4-bit) on the fleet-helper set with Unsloth, then export a merged Q4_K_M GGUF.

Run on the GPU host inside its own venv (never system-wide):  python train_unsloth.py --data DIR --out DIR [--steps N]
Records loss per logging step and the VRAM peak to DIR/train_report.json.  Needs: unsloth, trl, datasets, torch (CUDA).
"""
import argparse
import json
import time
from pathlib import Path

BASE = "unsloth/Qwen3-4B-unsloth-bnb-4bit"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="dir with train.jsonl")
    ap.add_argument("--out", required=True)
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--steps", type=int, default=0, help="0 = epochs instead")
    ap.add_argument("--epochs", type=float, default=3)
    ap.add_argument("--max-seq", type=int, default=1024)
    ap.add_argument("--rank", type=int, default=16)
    a = ap.parse_args()
    import torch
    from datasets import load_dataset
    from trl import SFTConfig, SFTTrainer
    from unsloth import FastLanguageModel
    from unsloth.chat_templates import get_chat_template

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    model, tok = FastLanguageModel.from_pretrained(a.base, max_seq_length=a.max_seq, load_in_4bit=True)
    tok = get_chat_template(tok, chat_template="qwen3")
    model = FastLanguageModel.get_peft_model(model, r=a.rank, lora_alpha=a.rank * 2, lora_dropout=0, use_gradient_checkpointing="unsloth",
                                             target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"])
    ds = load_dataset("json", data_files=str(Path(a.data) / "train.jsonl"), split="train")
    ds = ds.map(lambda r: {"text": tok.apply_chat_template(r["messages"], tokenize=False, enable_thinking=False)})
    cfg = SFTConfig(output_dir=str(out / "ckpt"), dataset_text_field="text", max_seq_length=a.max_seq, per_device_train_batch_size=4,
                    gradient_accumulation_steps=4, learning_rate=2e-4, lr_scheduler_type="cosine", warmup_steps=5, logging_steps=1,
                    num_train_epochs=a.epochs if not a.steps else 1, max_steps=a.steps or -1, seed=3407, report_to="none", bf16=True)
    torch.cuda.reset_peak_memory_stats()
    t0 = time.time()
    tr = SFTTrainer(model=model, tokenizer=tok, train_dataset=ds, args=cfg)
    res = tr.train()
    secs = time.time() - t0
    log = [{"step": r["step"], "loss": r["loss"]} for r in tr.state.log_history if "loss" in r]
    rep = {"seconds": round(secs), "vram_peak_gib": round(torch.cuda.max_memory_allocated() / 2**30, 2), "train_loss": res.training_loss,
           "first_loss": log[0]["loss"] if log else None, "last_loss": log[-1]["loss"] if log else None, "loss_curve": log, "examples": len(ds)}
    (out / "train_report.json").write_text(json.dumps(rep, indent=1))
    model.save_pretrained_gguf(str(out / "gguf"), tok, quantization_method="q4_k_m")
    print(json.dumps({k: v for k, v in rep.items() if k != "loss_curve"}))


if __name__ == "__main__":
    main()
