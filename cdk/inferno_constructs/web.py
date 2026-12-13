"""The chat UI on AWS (Phase 5): Cognito for sign-in, S3 + CloudFront for the
static site, and CloudFront path routing to the public ALB for the API.

  browser -> CloudFront  /*      -> S3 site bucket (private, Origin Access Control)
                         /v1/*   -> public ALB :80 -> gateway (caching disabled)
          -> Cognito Hosted UI (authorization code + PKCE, public client)

Locally the same shape is docker compose: the "alb" nginx routes /v1 to the
gateway, /idp to the dev OIDC issuer (Cognito's stand-in) and / to the UI.

Two constructs because of the dependency order inside the stack:
  WebAuth  (user pool, groups, Hosted UI domain) comes BEFORE the gateway task:
           the gateway needs the issuer and JWKS URL (auth_mode=jwt).
  WebSite  (bucket, distribution, app client, config.json) comes AFTER the
           public ALB: CloudFront needs the ALB as an origin, and the app
           client's callback URL is the CloudFront domain. The gateway gets
           the client id (JWT_AUDIENCE) afterwards with add_environment.

The ALB keeps its own public HTTP listener: the TAs load-test it directly
with Artillery (API key), and CloudFront reaches it over HTTP until Phase 9
adds a certificate (see REFERENCE_SPEC "CloudFront to ALB").
cdk synth only until Phase 9.
"""

import os

from aws_cdk import (
    Aws,
    CfnOutput,
    Duration,
    Fn,
    RemovalPolicy,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_cognito as cognito,
    aws_elasticloadbalancingv2 as elbv2,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
)
from constructs import Construct

# Cognito groups -> gateway identity (jwt_groups_claim = cognito:groups):
# "admin" = role admin (admin page, admin tier); "tier-<name>" = rate-limit tier.
GROUPS = {
    "admin": "Operators: the admin page and the admin tier",
    "tier-pro": "Pro tier rate limits",
    "tier-trial": "Trial tier rate limits (3 requests per minute)",
}

# Pages are folders with index.html (Next.js trailingSlash export):
# /chat and /chat/ -> /chat/index.html; files (a dot in the last segment) pass.
URI_REWRITE_JS = """function handler(event) {
  var request = event.request;
  var uri = request.uri;
  if (uri.endsWith('/')) {
    request.uri = uri + 'index.html';
  } else if (uri.split('/').pop().indexOf('.') === -1) {
    request.uri = uri + '/index.html';
  }
  return request;
}
"""


class WebAuth(Construct):
    """Cognito user pool with the Hosted UI. Users are created by an admin
    (no self sign-up unless cognito_self_signup=true)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        domain_prefix: str,
        self_signup: bool,
        access_token_min: int,
        refresh_token_days: int,
    ) -> None:
        super().__init__(scope, construct_id)
        self.access_token_min = access_token_min
        self.refresh_token_days = refresh_token_days

        self.user_pool = cognito.UserPool(
            self,
            "UserPool",
            self_sign_up_enabled=self_signup,
            sign_in_aliases=cognito.SignInAliases(username=True, email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            password_policy=cognito.PasswordPolicy(min_length=12),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            removal_policy=RemovalPolicy.DESTROY,
        )
        for name, description in GROUPS.items():
            cognito.CfnUserPoolGroup(
                self, "Group" + "".join(p.title() for p in name.split("-")),
                user_pool_id=self.user_pool.user_pool_id, group_name=name, description=description,
            )
        # Prefixes are global per region: default inferno-<account id>.
        prefix = domain_prefix or Fn.join("", ["inferno-", Aws.ACCOUNT_ID])
        self.domain = self.user_pool.add_domain(
            "HostedUi", cognito_domain=cognito.CognitoDomainOptions(domain_prefix=prefix)
        )
        self.issuer = "https://cognito-idp.{}.amazonaws.com/{}".format(Aws.REGION, self.user_pool.user_pool_id)
        self.jwks_url = self.issuer + "/.well-known/jwks.json"


class WebSite(Construct):
    """Private S3 bucket behind CloudFront; /v1/* forwarded to the public ALB."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        auth: WebAuth,
        alb: elbv2.IApplicationLoadBalancer,
        origin_read_timeout_s: int,
        origin_keepalive_s: int,
        price_class: str,
        site_dir: str,
    ) -> None:
        super().__init__(scope, construct_id)

        self.bucket = s3.Bucket(
            self,
            "SiteBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,  # rebuilt from frontend/out on every deploy
            auto_delete_objects=True,
        )

        rewrite = cloudfront.Function(
            self,
            "UriRewrite",
            code=cloudfront.FunctionCode.from_inline(URI_REWRITE_JS),
            runtime=cloudfront.FunctionRuntime.JS_2_0,
            comment="Inferno UI: /page and /page/ -> /page/index.html",
        )

        # The API: never cached, every viewer header except Host (the ALB and
        # gateway see Authorization, content-type, Accept). SSE passes through:
        # CloudFront forwards the response as it arrives, and read_timeout is
        # the longest SILENCE it accepts from the origin (Scenario C).
        api = cloudfront.BehaviorOptions(
            origin=origins.HttpOrigin(
                alb.load_balancer_dns_name,
                protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
                http_port=80,
                read_timeout=Duration.seconds(origin_read_timeout_s),
                keepalive_timeout=Duration.seconds(origin_keepalive_s),
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            compress=False,
        )

        self.distribution = cloudfront.Distribution(
            self,
            "Distribution",
            comment="Inferno chat UI and API",
            price_class=cloudfront.PriceClass["PRICE_CLASS_" + price_class.upper()],
            default_root_object="index.html",
            http_version=cloudfront.HttpVersion.HTTP2_AND_3,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(self.bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
                function_associations=[
                    cloudfront.FunctionAssociation(
                        function=rewrite, event_type=cloudfront.FunctionEventType.VIEWER_REQUEST
                    )
                ],
            ),
            additional_behaviors={"/v1/*": api},
        )
        self.url = "https://" + self.distribution.distribution_domain_name
        # THE registered URIs, used verbatim by Cognito (exact match) and the UI
        # (config.json below): one value, so they cannot differ by a host or a
        # trailing slash (the static export serves /callback/ with the slash).
        self.redirect_uri = self.url + "/callback/"
        self.logout_redirect_uri = self.url + "/login/"

        # Public client (no secret: the code lives in the browser); PKCE S256.
        self.client = auth.user_pool.add_client(
            "WebClient",
            generate_secret=False,
            auth_flows=cognito.AuthFlow(user_srp=True),
            prevent_user_existence_errors=True,
            enable_token_revocation=True,
            access_token_validity=Duration.minutes(auth.access_token_min),
            id_token_validity=Duration.minutes(auth.access_token_min),
            refresh_token_validity=Duration.days(auth.refresh_token_days),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                callback_urls=[self.redirect_uri],
                logout_urls=[self.logout_redirect_uri],
            ),
        )

        # Runtime config (frontend/public/config.json locally): the same static
        # build works in every environment.
        hosted_ui = auth.domain.base_url()
        self.config = config = {
            "authority": auth.issuer,
            "authorizeUrl": hosted_ui + "/oauth2/authorize",
            "tokenUrl": hosted_ui + "/oauth2/token",
            "logoutUrl": hosted_ui + "/logout",
            "clientId": self.client.user_pool_client_id,
            "redirectUri": self.redirect_uri,
            "logoutRedirectUri": self.logout_redirect_uri,
            "scope": "openid email profile",
            "apiBase": "",
            "providerName": "Inferno account",
        }
        sources = [s3deploy.Source.json_data("config.json", config)]
        # The build is optional at synth time (CI synthesizes without npm run build).
        if os.path.isdir(site_dir):
            sources.insert(0, s3deploy.Source.asset(site_dir, exclude=["config.json", "config.dev.json"]))
        s3deploy.BucketDeployment(
            self,
            "Deploy",
            destination_bucket=self.bucket,
            sources=sources,
            distribution=self.distribution,
            distribution_paths=["/*"],
            memory_limit=512,
        )

        CfnOutput(scope, "SiteUrl", value=self.url)
        CfnOutput(scope, "UserPoolId", value=auth.user_pool.user_pool_id)
        CfnOutput(scope, "WebClientId", value=self.client.user_pool_client_id)
        CfnOutput(scope, "HostedUiUrl", value=hosted_ui)
        CfnOutput(scope, "SiteBucketName", value=self.bucket.bucket_name)
