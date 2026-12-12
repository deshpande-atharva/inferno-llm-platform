"""DynamoDB for the gateway (Phase 3c): API keys and the conversation store,
one table (services/gateway/app/dynamo.py has the item layout).

  PK (string), SK (string), on-demand capacity (PAY_PER_REQUEST): no capacity
  planning, and an idle table costs only storage (25 GB free tier).
  TTL attribute expires_at (SPEC conversation_ttl_days on the gateway).
  SPEC table_removal: destroy (cdk destroy deletes the table and its data,
  right for a course stack) | retain (the table outlives the stack).

Access: grant_read_write_data to the GATEWAY task role only; nothing else in
the stack can read keys or conversations. A gateway VPC endpoint keeps
DynamoDB traffic inside AWS and off the single NAT gateway (gateway
endpoints are free). cdk synth only until Phase 9.
"""

from aws_cdk import RemovalPolicy, aws_dynamodb as dynamodb, aws_ec2 as ec2, aws_iam as iam
from constructs import Construct

TABLE_REMOVALS = {"destroy": RemovalPolicy.DESTROY, "retain": RemovalPolicy.RETAIN}
TTL_ATTRIBUTE = "expires_at"  # must match services/gateway/app/dynamo.py


class GatewayStore(Construct):
    def __init__(self, scope: Construct, construct_id: str, *, vpc: ec2.IVpc, removal: str) -> None:
        super().__init__(scope, construct_id)
        if removal not in TABLE_REMOVALS:
            raise ValueError("table_removal must be one of {}, got {!r}".format(tuple(TABLE_REMOVALS), removal))

        self.table = dynamodb.Table(
            self,
            "Table",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute=TTL_ATTRIBUTE,
            removal_policy=TABLE_REMOVALS[removal],
        )
        self.endpoint = vpc.add_gateway_endpoint(
            "DynamoDbEndpoint", service=ec2.GatewayVpcEndpointAwsService.DYNAMODB
        )

    def grant_gateway(self, role: iam.IGrantable) -> None:
        self.table.grant_read_write_data(role)
