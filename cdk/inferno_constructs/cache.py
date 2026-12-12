"""Redis for the gateway's shared state (Phase 3b): rate-limit buckets,
per-user concurrency leases and the global admission leases.

SPEC cache_mode:
  node        one ElastiCache Redis node (SPEC cache_node_type, default
              cache.t4g.micro, ~0.016 USD/h = ~12 USD/month). Plain redis://
              inside the VPC. No replica: if it fails the gateway falls back
              (ratelimit_fail_mode, per-task admission counter) until it is
              replaced. Our state is all short-lived (buckets refill within a
              minute, leases expire in lease_ttl_s), so losing it costs at most
              one minute of fairness.
  serverless  ElastiCache Serverless (Redis). No node sizing, but a minimum
              data-storage charge (~90 USD/month at 1 GB minimum) and TLS only
              (rediss://).

Private subnets only; the security group admits 6379 from the gateway
security group and nothing else. The gateway gets the URL as REDIS_URL.
cdk synth only until Phase 9.
"""

from aws_cdk import aws_ec2 as ec2, aws_elasticache as elasticache
from constructs import Construct

CACHE_MODES = ("node", "serverless")
REDIS_PORT = 6379


class RedisCache(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        client_sg: ec2.ISecurityGroup,
        mode: str,
        node_type: str,
    ) -> None:
        super().__init__(scope, construct_id)
        if mode not in CACHE_MODES:
            raise ValueError("cache_mode must be one of {}, got {!r}".format(CACHE_MODES, mode))

        self.security_group = ec2.SecurityGroup(
            self, "Sg", vpc=vpc, description="Redis: gateway only", allow_all_outbound=False
        )
        self.security_group.add_ingress_rule(client_sg, ec2.Port.tcp(REDIS_PORT), "Gateway to Redis")
        subnets = vpc.select_subnets(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS).subnet_ids

        if mode == "node":
            subnet_group = elasticache.CfnSubnetGroup(
                self, "Subnets", description="Inferno Redis (private subnets)", subnet_ids=subnets
            )
            cluster = elasticache.CfnCacheCluster(
                self,
                "Node",
                engine="redis",
                engine_version="7.1",
                cache_node_type=node_type,
                num_cache_nodes=1,
                cache_subnet_group_name=subnet_group.ref,
                vpc_security_group_ids=[self.security_group.security_group_id],
            )
            self.url = "redis://{}:{}/0".format(
                cluster.attr_redis_endpoint_address, cluster.attr_redis_endpoint_port
            )
        else:
            cache = elasticache.CfnServerlessCache(
                self,
                "Serverless",
                engine="redis",
                major_engine_version="7",
                serverless_cache_name="inferno-ratelimit",
                security_group_ids=[self.security_group.security_group_id],
                subnet_ids=subnets,
            )
            self.url = "rediss://{}:{}/0".format(cache.attr_endpoint_address, cache.attr_endpoint_port)
