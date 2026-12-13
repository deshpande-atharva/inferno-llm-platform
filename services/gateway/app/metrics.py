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
    # Phase 3c
    "KeyStoreLookups": "Count",
    "ConversationTurns": "Count",
    "HistoryTrimmedMessages": "Count",
    "ConversationLockConflicts": "Count",
    "ConversationTurnLockLost": "Count",
    "ConversationStoreErrors": "Count",
    "ClientHistoryRejected": "Count",
    "SafetyLayerBlocks": "Count",
    # Phase 5
    "JwksFetches": "Count",
    "ConversationRenames": "Count",
    "MeRequests": "Count",
    "AdminStatsRequests": "Count",
    "StatsDropped": "Count",
    # Phase 6
    "PoolUnavailable": "Count",
    "PoolFallbacks": "Count",
    "PoolHealthy": "Count",
    "HealthyTargets": "Count",
    "CapacityLookupFailures": "Count",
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
        self.emit_dims({}, **values)

    def emit_dims(self, dims: dict[str, str], **values: float) -> None:
        """EMF with extra dimensions next to Service, e.g. {"LimitType": "otpm"}."""
        if not self.enabled or not values:
            return
        doc: dict = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": self.namespace,
                        "Dimensions": [["Service", *dims]],
                        "Metrics": [{"Name": k, "Unit": UNITS.get(k, "None")} for k in values],
                    }
                ],
            },
            "Service": "gateway",
        }
        doc.update(dims)
        doc.update(values)
        print(json.dumps(doc), flush=True)
