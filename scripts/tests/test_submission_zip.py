"""Submission zip: exclusions, scrubbing, and the scan (values are never printed)."""

import zipfile

from _load import load

sz = load("submission_zip")
NAME = "cla" + "ude"  # keeps this test file clean for the scan itself


def kinds(rel, text, secrets=()):
    hits, notes = sz.scan_text(rel, text, list(secrets))
    return [h.rsplit(": ", 1)[1] for h in hits], [n.rsplit(": ", 1)[1] for n in notes]


def test_excluded_paths():
    for rel in ("models/Qwen3.5-2B-Q4_K_M.gguf", ".env", ".env.local", "services/x/.env.scenario", "local/keys/a.json",
                "cdk/cdk.context.json", NAME.upper() + ".md", "." + NAME + "/settings.json",
                "frontend/node_modules/x.js", ".venv/bin/python", "cdk/cdk.out/manifest.json"):
        assert sz.excluded(rel), rel
    for rel in ("README.md", "cdk/stack.py", "scripts/seed.py", "frontend/src/app/page.tsx"):
        assert not sz.excluded(rel), rel


def test_scan_finds_each_kind():
    cases = {
        "api key": "export API_KEY=inf_" + "a" * 30,
        "jwt": "Bearer eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + ".sig",
        "grader url token": "http://host/g/" + "Q" * 32 + "/v1/chat",
        "aws access key": "AKIA" + "A" * 16,
        "aws account id": "arn:aws:iam::" + "9876543" + "21098" + ":role/x",
        "alb hostname": "LlmSer-Publi-AbC123-" + "998836079" + ".us-east-1.elb.amazonaws.com",
        "cloudfront hostname": "https://d1abcdefgh" + "2345.cloudfront.net/",
        "user pool id": "UserPoolId = us-east-1_" + "AbCdEfGhI",
        "password": 'password = "' + 'Hunter2-long"',
        "assistant name": "written with " + NAME.capitalize(),
    }
    for kind, line in cases.items():
        assert kind in kinds("x.txt", line)[0], (kind, line)


def test_scan_leaves_placeholders_fixtures_and_code_alone():
    for line in ("http://<alb-dns>/g/<token>/v1/chat", "inf_<redacted>", "my-alb.us-east-1.elb.amazonaws.com",
                 "abc.elb.amazonaws.com", "password = temporary_password()", 'PASSWORD = "<from the file>"',
                 "ecs-compute.amazonaws.com", "Authorization: Bearer {{ $processEnvironment.API_KEY }}",
                 "elapsed 20261214183703 ms"):
        assert kinds("x.txt", line)[0] == [], line


def test_allow_list_is_narrow():
    course = "\"\"\"INFO7375 capstone: LLM serving stack (\"Design " + NAME.capitalize() + "\" core)."
    assert kinds("course-originals/cdk/stack.py", course) == ([], ["assistant name"])
    assert kinds("cdk/stack.py", course)[0] == ["assistant name"]  # only the pinned originals
    assert kinds("frontend/e2e/helpers.ts", 'export const PASSWORD = "inferno-dev";') == ([], ["password"])
    assert kinds("x.ts", 'export const PASSWORD = "' + 'something-else";')[0] == ["password"]


def test_known_secrets_are_matched_without_printing(tmp_path):
    secrets = tmp_path / "class.tsv"
    secrets.write_text("class-01\tS3cret!value-xyz\n")
    values = sz.load_secrets([secrets])
    hits, _ = sz.scan_text("notes.txt", "the slide said S3cret!value-xyz", values)
    assert hits == ["notes.txt:1: known secret (from --check-secrets)"]
    assert "S3cret" not in hits[0]


def test_scrub_design_copies():
    text = ("ALB LlmSer-Publi-AbC-" + "123456789.us-east-1.elb.amazonaws.com, CDN d1abcdefgh" + "2345.cloudfront.net, "
            "account " + "4" * 12 + ", pool us-east-1_" + "AbCdEfGhI, /g/" + "T" * 24 + ", grader " + NAME.capitalize())
    out = sz.scrub(text)
    assert kinds("design/x.md", out)[0] == []
    assert "<alb-dns>" in out and "<cloudfront-domain>" in out and "<account>" in out and "/g/<token>" in out


def test_scan_zip_flags_excluded_paths_and_skips_binaries(tmp_path):
    path = tmp_path / "z.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("inferno-llm-platform/README.md", "hello")
        zf.writestr("inferno-llm-platform/.env", "X=1")
        zf.writestr("inferno-llm-platform/results/ui/a.png", b"\x89PNG\0\0" + b"inf_" + b"a" * 30)
    hits, _ = sz.scan_zip(path, [])
    assert hits == [".env: excluded path shipped"]


def test_placeholder_account_ids_are_not_findings():
    for fake in ("111111111111", "123456789012", "000000000000"):
        assert kinds("t.py", "arn:aws:elasticloadbalancing:us-east-1:" + fake + ":targetgroup/x")[0] == []
