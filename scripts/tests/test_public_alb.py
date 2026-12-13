"""Phase 5: the local public entry point routes like CloudFront will on AWS.

/v1 (the Artillery contract) and the gateway's own paths go to the gateway,
/idp to the dev issuer, everything else to the static UI.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / "local/alb/public.conf.template").read_text()
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def _gateway_regex() -> re.Pattern[str]:
    m = re.search(r"location ~ (\S+) \{\s*proxy_pass \$alb_upstream;", TEMPLATE)
    assert m, "gateway location block not found"
    return re.compile(m.group(1))


def test_gateway_paths_route_to_gateway():
    rx = _gateway_regex()
    for path in ["/v1/chat", "/v1/conversations/abc/messages", "/v1/admin/stats", "/debug/slots",
                 "/health", "/docs", "/openapi.json"]:
        assert rx.search(path), path


def test_ui_paths_do_not_route_to_gateway():
    rx = _gateway_regex()
    for path in ["/", "/chat/", "/login/", "/admin/", "/settings/", "/config.json",
                 "/_next/static/x.js", "/healthz", "/v1x", "/idp/authorize"]:
        assert not rx.search(path), path


def test_idp_and_frontend_locations():
    assert re.search(r"location /idp/ \{\s*proxy_pass \$alb_idp;", TEMPLATE)
    assert re.search(r"location / \{\s*proxy_pass \$alb_frontend;", TEMPLATE)


def test_gateway_location_streams_unbuffered():
    block = TEMPLATE.split("proxy_pass $alb_upstream;", 1)[1].split("}", 1)[0]
    assert "proxy_buffering off;" in block


def test_compose_public_alb_uses_public_template_internal_keeps_default():
    svcs = COMPOSE["services"]
    assert any("public.conf.template" in v for v in svcs["alb"]["volumes"])
    assert svcs["alb"]["environment"]["ALB_FRONTEND_UPSTREAM"] == "http://frontend:3000"
    assert any("default.conf.template" in v and "public" not in v for v in svcs["internal-alb"]["volumes"])
    assert "full" in svcs["frontend"]["profiles"]


def test_frontend_dockerfile_platform():
    for line in (ROOT / "frontend/Dockerfile").read_text().splitlines():
        if line.startswith("FROM"):
            assert "--platform=linux/amd64" in line, line


def test_frontend_server_compresses_text_assets():
    """The JS budget is gzipped bytes, so the local static server must gzip too."""
    conf = (ROOT / "frontend/nginx.conf").read_text()
    assert re.search(r"^\s*gzip on;", conf, re.M)
    assert re.search(r"^\s*gzip_proxied any;", conf, re.M)  # requests arrive through the alb
    types = re.search(r"^\s*gzip_types ([^;]+);", conf, re.M)
    assert types and "application/javascript" in types.group(1) and "text/css" in types.group(1)
    assert "expires" not in conf  # one Cache-Control header per response


def test_internal_alb_routes_the_smart_pool_by_header():
    """Phase 6: same rule as the AWS internal listener (X-Model-Pool: smart)."""
    internal = (ROOT / "local/alb/default.conf.template").read_text()
    assert "map $http_x_model_pool $alb_pool_upstream" in internal
    rule = internal.split("map $http_x_model_pool $alb_pool_upstream {", 1)[1].split("\n}", 1)[0]
    assert "smart   ${ALB_UPSTREAM_SMART};" in rule and "default ${ALB_UPSTREAM};" in rule
    assert "set $alb_upstream $alb_pool_upstream;" in internal
