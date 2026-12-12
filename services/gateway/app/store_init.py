"""Create the gateway's DynamoDB table in dynamodb-local (LOCAL ONLY).

    python -m app.store_init

Run by the one-shot `dynamodb-init` compose service before the gateway
starts. Waits for dynamodb-local to answer, creates the table and its TTL if
missing, exits 0. On AWS the CDK stack creates the table; never run this
against AWS (it refuses when DYNAMODB_ENDPOINT_URL is empty).
"""

import os
import sys
import time

from botocore.exceptions import BotoCoreError, ClientError

from app.dynamo import create_table, make_client
from app.metrics import log


def main(env=os.environ) -> int:
    endpoint = env.get("DYNAMODB_ENDPOINT_URL", "")
    table = env.get("TABLE_NAME", "inferno")
    region = env.get("AWS_REGION", "us-east-1")
    if not endpoint:
        print("DYNAMODB_ENDPOINT_URL is empty: refusing (local dynamodb-local only).", file=sys.stderr)
        return 2
    client = make_client(region, endpoint)
    deadline = time.time() + float(env.get("STORE_INIT_TIMEOUT_S", "60"))
    while True:
        try:
            created = create_table(client, table)
            log(event="store_init", table=table, endpoint=endpoint, created=created)
            return 0
        except (BotoCoreError, ClientError) as exc:
            if time.time() > deadline:
                log(event="store_init_failed", table=table, endpoint=endpoint, error=type(exc).__name__)
                return 1
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
