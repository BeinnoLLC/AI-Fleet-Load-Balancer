# medianet-fleet-helper (fine-tune demo)

Small LoRA fine-tune of Qwen3-4B on our own notes, to show a visible before/after on the Medianet fleet. Only scripts live in git.
Weights and the generated dataset (it contains internal addresses from the notes) stay under `~/workspace/medianet/finetune/`.

1. `python3 finetune/build_dataset.py --src ~/workspace/medianet/knowledge --out ~/workspace/medianet/finetune/data`  (secret filter, 30 held-out questions)
2. On the GPU host, in its own venv: `python train_unsloth.py --data DATA --out OUT` (4-bit LoRA, merged Q4_K_M GGUF in `OUT/gguf/`)
3. `ollama create medianet-fleet-helper:4b -f finetune/Modelfile` next to the GGUF
4. `python3 finetune/eval.py --data DATA --ollama URL --base qwen3:4b --tuned medianet-fleet-helper:4b --out eval.md`

Medianet deploy (after merge): copy the GGUF + Modelfile into the NAS model store (`/mnt/ai-models`, the PCs' Z:) and `ollama create` against that store so the
PCs' own `/api/tags` lists it; check it on `/gpu/devices` and run a PC device test. Size must stay under 5 GB. `fleet/models.txt` lists the tag; a registry
pull of it fails by design (the sync logs it and moves on).
