"""Structured logs and CloudWatch Embedded Metric Format (EMF) lines on stdout.

EMF: a JSON log line that CloudWatch turns into metrics automatically. No SDK,
no extra API calls (course convention)."""

import json
import time

UNITS = {
    "TTFTms": "Milliseconds",
    "TotalMs": "Milliseconds",
    "OutputTokens": "Count",
    "OutputTokensPerSecond": "Count/Second",
    "SlotsBusy": "Count",
    "RequestsQueued": "Count",
    "SafetyBlocks": "Count",
    "UpstreamErrors": "Count",
    # Phase 3a
    "AdmissionRejected": "Count",
    "AuthFailures": "Count",
    "MaxTokensRejected": "Count",
    "InputTooLong": "Count",
    "TokenizeFallbacks": "Count",
    "ClientDisconnects": "Count",
    # Phase 3b
    "InFlight": "Count",
    "AdmissionLeasesExpired": "Count",
    "RateLimiterDegraded": "Count",
    "RateLimited429": "Count",
    "TokensCharged": "Count",
    "TokensReconciled": "Count",
    "CachedPromptTokens": "Count",
}


def log(**fields) -> None:
    fields["component"] = "gateway"
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields), flush=True)


class Metrics:
    def __init__(self, namespace: str, enabled: bool = True):
        self.namespace = namespace
        self.enabled = enabled

    def emit(self, **values: float) -> None:
        if not self.enabled or not values:
            return
        doc = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": self.namespace,
                        "Dimensions": [["Service"]],
                        "Metrics": [{"Name": k, "Unit": UNITS.get(k, "None")} for k in values],
                    }
                ],
            },
            "Service": "gateway",
        }
        doc.update(values)
        print(json.dumps(doc), flush=True)
