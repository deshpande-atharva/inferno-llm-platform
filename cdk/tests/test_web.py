"""Phase 5 web resources in the synthesized template (no AWS calls)."""

import importlib.util
import os
import sys

import pytest

# The CI test job installs no CDK; the synth job runs these.
cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Match, Template  # noqa: E402


def _load_stack_class():
    """Import cdk/stack.py under a private name. cdk/ must not stay on sys.path:
    its app.py would shadow the gateway's `app` package for the other tests."""
    cdk_dir = os.path.join(os.path.dirname(__file__), "..")
    sys.path.insert(0, cdk_dir)
    try:
        spec = importlib.util.spec_from_file_location("inferno_cdk_stack", os.path.join(cdk_dir, "stack.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(cdk_dir)
    return module.LlmServingStack


LlmServingStack = _load_stack_class()


def synth(**context) -> Template:
    app = cdk.App(context={"model_bucket": "test-bucket", "model_key": "m.gguf", **context})
    return Template.from_stack(LlmServingStack(app, "TestStack"))


@pytest.fixture(scope="module")
def template() -> Template:
    return synth()


def env_of(template: Template) -> dict:
    for task in template.find_resources("AWS::ECS::TaskDefinition").values():
        for c in task["Properties"]["ContainerDefinitions"]:
            if c["Name"] == "Gateway":
                return {e["Name"]: e["Value"] for e in c["Environment"]}
    raise AssertionError("no gateway container")


def test_cognito_pool_groups_and_public_pkce_client(template):
    template.resource_count_is("AWS::Cognito::UserPool", 1)
    groups = {g["Properties"]["GroupName"] for g in template.find_resources("AWS::Cognito::UserPoolGroup").values()}
    assert groups == {"admin", "tier-pro", "tier-trial"}
    template.has_resource_properties("AWS::Cognito::UserPoolClient", {
        "GenerateSecret": False,
        "AllowedOAuthFlows": ["code"],
        "AllowedOAuthFlowsUserPoolClient": True,
        "CallbackURLs": [Match.object_like({"Fn::Join": Match.any_value()})],
    })
    template.has_resource_properties("AWS::Cognito::UserPool", {
        "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True},
    })


def test_api_behavior_is_uncached_uncompressed_and_reaches_the_alb(template):
    dist = next(iter(template.find_resources("AWS::CloudFront::Distribution").values()))
    cfg = dist["Properties"]["DistributionConfig"]
    (api,) = cfg["CacheBehaviors"]
    assert api["PathPattern"] == "/v1/*"
    assert api["Compress"] is False
    assert "POST" in api["AllowedMethods"]
    assert api["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"  # Managed-CachingDisabled
    alb_origin = next(o for o in cfg["Origins"] if "CustomOriginConfig" in o)
    assert alb_origin["CustomOriginConfig"]["OriginReadTimeout"] == 60
    assert alb_origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "http-only"
    # The site itself: S3 through Origin Access Control, page rewrite on viewer request.
    assert cfg["DefaultCacheBehavior"]["FunctionAssociations"][0]["EventType"] == "viewer-request"
    # The UI's JS budget is gzipped bytes: CloudFront must compress the site.
    assert cfg["DefaultCacheBehavior"]["Compress"] is True
    template.resource_count_is("AWS::CloudFront::OriginAccessControl", 1)
    template.has_resource_properties("AWS::S3::Bucket", {
        "PublicAccessBlockConfiguration": Match.object_like({"BlockPublicAcls": True, "RestrictPublicBuckets": True}),
    })


def test_gateway_gets_the_pool_issuer_jwks_and_client_id(template):
    env = env_of(template)
    for key in ("JWT_ISSUER", "JWT_JWKS_URL", "JWT_AUDIENCE"):
        assert isinstance(env[key], dict), key  # resolved from the stack's own resources
    assert "jwks.json" in str(env["JWT_JWKS_URL"])


def test_origin_timeout_is_a_spec_knob():
    t = synth(cloudfront_origin_read_timeout_s="30")
    dist = next(iter(t.find_resources("AWS::CloudFront::Distribution").values()))
    origin = next(o for o in dist["Properties"]["DistributionConfig"]["Origins"] if "CustomOriginConfig" in o)
    assert origin["CustomOriginConfig"]["OriginReadTimeout"] == 30


def test_web_can_be_disabled():
    t = synth(web_enabled="false", auth_mode="api_key")
    t.resource_count_is("AWS::CloudFront::Distribution", 0)
    t.resource_count_is("AWS::Cognito::UserPool", 0)
    assert env_of(t)["JWT_ISSUER"] == ""


def test_one_redirect_uri_for_cognito_and_the_ui():
    """Cognito's callback / logout URLs and the config.json the stack writes for
    the UI are the SAME values (exact match at Cognito): a host or trailing-slash
    difference between them is the 400 "redirect_uri is not registered" bug."""
    app = cdk.App(context={"model_bucket": "test-bucket", "model_key": "m.gguf"})
    stack = LlmServingStack(app, "TestStack")
    site = stack.node.find_child("WebSite")
    template = Template.from_stack(stack)
    (client,) = template.find_resources("AWS::Cognito::UserPoolClient").values()
    props = client["Properties"]
    assert props["CallbackURLs"] == [stack.resolve(site.config["redirectUri"])]
    assert props["LogoutURLs"] == [stack.resolve(site.config["logoutRedirectUri"])]
    # The static export serves /callback/index.html: the registered URI keeps the slash.
    assert site.config["redirectUri"] is site.redirect_uri
    assert stack.resolve(site.redirect_uri)["Fn::Join"][1][-1] == "/callback/"
