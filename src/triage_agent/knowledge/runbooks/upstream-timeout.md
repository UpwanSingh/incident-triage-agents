# Upstream timeouts and 504s
tags: timeout, deadline exceeded, 504, gateway timeout, upstream, latency, slow dependency

## Symptoms
- 504 Gateway Timeout at the load balancer, "context deadline exceeded", client read timeouts.

## Diagnosis
1. Identify which dependency is slow from traces or per-upstream latency metrics.
2. Check the dependency's status page and its own error rate.
3. Check for retry storms: clients retrying without backoff multiply load.

## Remediation
- Dependency degraded: `enable_feature_flag` for the degraded-mode fallback if one exists, and `page_oncall` for the owning team.
- Retry storm: lower client retry count and add jitter.
- Our own service saturated: `scale_replicas` up.

## Rollback
- Disable the fallback flag once the dependency recovers.
