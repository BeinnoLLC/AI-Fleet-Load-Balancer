import fleet_admission

def test_soft_exclusions_cover_model_failures_and_cooldown():
    for reason in ("circuit open (recent failures)", "failing this model recently",
                   "cooling down after an upstream error"):
        assert reason.startswith(fleet_admission.SOFT_EXCLUSIONS)
    for reason in ("already failed this request", "GPU leased for a render", "serving port unreachable"):
        assert not reason.startswith(fleet_admission.SOFT_EXCLUSIONS)


# ---- a reserved host in trial is still held to the light last-resort gate
def _light_with_raider_in_trial(**kw):
    import time as _t
    import fleet_admission as fa
    now = _t.time()

    def h(name, gpu, cap, **extra):
        return {"name": name, "url": f"http://{name}:11434", "online": True, "gpu_name": gpu, "vram_total_mb": 24576, "cap": cap,
                "models": [{"name": "qwen3:0.6b", "digest": "d", "size": 1}], "model_inventory_status": "verified",
                "model_inventory_at": now, "model_inventory_source": "own_ollama", **extra}
    rows = [h("sonic", "RTX 3090", 2), h("vulcan", "RTX 3090", 2), h("raider", "RTX 4090", 3, reserved_heavy=True)]
    raider = rows[2]["url"]
    full = {rows[0]["url"]: 2, rows[1]["url"]: 2}
    args = dict(model="qwen3:0.6b", primary=rows[0]["url"], tier="light", size_gb=0.5, counts=full, loaded=set(),
                excluded={raider: "circuit half_open"}, remaining_s=20, hermes=False, k={**fa.knobs(), "light_reserved_after_s": 15.0})
    args.update(kw)
    return fa.plan(rows, **args), raider


def test_reserved_trial_host_does_not_bypass_the_light_gate():
    p, raider = _light_with_raider_in_trial(waited_s=0.0)
    assert p.report[raider]["trial"] is True
    assert raider not in [u for u, _ in p.choices]            # every normal host is full, but the gate is shut
    assert "not open yet" in p.report[raider]["reason"]
    assert raider in p.candidates                              # still a capable host: never "nobody can run it"


def test_reserved_trial_host_opens_with_the_gate_and_keeps_hermes_headroom():
    p, raider = _light_with_raider_in_trial(waited_s=16.0)     # waited past FLEET_LIGHT_RESERVED_AFTER_S
    assert dict(p.choices)[raider] == 2                         # 3 slots, 1 kept for Hermes
    assert [u for u, _ in p.choices][-1] == raider              # still the very last
    late, raider = _light_with_raider_in_trial(waited_s=0.0, remaining_s=0.5)   # caller's window ending
    assert raider in [u for u, _ in late.choices]


def test_reserved_trial_host_is_never_the_first_pick_while_a_normal_host_is_free():
    p, raider = _light_with_raider_in_trial(waited_s=60.0, counts={})
    assert raider not in [u for u, _ in p.choices]


def test_reserved_trial_host_is_taken_at_once_when_nothing_else_exists():
    import fleet_admission as fa, time as _t
    row = {"name": "raider", "url": "http://raider:11434", "online": True, "gpu_name": "RTX 4090", "vram_total_mb": 24576, "cap": 3,
           "reserved_heavy": True, "models": [{"name": "qwen3:0.6b", "digest": "d", "size": 1}], "model_inventory_status": "verified",
           "model_inventory_at": _t.time(), "model_inventory_source": "own_ollama"}
    p = fa.plan([row], model="qwen3:0.6b", primary=None, tier="light", size_gb=0.5, counts={}, loaded=set(),
                excluded={row["url"]: "circuit half_open"}, remaining_s=20, hermes=False, waited_s=0.0)
    assert [u for u, _ in p.choices] == [row["url"]]
