"""INFO7375 capstone: LLM serving stack ("Design Claude" core).

Architecture:
  Internet -> public ALB :80 -> Gateway (FastAPI, Fargate) -> internal ALB :8080
           -> Inference (llama.cpp llama-server, Fargate, CPU only)

The model file (GGUF) lives in an S3 bucket that is NOT managed by this stack,
so it survives cdk destroy and you do not re-upload ~1.3 GB every session.
An init container (ModelFetcher) copies the model from S3 into a task-local
volume before llama-server starts.

Every value marked SPEC: is a design decision. Override any of them at deploy
time without editing this file, for example:
  cdk deploy -c inference_slots=1 -c alb_idle_timeout_s=15
"""
import json
import os

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cw,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_elasticloadbalancingv2 as elbv2,
    aws_logs as logs,
    aws_s3 as s3,
)
from constructs import Construct
from inferno_constructs.cache import RedisCache
from inferno_constructs.store import GatewayStore
from inferno_constructs.web import WebAuth, WebSite

# Explicit mapping: CDK construct name -> services/ directory.
# Do not derive directory names with string manipulation (see Week 4 notes).
SERVICE_DIRS = {
    "Gateway": "gateway",
    "Inference": "inference",
    "ModelFetcher": "model_fetcher",
    # Phase 6: the smart pool's llama-server on GPU (built only with -c gpu_enabled=true).
    "InferenceGpu": "inference_gpu",
}
SERVICES_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services")
# The UI's static export (cd frontend && npm run build). Optional at synth time.
SITE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend", "out")

METRIC_NAMESPACE = "INFO7375/LLM"

# SPEC defaults. Each one can be overridden with -c name=value.
DEFAULTS = {
    # Inference tier sizing
    "inference_cpu": "4096",          # SPEC: Fargate vCPU units (4096 = 4 vCPU)
    "inference_memory": "8192",       # SPEC: MiB. Model + KV cache must fit.
    "inference_count": "1",           # SPEC: number of inference tasks
    "inference_slots": "4",           # SPEC: llama-server --parallel (decode slots)
    "inference_ctx": "8192",          # SPEC: total --ctx-size, SPLIT across slots
    "inference_threads": "4",         # SPEC: --threads, usually = vCPU count
    # Gateway tier sizing and behavior
    "gateway_cpu": "512",             # SPEC
    "gateway_memory": "1024",         # SPEC
    "gateway_count": "1",             # SPEC
    "inference_read_timeout_s": "60", # SPEC: max silence between upstream chunks
    "safety_mode": "off",             # SPEC: off | input | input_output | layered (Phase 3c)
    "enable_thinking": "false",       # SPEC: Qwen3.5 thinking mode (Break bonus)
    "expose_debug": "false",          # SPEC: /debug/* on the public ALB; true = admin key required
    # Gateway admission and request limits (Phase 3a)
    "max_output_tokens": "512",       # SPEC: per-request output budget
    "max_tokens_policy": "reject",    # SPEC: reject (400) | clamp
    "max_input_tokens": "1024",       # SPEC: input-length cap in REAL tokens (Scenario B)
    "token_count_mode": "hybrid",     # SPEC: estimate | tokenize | hybrid
    "tokenize_threshold_ratio": "0.4",      # SPEC: hybrid asks /tokenize when estimate >= ratio x cap
    "tokenize_fallback_multiplier": "2.5",  # SPEC: /tokenize failed -> estimate x this
    "tokenize_timeout_s": "3",        # SPEC: /tokenize call timeout
    "admission_queue_buffer": "2",    # SPEC: in-flight limit = slots x inference_count + this
    "admission_retry_after_s": "20",  # SPEC: Retry-After on 429 overloaded
    "disconnect_poll_s": "1",         # SPEC: non-stream client-disconnect check interval
    # Auth (Phase 3a; jwt in Phase 5). none until Phase 9 mints a grader key into the table.
    "auth_mode": "none",              # SPEC: none | api_key | jwt (JWTs from the UI + API keys)
    # Phase 5 jwt mode. JWKS URL, issuer and audience come from the Cognito construct.
    "jwt_jwks_cache_s": "3600",       # SPEC: JWKS trusted this long; an unknown kid refetches sooner
    "jwt_leeway_s": "30",             # SPEC: clock skew allowed on exp / nbf / iat
    "jwt_groups_claim": "cognito:groups",  # SPEC: groups claim -> role (admin) and tier (tier-<name>)
    "jwt_default_tier": "free",       # SPEC: tier when the token has no tier-<name> group
    # Rate limiting and shared state (Phase 3b). docs/REFERENCE_SPEC.md has the
    # LOCAL numbers behind each value.
    "rate_limit_enabled": "true",     # SPEC: per-user RPM/ITPM/OTPM buckets + concurrency
    "rate_limit_backend": "redis",    # SPEC: redis | memory (single task only)
    # SPEC: tiers as JSON {tier: {rpm, itpm, otpm, concurrency}}; per-key overrides on the key record
    "rate_limit_tiers": (
        '{"free":{"rpm":10,"itpm":2000,"otpm":400,"concurrency":2},'
        '"pro":{"rpm":30,"itpm":8000,"otpm":1600,"concurrency":4},'
        '"admin":{"rpm":60,"itpm":16000,"otpm":3200,"concurrency":4},'
        '"grader":{"rpm":1200,"itpm":100000,"otpm":100000,"concurrency":256},'
        '"trial":{"rpm":3,"itpm":2000,"otpm":400,"concurrency":1}}'
    ),
    # SPEC: tier for auth_mode=none (body user_id). grader until Phase 3c puts the
    # key store on AWS and we switch to auth_mode=api_key with a grader key.
    "anonymous_tier": "grader",
    "otpm_charge_every_n": "16",      # SPEC: charge streamed output every N tokens
    "otpm_exhaustion_policy": "finish",  # SPEC: finish (debt) | cut (SSE rate_limited)
    "ratelimit_fail_mode": "open",    # SPEC: Redis down -> open (no per-user limits) | closed (503)
    "admission_counter": "redis_lease",  # SPEC: memory | redis_incr (naive, Scenario H) | redis_lease
    "lease_ttl_s": "30",              # SPEC: an unrenewed lease disappears after this
    "lease_renew_s": "10",            # SPEC: live requests renew their leases this often
    "redis_timeout_ms": "100",        # SPEC: Redis socket/connect timeout, no retries
    "redis_retry_s": "5",             # SPEC: after a Redis error, skip Redis this long
    # Phase 5 admin page: per-minute counters in Redis (fire-and-forget, kept 2 h)
    "admin_stats_enabled": "true",    # SPEC: record admissions / 429s / tokens per minute and user
    "admin_stats_window_min": "15",   # SPEC: minutes of history GET /v1/admin/stats returns
    "admin_stats_top_users": "20",    # SPEC: rows in the per-user table
    "cache_mode": "node",             # SPEC: node (one cache.t4g.micro) | serverless
    "cache_node_type": "cache.t4g.micro",  # SPEC: node size for cache_mode=node
    # DynamoDB: API keys + conversation store (Phase 3c). docs/REFERENCE_SPEC.md.
    "key_store": "dynamodb",          # SPEC: dynamodb | file (no key file exists on Fargate)
    "key_cache_ttl_s": "60",          # SPEC: in-process key cache = worst-case revocation delay
    "dynamodb_timeout_ms": "2000",    # SPEC: connect + read timeout per DynamoDB call
    "table_removal": "destroy",       # SPEC: destroy | retain (cdk destroy keeps the table)
    "conversation_store": "dynamodb", # SPEC: dynamodb | memory (single task only)
    "conversation_ttl_days": "30",    # SPEC: DynamoDB TTL on conversations/messages; 0 = forever
    "conversation_turn_ttl_s": "30",  # SPEC: turn lock lease; a dead gateway frees it after this
    "conversation_turn_renew_s": "10",  # SPEC: live turns renew their lock this often
    "conversation_title_words": "6",  # SPEC: auto-title from the first message's first N words; 0 = off
    # /v1/chat client-held history: allow (professor's contract) | reject_assistant_turns
    "client_history_policy": "allow",
    # Safety (Phase 3c). Defaults keep the professor's behavior; Scenario D variants override.
    "system_prompt_mode": "legacy",   # SPEC: legacy (secret in prompt) | no_secret
    "safety_holdback_chars": "0",     # SPEC: layered streaming holdback; 0 = auto (longest secret + 8)
    "safety_min_partial_chars": "8",  # SPEC: layered: this many consecutive secret chars = a leak
    "classifier_mode": "off",         # SPEC: off | stub (Phase 7: ML injection classifier)
    "classifier_threshold": "0.5",
    # SPEC: special/control tokens rejected in client content (safety_mode != off):
    # model (discovered from llama-server /props + /tokenize, fallback list until then) | fallback
    "reserved_tokens_mode": "model",    # SPEC: classifier score that blocks
    # Network / lifecycle
    "alb_idle_timeout_s": "60",       # SPEC: applies to BOTH ALBs
    "health_grace_s": "240",          # SPEC: seconds before ECS trusts health checks
    # Phase 5: chat UI (Cognito + S3 + CloudFront). inferno_constructs/web.py.
    "web_enabled": "true",            # SPEC: false = API only (no Cognito, no CloudFront)
    "cognito_domain_prefix": "",      # SPEC: Hosted UI prefix; empty = inferno-<account id>
    "cognito_self_signup": "false",   # SPEC: false = an admin creates users (course demo)
    "cognito_access_token_min": "60",  # SPEC: access/ID token lifetime (the UI refreshes)
    "cognito_refresh_token_days": "1",  # SPEC: refresh token lifetime = longest session
    # SPEC: CloudFront's longest wait for origin bytes (max 60 without a quota
    # increase). Like alb_idle_timeout_s it is a SILENCE limit, so a stream that
    # keeps sending lives on; a first token slower than this is a 504 (Scenario C).
    "cloudfront_origin_read_timeout_s": "60",
    "cloudfront_origin_keepalive_s": "60",  # SPEC: reuse CloudFront -> ALB connections
    "cloudfront_price_class": "100",  # SPEC: 100 (NA + EU, cheapest) | 200 | all edge locations
}


class LlmServingStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def ctx(name: str) -> str:
            value = self.node.try_get_context(name)
            return str(value) if value is not None else DEFAULTS[name]

        def ctx_int(name: str) -> int:
            return int(ctx(name))

        def ctx_json(name: str) -> str:
            """-c gives a string; a value in cdk.json may arrive parsed."""
            value = self.node.try_get_context(name)
            if value is None:
                return DEFAULTS[name]
            return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))

        model_bucket_name = self.node.try_get_context("model_bucket")
        model_key = self.node.try_get_context("model_key")
        if not model_bucket_name or model_bucket_name.startswith("REPLACE"):
            raise ValueError(
                "Set model_bucket in cdk.json or pass -c model_bucket=NAME. "
                "See RUNBOOK.md step 2."
            )

        # ------------------------------------------------------------------
        # Network
        # ------------------------------------------------------------------
        vpc = ec2.Vpc(self, "Vpc", max_azs=2, nat_gateways=1)
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights=True)

        x86 = ecs.RuntimePlatform(
            cpu_architecture=ecs.CpuArchitecture.X86_64,
            operating_system_family=ecs.OperatingSystemFamily.LINUX,
        )

        def image_for(service: str) -> ecs.ContainerImage:
            return ecs.ContainerImage.from_asset(
                os.path.join(SERVICES_ROOT, SERVICE_DIRS[service]),
                platform=ecr_assets.Platform.LINUX_AMD64,
            )

        def log_group(name: str) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                name + "Logs",
                retention=logs.RetentionDays.ONE_WEEK,
                removal_policy=RemovalPolicy.DESTROY,
            )

        idle_timeout = Duration.seconds(ctx_int("alb_idle_timeout_s"))

        # ------------------------------------------------------------------
        # Inference tier: ModelFetcher (init) + llama-server
        # ------------------------------------------------------------------
        model_bucket = s3.Bucket.from_bucket_name(self, "ModelBucket", model_bucket_name)

        inf_task = ecs.FargateTaskDefinition(
            self,
            "InferenceTask",
            cpu=ctx_int("inference_cpu"),
            memory_limit_mib=ctx_int("inference_memory"),
            runtime_platform=x86,
        )
        # Task-local scratch volume (Fargate ephemeral storage, 20 GiB default).
        inf_task.add_volume(name="models")
        model_bucket.grant_read(inf_task.task_role)

        inf_logs = log_group("Inference")

        fetcher = inf_task.add_container(
            "ModelFetcher",
            image=image_for("ModelFetcher"),
            essential=False,
            environment={
                "MODEL_BUCKET": model_bucket_name,
                "MODEL_KEY": model_key,
                "MODEL_PATH": "/models/model.gguf",
            },
            logging=ecs.LogDrivers.aws_logs(stream_prefix="fetcher", log_group=inf_logs),
        )
        fetcher.add_mount_points(
            ecs.MountPoint(container_path="/models", source_volume="models", read_only=False)
        )

        server = inf_task.add_container(
            "Inference",
            image=image_for("Inference"),
            essential=True,
            environment={
                "MODEL_PATH": "/models/model.gguf",
                "LLAMA_PARALLEL": ctx("inference_slots"),
                "LLAMA_CTX": ctx("inference_ctx"),
                "LLAMA_THREADS": ctx("inference_threads"),
                "LLAMA_PORT": "8080",
            },
            port_mappings=[ecs.PortMapping(container_port=8080)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="inference", log_group=inf_logs),
        )
        server.add_mount_points(
            ecs.MountPoint(container_path="/models", source_volume="models", read_only=True)
        )
        server.add_container_dependencies(
            ecs.ContainerDependency(
                container=fetcher,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            )
        )

        inf_sg = ec2.SecurityGroup(
            self, "InferenceSg", vpc=vpc, description="Inference tasks", allow_all_outbound=True
        )
        inf_service = ecs.FargateService(
            self,
            "InferenceService",
            cluster=cluster,
            task_definition=inf_task,
            desired_count=ctx_int("inference_count"),
            security_groups=[inf_sg],
            enable_execute_command=True,
            health_check_grace_period=Duration.seconds(ctx_int("health_grace_s")),
        )

        internal_alb = elbv2.ApplicationLoadBalancer(
            self,
            "InternalAlb",
            vpc=vpc,
            internet_facing=False,
            idle_timeout=idle_timeout,
        )
        inf_listener = internal_alb.add_listener(
            "InferenceListener",
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,  # explicit: non-standard port
            open=False,
        )
        inf_listener.add_targets(
            "InferenceTargets",
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[
                inf_service.load_balancer_target(
                    container_name="Inference", container_port=8080
                )
            ],
            health_check=elbv2.HealthCheck(
                path="/health",  # llama-server returns 503 while the model loads
                interval=Duration.seconds(15),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
            deregistration_delay=Duration.seconds(30),
        )

        # ------------------------------------------------------------------
        # Gateway tier
        # ------------------------------------------------------------------
        gw_sg = ec2.SecurityGroup(
            self, "GatewaySg", vpc=vpc, description="Gateway tasks", allow_all_outbound=True
        )
        # Shared gateway state: rate-limit buckets and leases (Phase 3b).
        cache = RedisCache(
            self,
            "Cache",
            vpc=vpc,
            client_sg=gw_sg,
            mode=ctx("cache_mode"),
            node_type=ctx("cache_node_type"),
        )

        # Phase 3c: DynamoDB table (keys + conversations), gateway VPC endpoint.
        store = GatewayStore(self, "Store", vpc=vpc, removal=ctx("table_removal"))

        # Phase 5: Cognito before the gateway (it verifies the pool's JWTs).
        web_enabled = ctx("web_enabled").lower() == "true"
        web_auth = WebAuth(
            self,
            "WebAuth",
            domain_prefix=ctx("cognito_domain_prefix"),
            self_signup=ctx("cognito_self_signup").lower() == "true",
            access_token_min=ctx_int("cognito_access_token_min"),
            refresh_token_days=ctx_int("cognito_refresh_token_days"),
        ) if web_enabled else None

        gw_task = ecs.FargateTaskDefinition(
            self,
            "GatewayTask",
            cpu=ctx_int("gateway_cpu"),
            memory_limit_mib=ctx_int("gateway_memory"),
            runtime_platform=x86,
        )
        gw_container = gw_task.add_container(
            "Gateway",
            image=image_for("Gateway"),
            essential=True,
            environment={
                "INFERENCE_URL": "http://{}:8080".format(internal_alb.load_balancer_dns_name),
                "INFERENCE_READ_TIMEOUT_S": ctx("inference_read_timeout_s"),
                "SAFETY_MODE": ctx("safety_mode"),
                "SYSTEM_PROMPT_MODE": ctx("system_prompt_mode"),
                "SAFETY_HOLDBACK_CHARS": ctx("safety_holdback_chars"),
                "SAFETY_MIN_PARTIAL_CHARS": ctx("safety_min_partial_chars"),
                "CLASSIFIER_MODE": ctx("classifier_mode"),
                "CLASSIFIER_THRESHOLD": ctx("classifier_threshold"),
                "RESERVED_TOKENS_MODE": ctx("reserved_tokens_mode"),
                "ENABLE_THINKING": ctx("enable_thinking"),
                "METRIC_NAMESPACE": METRIC_NAMESPACE,
                "EXPOSE_DEBUG": ctx("expose_debug"),
                # Admission control sizes itself from the inference tier.
                "INFERENCE_SLOTS": ctx("inference_slots"),
                "INFERENCE_COUNT": ctx("inference_count"),
                # Conversation history is trimmed to inference_ctx / inference_slots.
                "INFERENCE_CTX": ctx("inference_ctx"),
                "ADMISSION_QUEUE_BUFFER": ctx("admission_queue_buffer"),
                "ADMISSION_RETRY_AFTER_S": ctx("admission_retry_after_s"),
                "MAX_OUTPUT_TOKENS": ctx("max_output_tokens"),
                "MAX_TOKENS_POLICY": ctx("max_tokens_policy"),
                "MAX_INPUT_TOKENS": ctx("max_input_tokens"),
                "TOKEN_COUNT_MODE": ctx("token_count_mode"),
                "TOKENIZE_THRESHOLD_RATIO": ctx("tokenize_threshold_ratio"),
                "TOKENIZE_FALLBACK_MULTIPLIER": ctx("tokenize_fallback_multiplier"),
                "TOKENIZE_TIMEOUT_S": ctx("tokenize_timeout_s"),
                "DISCONNECT_POLL_S": ctx("disconnect_poll_s"),
                # api_key mode looks keys up in the DynamoDB table (Phase 3c).
                "AUTH_MODE": ctx("auth_mode"),
                # jwt: the Cognito pool (JWT_AUDIENCE = app client id, added below).
                "JWT_JWKS_URL": web_auth.jwks_url if web_auth else "",
                "JWT_ISSUER": web_auth.issuer if web_auth else "",
                "JWT_JWKS_CACHE_S": ctx("jwt_jwks_cache_s"),
                "JWT_LEEWAY_S": ctx("jwt_leeway_s"),
                "JWT_GROUPS_CLAIM": ctx("jwt_groups_claim"),
                "JWT_DEFAULT_TIER": ctx("jwt_default_tier"),
                "KEY_STORE": ctx("key_store"),
                "KEY_CACHE_TTL_S": ctx("key_cache_ttl_s"),
                # Phase 3c: DynamoDB (regional endpoint via the VPC gateway endpoint)
                "TABLE_NAME": store.table.table_name,
                "AWS_REGION": self.region,
                "DYNAMODB_TIMEOUT_MS": ctx("dynamodb_timeout_ms"),
                "CONVERSATION_STORE": ctx("conversation_store"),
                "CONVERSATION_TTL_DAYS": ctx("conversation_ttl_days"),
                "CONVERSATION_TURN_TTL_S": ctx("conversation_turn_ttl_s"),
                "CONVERSATION_TURN_RENEW_S": ctx("conversation_turn_renew_s"),
                "CONVERSATION_TITLE_WORDS": ctx("conversation_title_words"),
                "CLIENT_HISTORY_POLICY": ctx("client_history_policy"),
                # Phase 3b: rate limits and leases in Redis (ElastiCache)
                "REDIS_URL": cache.url,
                "REDIS_TIMEOUT_MS": ctx("redis_timeout_ms"),
                "REDIS_RETRY_S": ctx("redis_retry_s"),
                "GATEWAY_COUNT": ctx("gateway_count"),
                "ADMISSION_COUNTER": ctx("admission_counter"),
                "LEASE_TTL_S": ctx("lease_ttl_s"),
                "LEASE_RENEW_S": ctx("lease_renew_s"),
                "RATE_LIMIT_ENABLED": ctx("rate_limit_enabled"),
                "RATE_LIMIT_BACKEND": ctx("rate_limit_backend"),
                "RATE_LIMIT_TIERS": ctx_json("rate_limit_tiers"),
                "ANONYMOUS_TIER": ctx("anonymous_tier"),
                "OTPM_CHARGE_EVERY_N": ctx("otpm_charge_every_n"),
                "OTPM_EXHAUSTION_POLICY": ctx("otpm_exhaustion_policy"),
                "RATELIMIT_FAIL_MODE": ctx("ratelimit_fail_mode"),
                "ADMIN_STATS_ENABLED": ctx("admin_stats_enabled"),
                "ADMIN_STATS_WINDOW_MIN": ctx("admin_stats_window_min"),
                "ADMIN_STATS_TOP_USERS": ctx("admin_stats_top_users"),
            },
            port_mappings=[ecs.PortMapping(container_port=8000)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="gateway", log_group=log_group("Gateway")),
        )
        # Only the gateway may read or write keys and conversations.
        store.grant_gateway(gw_task.task_role)

        gw_service = ecs.FargateService(
            self,
            "GatewayService",
            cluster=cluster,
            task_definition=gw_task,
            desired_count=ctx_int("gateway_count"),
            security_groups=[gw_sg],
            enable_execute_command=True,
            health_check_grace_period=Duration.seconds(60),
        )
        internal_alb.connections.allow_from(
            gw_sg, ec2.Port.tcp(8080), "Gateway to internal ALB"
        )

        public_alb = elbv2.ApplicationLoadBalancer(
            self,
            "PublicAlb",
            vpc=vpc,
            internet_facing=True,
            idle_timeout=idle_timeout,
        )
        public_listener = public_alb.add_listener(
            "PublicListener", port=80, protocol=elbv2.ApplicationProtocol.HTTP, open=True
        )
        public_listener.add_targets(
            "GatewayTargets",
            port=8000,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[gw_service.load_balancer_target(container_name="Gateway", container_port=8000)],
            health_check=elbv2.HealthCheck(path="/health", interval=Duration.seconds(15)),
            deregistration_delay=Duration.seconds(30),
        )

        # Phase 5: the UI. CloudFront: / from S3, /v1/* to the public ALB.
        if web_auth is not None:
            site = WebSite(
                self,
                "WebSite",
                auth=web_auth,
                alb=public_alb,
                origin_read_timeout_s=ctx_int("cloudfront_origin_read_timeout_s"),
                origin_keepalive_s=ctx_int("cloudfront_origin_keepalive_s"),
                price_class=ctx("cloudfront_price_class"),
                site_dir=SITE_DIR,
            )
            gw_container.add_environment("JWT_AUDIENCE", site.client.user_pool_client_id)

        # ------------------------------------------------------------------
        # Dashboard
        # ------------------------------------------------------------------
        def alb_metric(alb, name, stat, label):
            return cw.Metric(
                namespace="AWS/ApplicationELB",
                metric_name=name,
                dimensions_map={"LoadBalancer": alb.load_balancer_full_name},
                statistic=stat,
                period=Duration.minutes(1),
                label=label,
            )

        def llm_metric(name, stat, label, **dims):
            return cw.Metric(
                namespace=METRIC_NAMESPACE,
                metric_name=name,
                dimensions_map={"Service": "gateway", **dims},
                statistic=stat,
                period=Duration.minutes(1),
                label=label,
            )

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="info7375-llm-serving")
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Slots: busy vs queued (primary instrument)",
                left=[
                    llm_metric("SlotsBusy", "Maximum", "slots busy"),
                    llm_metric("RequestsQueued", "Maximum", "requests queued in llama-server"),
                ],
                width=12,
            ),
            cw.GraphWidget(
                title="Time to first token (ms)",
                left=[
                    llm_metric("TTFTms", "p50", "TTFT p50"),
                    llm_metric("TTFTms", "p99", "TTFT p99"),
                ],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Output tokens/s per request (avg) and inference CPU",
                left=[llm_metric("OutputTokensPerSecond", "Average", "tok/s per request")],
                right=[inf_service.metric_cpu_utilization(period=Duration.minutes(1))],
                width=12,
            ),
            cw.GraphWidget(
                title="Errors (5xx at the edge vs the gateway)",
                left=[
                    llm_metric("SafetyBlocks", "Sum", "safety blocks"),
                    llm_metric("UpstreamErrors", "Sum", "upstream errors"),
                    alb_metric(public_alb, "HTTPCode_ELB_504_Count", "Sum", "public ALB 504"),
                    alb_metric(public_alb, "HTTPCode_ELB_502_Count", "Sum", "public ALB 502"),
                ],
                width=12,
            ),
        )
        # Phase 3a: what the gateway refused, and why. Fast 429s here should
        # replace the slow ALB 504s above when the system is over capacity.
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Gateway rejections (429 / 400 / 401)",
                left=[
                    llm_metric("AdmissionRejected", "Sum", "429 overloaded (admission)"),
                    llm_metric("MaxTokensRejected", "Sum", "400 max_tokens too large"),
                    llm_metric("InputTooLong", "Sum", "400 input too long"),
                    llm_metric("AuthFailures", "Sum", "401/403 auth failures"),
                ],
                width=12,
            ),
            cw.GraphWidget(
                title="Abandoned work and token counting",
                left=[
                    llm_metric("ClientDisconnects", "Sum", "client disconnects (upstream cancelled)"),
                    llm_metric("TokenizeFallbacks", "Sum", "/tokenize failed (estimate x 2.5 used)"),
                ],
                width=12,
            ),
        )
        # Phase 3b: which limit said no, who holds capacity, and Redis health.
        dashboard.add_widgets(
            cw.GraphWidget(
                title="429 by limit (per-user buckets vs global admission)",
                left=[
                    llm_metric("RateLimited429", "Sum", "429 " + limit, LimitType=limit)
                    for limit in ("rpm", "itpm", "otpm", "concurrency", "overloaded")
                ],
                width=8,
            ),
            cw.GraphWidget(
                title="In flight, expired leases, Redis degraded",
                left=[llm_metric("InFlight", "Maximum", "in flight (admission counter)")],
                right=[
                    llm_metric("AdmissionLeasesExpired", "Sum", "leases expired (dead task)"),
                    llm_metric("RateLimiterDegraded", "Sum", "admission decided without Redis",
                               Component="admission"),
                    llm_metric("RateLimiterDegraded", "Sum", "rate limit decided without Redis",
                               Component="ratelimit"),
                ],
                width=8,
            ),
            cw.GraphWidget(
                title="Tokens charged and estimate error",
                left=[
                    llm_metric("TokensCharged", "Sum", "input charged (estimate)", Direction="input"),
                    llm_metric("TokensCharged", "Sum", "output charged", Direction="output"),
                    llm_metric("CachedPromptTokens", "Sum", "prompt tokens from cache"),
                ],
                right=[llm_metric("TokensReconciled", "Sum", "input real - estimate", Direction="input")],
                width=8,
            ),
        )
        # Phase 3c: safety by layer, conversation store, key store.
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Safety blocks by layer, fake history rejected",
                left=[
                    llm_metric("SafetyLayerBlocks", "Sum", layer, Layer=layer)
                    for layer in ("keyword_input", "keyword_output", "normalized_input", "classifier",
                                  "normalized_output")
                ],
                right=[llm_metric("ClientHistoryRejected", "Sum", "400 client assistant turns")],
                width=8,
            ),
            cw.GraphWidget(
                title="Conversation store",
                left=[
                    llm_metric("ConversationTurns", "Sum", "turns saved"),
                    llm_metric("HistoryTrimmedMessages", "Sum", "history messages trimmed"),
                ],
                right=[
                    llm_metric("ConversationLockConflicts", "Sum", "409 conversation busy"),
                    llm_metric("ConversationTurnLockLost", "Sum", "turn lock lost"),
                    llm_metric("ConversationStoreErrors", "Sum", "store errors"),
                ],
                width=8,
            ),
            cw.GraphWidget(
                title="API key lookups (cache)",
                left=[
                    llm_metric("KeyStoreLookups", "Sum", result, Result=result)
                    for result in ("hit", "miss", "stale", "error")
                ],
                width=8,
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="ALB target response time p99 (s)",
                left=[
                    alb_metric(public_alb, "TargetResponseTime", "p99", "public ALB (gateway)"),
                    alb_metric(internal_alb, "TargetResponseTime", "p99", "internal ALB (inference)"),
                ],
                width=24,
            ),
        )

        # ------------------------------------------------------------------
        # Outputs
        # ------------------------------------------------------------------
        CfnOutput(self, "PublicAlbDns", value=public_alb.load_balancer_dns_name)
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "GatewayServiceName", value=gw_service.service_name)
        CfnOutput(self, "InferenceServiceName", value=inf_service.service_name)
        CfnOutput(self, "TableName", value=store.table.table_name)
        CfnOutput(
            self,
            "DashboardUrl",
            value="https://{}.console.aws.amazon.com/cloudwatch/home?region={}#dashboards:name=info7375-llm-serving".format(
                self.region, self.region
            ),
        )
