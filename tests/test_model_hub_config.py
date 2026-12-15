import os, sys, textwrap
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fleet"))
import model_hub as m
yaml = pytest.importorskip("yaml")


def write(tmp, body):
    p = tmp / "hub.yaml"; p.write_text(textwrap.dedent(body)); return p


def test_example_config_loads_and_sonic_without_path_is_skipped():
    c = m.load_config(Path(__file__).resolve().parent.parent / "fleet" / "model-hub" / "hub.example.yaml")
    assert c["hosts"]["raider"]["spec"].endswith(":/media/hazemhagrass/New Volume/llm-models")
    assert c["hosts"]["sonic"]["spec"].endswith(":/var/lib/ollama/models")     # falls back to defaults.models_path
    assert "hf.co/unsloth/gpt-oss-20b-GGUF:UD-Q4_K_XL" in c["models"]


def test_delete_true_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        m.load_config(write(tmp_path, "defaults: {delete: true}\n"))


def test_host_without_ssh_is_skipped(tmp_path):
    c = m.load_config(write(tmp_path, "defaults: {models_path: /x}\nhosts: {a: {vram_gb: 8}}\n"))
    assert c["hosts"]["a"] is None
