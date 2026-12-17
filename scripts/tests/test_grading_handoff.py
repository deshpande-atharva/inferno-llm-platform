import pytest
from _load import load

gh = load("grading_handoff")

# The original measure_throughput.py printout (AWS rehearsal b-measure.txt shape, bare host).
SAMPLE = """Target: http://my-alb.example  slots: 4  max_tokens: 200

Warming up (first request may include model page-in)...
Phase 1 - one request at a time:
  requests ok / failed      : 3 / 0
  output tokens (median)    : 200
  TTFT ms (median)          : 128
  tokens/s per request (med): 12.9
  seconds per request (med) : 15.6

Phase 2 - 4 requests at once (all slots busy):
  requests ok / failed      : 4 / 0
  output tokens (median)    : 200
  TTFT ms (median)          : 281
  tokens/s per request (med): 8.1
  seconds per request (med) : 25.1

Aggregate tokens/s at full load : 31.8
Single-slot tokens/s            : 12.9
Scaling efficiency              : 61% of perfect (4 slots x single)

Little's Law with YOUR numbers (seconds per request at full load = 25.1s):
  max sustainable arrival rate with 4 slots: 0.16 requests/s
"""


def test_parse_and_little_law():
    m = gh.parse_measure(SAMPLE)
    assert m.target == "http://my-alb.example" and m.slots == 4
    assert (m.single_s, m.full_s, m.full_ttft_ms, m.aggregate_tps) == (15.6, 25.1, 281.0, 31.8)
    assert m.max_rate == pytest.approx(4 / 25.1)
    assert gh.check_measure(m, "my-alb.example") == []


def test_target_must_be_the_bare_alb():
    m = gh.parse_measure(SAMPLE)
    assert any("must be the bare ALB" in p for p in gh.check_measure(m, "other-alb.example"))
    grader = gh.parse_measure(SAMPLE.replace("http://my-alb.example", "http://my-alb.example/g/tok"))
    assert any("must be the bare ALB" in p for p in gh.check_measure(grader, "my-alb.example"))
    local = gh.parse_measure(SAMPLE.replace("http://my-alb.example", "http://localhost:8000"))
    assert gh.check_measure(local, "my-alb.example")  # ALB_DNS not picked up -> default target


def test_failed_requests_fail_the_handoff():
    partial = gh.parse_measure(SAMPLE.replace("4 / 0", "3 / 1"))
    assert any("failed requests" in p for p in gh.check_measure(partial, "my-alb.example"))
    with pytest.raises(gh.HandoffError, match="every request"):
        gh.parse_measure("Target: http://x  slots: 4  max_tokens: 200\n"
                         "Phase 1 - one request at a time: all 3 requests failed: [401, 401, 401]\n")
    with pytest.raises(gh.HandoffError, match="Phase 2"):
        gh.parse_measure(SAMPLE.split("Phase 2")[0])


def test_specs_are_about_3_5x_and_0_35x_of_capacity():
    m = gh.parse_measure(SAMPLE)
    assert (gh.COLLAPSE_X, gh.CONTAINMENT_X) == (3.5, 0.35)
    c = gh.spec("collapse", m.max_rate, gh.COLLAPSE_X, 60, m.full_s)
    k = gh.spec("containment", m.max_rate, gh.CONTAINMENT_X, 240, m.full_s)
    assert c.arrivals == 33 and c.times_capacity == pytest.approx(3.5, abs=0.1)
    assert k.arrivals == 13 and k.times_capacity == pytest.approx(0.35, abs=0.03)
    assert k.slots_needed < 2  # well under 4 slots: containment stays all 2xx
    orig = gh.original_spec("collapse", 30, 60, m.max_rate, m.full_s)
    assert orig.times_capacity == pytest.approx(3.1, abs=0.1)


def test_submission_text_has_six_items_and_the_design_notes():
    m = gh.parse_measure(SAMPLE)
    specs = [gh.spec("collapse", m.max_rate, 3.5, 60, m.full_s),
             gh.spec("containment", m.max_rate, 0.35, 240, m.full_s),
             gh.original_spec("collapse", 30, 60, m.max_rate, m.full_s),
             gh.original_spec("containment", 12, 240, m.max_rate, m.full_s)]
    text = gh.submission_text("my-alb.example", m, *specs, "2026-12-18 14:00 UTC")
    for n in range(1, 7):
        assert "\n{}. ".format(n) in text
    assert "export ALB_DNS=my-alb.example" in text
    assert "CPU pool" in text and "4 slots" in text and "g4dn.xlarge" in text and "Smart" in text
    assert "429 + Retry-After by design" in text
    assert "Authorization: Bearer <grader API key, sent separately>" in text and "401" in text
    assert "$processEnvironment.API_KEY" in text
    assert "anonymous" not in text.lower() and "no credential" not in text.lower()
    assert "0.159 requests/s" in text
    assert text.isascii()


def test_main_from_a_saved_measure_writes_a_private_file(tmp_path, capsys):
    measure = tmp_path / "m.txt"
    measure.write_text(SAMPLE)
    out = tmp_path / "sub.txt"
    assert gh.main(["--alb-dns", "my-alb.example", "--measure-file", str(measure), "--out", str(out)]) == 0
    assert (out.stat().st_mode & 0o777) == 0o600
    assert "Target: http://my-alb.example" in out.read_text()
    assert gh.main(["--alb-dns", "wrong.example", "--measure-file", str(measure), "--out", str(out)]) == 1
    assert "must be the bare ALB" in capsys.readouterr().err
    assert gh.main(["--alb-dns", "x.example/g/tok", "--measure-file", str(measure), "--out", str(out)]) == 1


def test_run_measure_uses_alb_dns_and_passes_the_key_only_by_env(monkeypatch):
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, SAMPLE, ""

    def fake_run(cmd, env, **kw):
        seen.update(cmd=cmd, env=env)
        return Done()

    monkeypatch.setenv("API_KEY", "other")
    monkeypatch.setattr(gh.subprocess, "run", fake_run)
    assert gh.run_measure("my-alb.example", "inf_secret") == SAMPLE
    assert seen["env"]["ALB_DNS"] == "my-alb.example" and "API_KEY" not in seen["env"]
    assert seen["env"]["INFERNO_GRADER_KEY"] == "inf_secret"
    assert not any("inf_secret" in str(a) for a in seen["cmd"])  # never on argv (ps)
    assert "--url" not in seen["cmd"] and seen["cmd"][-2:] == ["--slots", "4"]
    assert str(seen["cmd"][3]).endswith("course-originals/scripts/measure_throughput.py")


def test_boot_adds_only_the_header_to_the_original_script(tmp_path, monkeypatch):
    """BOOT runs a script unmodified; its httpx.AsyncClient gets the Authorization header."""
    import subprocess
    import sys

    probe = tmp_path / "probe.py"
    probe.write_text("import httpx, sys\nc = httpx.AsyncClient(timeout=1)\n"
                     "print(c.headers.get('authorization'), sys.argv[1:])\n")
    env = {"INFERNO_GRADER_KEY": "inf_k", "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "-c", gh.BOOT, str(probe), "--slots", "4"], env=env,
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == "Bearer inf_k ['--slots', '4']"


def test_key_file_must_be_private(tmp_path, monkeypatch):
    key = tmp_path / "k"
    key.write_text("inf_abc\n")
    key.chmod(0o600)
    assert gh.read_key(str(key)) == "inf_abc"
    key.chmod(0o644)
    with pytest.raises(gh.HandoffError, match="chmod 600"):
        gh.read_key(str(key))
    monkeypatch.delenv("API_KEY", raising=False)
    with pytest.raises(gh.HandoffError, match="no grader key"):
        gh.read_key(None)
