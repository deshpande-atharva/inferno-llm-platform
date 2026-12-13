"""scripts/check_frontend_build.py on small fake frontend trees."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_frontend_build as cfb  # noqa: E402


def tree(tmp_path: Path, page: str = "<h1>Inferno</h1>", src: str = "export const name = 'Inferno';",
         fonts: bool = True, config: dict | None = None) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.tsx").write_text(src)
    out = tmp_path / "out"
    (out / "_next" / "media").mkdir(parents=True)
    (out / "index.html").write_text(page)
    if fonts:
        (out / "_next" / "media" / "f.woff2").write_bytes(b"\x00font")
    cfg = config if config is not None else {k: "" for k in cfb.CONFIG_KEYS}
    (out / "config.json").write_text(json.dumps(cfg))
    return tmp_path


def test_clean_tree_passes(tmp_path):
    assert cfb.check(tree(tmp_path)) == []


def test_brand_and_fonts_and_config(tmp_path):
    root = tree(tmp_path, page='<link href="https://fonts.googleapis.com/css2?x">',
                src="const t = 'Ask " + "Cla" + "ude" + "';", fonts=False, config={"clientId": "x"})
    problems = " | ".join(cfb.check(root))
    assert "forbidden brand" in problems and "Google Fonts" in problems
    assert "no .woff2" in problems and "missing keys" in problems


def test_missing_build(tmp_path):
    (tmp_path / "src").mkdir()
    assert any("missing" in p for p in cfb.check(tmp_path))


def test_js_budget_counts_module_scripts_only(tmp_path):
    import os

    root = tmp_path
    (root / "src").mkdir()
    out = root / "out"
    (out / "chat").mkdir(parents=True)
    (out / "_next").mkdir()
    (out / "fonts.woff2").write_bytes(b"x")
    (out / "config.json").write_text(json.dumps({k: "" for k in cfb.CONFIG_KEYS}))
    big = os.urandom(150 * 1024)  # incompressible
    (out / "_next" / "app.js").write_bytes(big)
    (out / "_next" / "legacy.js").write_bytes(big)
    (out / "chat" / "index.html").write_text(
        '<script src="/_next/app.js" async=""></script><script src="/_next/legacy.js" noModule=""></script>'
    )
    assert 145 < cfb.page_js_gz_kb(out, "chat") < 160
    assert cfb.check(root) == []
    (out / "_next" / "app2.js").write_bytes(os.urandom(80 * 1024))
    page = '<script src="/_next/app.js"></script><script src="/_next/app2.js"></script>'
    (out / "chat" / "index.html").write_text(page)
    assert any("budget 200 KB" in p for p in cfb.check(root))
