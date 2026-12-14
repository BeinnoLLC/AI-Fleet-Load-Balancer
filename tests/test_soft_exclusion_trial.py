import fleet_admission

def test_soft_exclusions_cover_model_failures_and_cooldown():
    for reason in ("circuit open (recent failures)", "failing this model recently",
                   "cooling down after an upstream error"):
        assert reason.startswith(fleet_admission.SOFT_EXCLUSIONS)
    for reason in ("already failed this request", "GPU leased for a render", "serving port unreachable"):
        assert not reason.startswith(fleet_admission.SOFT_EXCLUSIONS)
