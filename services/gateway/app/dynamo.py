"""The gateway's single DynamoDB table (Phase 3c).

One table, string keys PK and SK, on-demand capacity:

  API key        PK=KEY#<sha256>    SK=KEY          user_id, role, tier, limits, revoked
  conversation   PK=USER#<user_id>  SK=CONV#<ulid>  title, created_at, updated_at,
                                                    message_count, turn_lock_*, expires_at
  message        PK=CONV#<ulid>     SK=MSG#<ulid>   role, content, tokens, truncated, ...

expires_at is the table's TTL attribute (conversation_ttl_days).

boto3 is synchronous: every call runs in a worker thread (anyio.to_thread),
so the event loop never blocks on DynamoDB. boto3 clients are thread-safe.
Locally the endpoint is dynamodb-local (DYNAMODB_ENDPOINT_URL); on AWS it is
the regional endpoint, reached through a gateway VPC endpoint.
"""

from collections.abc import Callable
from decimal import Decimal
from functools import partial
from typing import Any

import anyio
import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

TTL_ATTRIBUTE = "expires_at"

# What a store call raises when DynamoDB is unreachable or refuses.
DYNAMO_ERRORS = (BotoCoreError, ClientError)

_ser = TypeSerializer()
_de = TypeDeserializer()


def _plain(value: Any) -> Any:
    """Decimal -> int/float, recursively (DynamoDB numbers come back as Decimal)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _dynamo_value(value: Any) -> Any:
    """float -> Decimal (boto3 refuses floats), recursively."""
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, dict):
        return {k: _dynamo_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dynamo_value(v) for v in value]
    return value


def serialize(item: dict) -> dict:
    return {k: _ser.serialize(_dynamo_value(v)) for k, v in item.items() if v is not None}


def deserialize(item: dict) -> dict:
    return {k: _plain(_de.deserialize(v)) for k, v in item.items()}


def make_client(region: str, endpoint_url: str = "", timeout_ms: int = 2000):
    """No long retry loops: a slow store should fail fast (the key cache and
    the 503 paths handle it), like redis_timeout_ms for Redis."""
    config = Config(
        connect_timeout=timeout_ms / 1000,
        read_timeout=timeout_ms / 1000,
        retries={"max_attempts": 2, "mode": "standard"},
    )
    return boto3.client("dynamodb", region_name=region, endpoint_url=endpoint_url or None, config=config)


def is_conditional_failure(exc: Exception) -> bool:
    return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in (
        "ConditionalCheckFailedException", "TransactionCanceledException")


class DynamoTable:
    """Thin async wrapper over one table (plain dicts in, plain dicts out)."""

    def __init__(self, client, table_name: str):
        self.client = client
        self.name = table_name

    async def _call(self, fn: Callable, **kwargs) -> dict:
        return await anyio.to_thread.run_sync(partial(fn, **kwargs))

    async def get(self, pk: str, sk: str, consistent: bool = False) -> dict | None:
        resp = await self._call(self.client.get_item, TableName=self.name,
                                Key=serialize({"PK": pk, "SK": sk}), ConsistentRead=consistent)
        item = resp.get("Item")
        return deserialize(item) if item else None

    async def put(self, item: dict, condition: str | None = None, names: dict | None = None,
                  values: dict | None = None) -> None:
        kwargs: dict = {"TableName": self.name, "Item": serialize(item)}
        if condition:
            kwargs["ConditionExpression"] = condition
        if names:
            kwargs["ExpressionAttributeNames"] = names
        if values:
            kwargs["ExpressionAttributeValues"] = serialize(values)
        await self._call(self.client.put_item, **kwargs)

    async def update(self, pk: str, sk: str, expression: str, values: dict | None = None,
                     condition: str | None = None, names: dict | None = None) -> None:
        kwargs: dict = {"TableName": self.name, "Key": serialize({"PK": pk, "SK": sk}),
                        "UpdateExpression": expression}
        if values:
            kwargs["ExpressionAttributeValues"] = serialize(values)
        if condition:
            kwargs["ConditionExpression"] = condition
        if names:
            kwargs["ExpressionAttributeNames"] = names
        await self._call(self.client.update_item, **kwargs)

    async def delete(self, pk: str, sk: str, condition: str | None = None) -> None:
        kwargs: dict = {"TableName": self.name, "Key": serialize({"PK": pk, "SK": sk})}
        if condition:
            kwargs["ConditionExpression"] = condition
        await self._call(self.client.delete_item, **kwargs)

    async def query(self, pk: str, sk_prefix: str, newest_first: bool = False, limit: int | None = None,
                    consistent: bool = False) -> list[dict]:
        """Every item under pk whose SK starts with sk_prefix (follows pages)."""
        kwargs: dict = {
            "TableName": self.name,
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
            "ExpressionAttributeValues": serialize({":pk": pk, ":prefix": sk_prefix}),
            "ScanIndexForward": not newest_first,
            "ConsistentRead": consistent,
        }
        items: list[dict] = []
        while True:
            if limit is not None:
                kwargs["Limit"] = limit - len(items)
            resp = await self._call(self.client.query, **kwargs)
            items.extend(deserialize(i) for i in resp.get("Items", []))
            last = resp.get("LastEvaluatedKey")
            if not last or (limit is not None and len(items) >= limit):
                return items
            kwargs["ExclusiveStartKey"] = last

    async def batch_delete(self, keys: list[tuple[str, str]]) -> None:
        """BatchWriteItem in chunks of 25, retrying unprocessed items a few times."""
        for i in range(0, len(keys), 25):
            requests = [{"DeleteRequest": {"Key": serialize({"PK": pk, "SK": sk})}} for pk, sk in keys[i:i + 25]]
            for _ in range(5):
                resp = await self._call(self.client.batch_write_item, RequestItems={self.name: requests})
                requests = (resp.get("UnprocessedItems") or {}).get(self.name) or []
                if not requests:
                    break
                await anyio.sleep(0.05)


def create_table(client, table_name: str) -> bool:
    """Create the table (and its TTL) if missing. Returns True if created.
    Local only (app/store_init.py, tests): on AWS the CDK stack owns the table."""
    try:
        client.describe_table(TableName=table_name)
        return False
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
    client.create_table(
        TableName=table_name,
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        BillingMode="PAY_PER_REQUEST",
    )
    client.get_waiter("table_exists").wait(TableName=table_name, WaiterConfig={"Delay": 1, "MaxAttempts": 30})
    client.update_time_to_live(TableName=table_name,
                               TimeToLiveSpecification={"Enabled": True, "AttributeName": TTL_ATTRIBUTE})
    return True
