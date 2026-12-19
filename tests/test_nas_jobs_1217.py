import time

import pytest

import fleet_nas_jobs as nas


def test_state_machine_valid_invalid_and_persistence(tmp_path):
    jobs = nas.Jobs(tmp_path / "jobs.db")
    j = jobs.create("push", "host", ["m"])
    jobs.transition(j["id"], "running", 12)
    jobs.transition(j["id"], "done", result={"ok": True})
    assert jobs.get(j["id"])["progress"] == 100
    with pytest.raises(ValueError, match="invalid transition"):
        jobs.transition(j["id"], "running")
    assert len(nas.Jobs(tmp_path / "jobs.db").list()) == 1


def test_background_runner_failure(tmp_path):
    def runner(job, progress):
        progress(30)
        raise RuntimeError("safe failure")
    jobs = nas.Jobs(tmp_path / "jobs.db", runner=runner)
    j = jobs.create("update")
    for _ in range(100):
        if jobs.get(j["id"])["state"] == "failed":
            break
        time.sleep(.01)
    out = jobs.get(j["id"])
    assert out["state"] == "failed" and "safe failure" in out["error"]


def test_errors_and_events_scrub_credentials(tmp_path):
    class Events:
        def __init__(self):
            self.rows = []

        def log(self, *args, **kwargs):
            self.rows.append(kwargs["why"])

    events = Events()
    jobs = nas.Jobs(tmp_path / "jobs.db", events=events)
    job = jobs.create("push")
    jobs.transition(job["id"], "running")
    secret = "https://alice:hunter2@example.test password=hunter2 token=abc123"
    jobs.transition(job["id"], "failed", error=secret, result={"failed": secret})
    rendered = str(jobs.get(job["id"])) + str(events.rows)
    assert "hunter2" not in rendered and "abc123" not in rendered
    assert "[hidden]" in rendered


def test_target_validation_rejects_medianet_pcs_as_nas_targets():
    known = {"raider": {"kind": "host"}, "medianet4": {"kind": "medianet_pc", "via_controller": True},
             "medianet5": {"kind": "medianet_pc", "via_controller": False}}
    assert nas.validate_target("raider", known)["kind"] == "host"
    with pytest.raises(ValueError, match="unknown"):
        nas.validate_target("other", known)
    with pytest.raises(ValueError, match="forbidden"):
        nas.validate_target("192.168.1.211", known)
    with pytest.raises(ValueError, match="forbidden"):
        nas.validate_target("10.0.0.8", {"10.0.0.8": {"kind": "host"}})
    with pytest.raises(ValueError, match="shared model profiles"):
        nas.validate_target("medianet4", known)
    with pytest.raises(ValueError, match="shared model profiles"):
        nas.validate_target("medianet5", known)


def test_copy_plan_space_digest_and_no_delete():
    plan = [{"missing": [("sha256:a", 100)], "digest_mismatch": False}]
    assert nas.validate_copy_plan(plan, 105) == 100
    with pytest.raises(ValueError, match="space"):
        nas.validate_copy_plan(plan, 104)
    with pytest.raises(ValueError, match="cannot determine free space on target; refusing copy"):
        nas.validate_copy_plan(plan, None)
    with pytest.raises(ValueError, match="digest mismatch"):
        nas.validate_copy_plan([{"missing": [], "digest_mismatch": True}], 1000)
    assert "delete" not in nas.validate_copy_plan.__doc__.lower().replace("never performs a delete", "")


@pytest.mark.parametrize("ref", ["qwen3:8b", "registry.example/team/model:Q4_K_M", "hf.co/unsloth/X-GGUF:UD-Q4_K_XL"])
def test_strict_model_ref_accepts_expected_refs(ref):
    assert nas.validate_model_ref(ref) == ref


@pytest.mark.parametrize("ref", ["", "-bad", "model;touch", "model name", "../model", "model:tag/extra", "x\n--flag"])
def test_strict_model_ref_rejects_metacharacters(ref):
    with pytest.raises(ValueError, match="invalid model reference"):
        nas.validate_model_ref(ref)


def test_append_log_scrubs_and_job_view_reports_progress(tmp_path):
    jobs = nas.Jobs(tmp_path / "jobs.db")
    j = jobs.create("push", "raider", ["qwen3:8b"])
    jobs.append_log(j["id"], "starting token=abc123 password=hunter2")
    jobs.append_log(j["id"], "still queued")
    got = jobs.get(j["id"])
    assert got["state"] == "queued"
    assert got["progress_reported"] is False
    assert got["elapsed_s"] >= 0
    assert len(got["log_tail"]) == 2
    assert "abc123" not in str(got["log_tail"])
    assert "hunter2" not in str(got["log_tail"])
    assert "[hidden]" in str(got["log_tail"])
    # get_logs returns scrubbed lines in order
    logs = jobs.get_logs(j["id"], limit=50)
    assert [x["line"] for x in logs][0].startswith("starting")
    assert "abc123" not in str(logs)

    jobs.transition(j["id"], "running", 0)
    running = jobs.get(j["id"])
    assert running["progress_reported"] is False  # running but no real progress reported
    jobs.progress(j["id"], 12.5)
    mid = jobs.get(j["id"])
    assert mid["progress_reported"] is True
    assert mid["progress"] == 12.5
    jobs.transition(j["id"], "done", result={"ok": True})
    done = jobs.get(j["id"])
    assert done["progress_reported"] is True
    assert done["progress"] == 100.0
    assert done["elapsed_s"] >= 0
    # list() includes log_tail (last 10) and fields
    listed = jobs.list()[0]
    assert listed["id"] == j["id"]
    assert "log_tail" in listed and len(listed["log_tail"]) <= 10
    assert listed["progress_reported"] is True


def test_append_log_removes_ollama_terminal_redraw_noise(tmp_path):
    jobs = nas.Jobs(tmp_path / "jobs.db")
    j = jobs.create("update")
    jobs.append_log(
        j["id"],
        "\x1b[?2026h\x1b[?25lpulling 3d0b7905: 46% \x1b[K\r\x1b[1Gpulling manifest \x1b[K\x1b[?25h",
    )
    line = jobs.get_logs(j["id"], limit=1)[0]["line"]
    assert "\x1b" not in line and "\r" not in line
    assert "pulling 3d0b7905: 46%" in line
    assert "pulling manifest" in line


def test_interrupted_and_duplicate_jobs_are_terminalized(tmp_path):
    jobs = nas.Jobs(tmp_path / "jobs.db")
    first = jobs.create("update")
    with pytest.raises(nas.ActiveJobExists) as exc:
        jobs.create_unique("update")
    assert exc.value.job["id"] == first["id"]
    changed = jobs.fail_interrupted("service restart")
    assert changed == [first["id"]]
    got = jobs.get(first["id"])
    assert got["state"] == "failed"
    assert "service restart" in got["error"]
    assert any("service restart" in row["line"] for row in got["log_tail"])
    second = jobs.create_unique("update")
    assert second["state"] == "queued"
