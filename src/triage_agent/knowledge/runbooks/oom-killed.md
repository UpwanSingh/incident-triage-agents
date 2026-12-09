# Container OOMKilled / out of memory
tags: oom, OOMKilled, out of memory, MemoryError, exit code 137, memory limit

## Symptoms
- Pods restart with reason OOMKilled, exit code 137. Java `OutOfMemoryError`, Python `MemoryError`.

## Diagnosis
1. `kubectl describe pod <pod>` and check Last State.
2. Compare memory usage graph with the limit. A steady climb means a leak; a sudden spike means a large request or batch.
3. Check whether a recent deploy changed memory use.

## Remediation
- Leak introduced by a deploy: `rollback_deploy`.
- Legitimate growth: `increase_memory_limit` by at most 50% and open a ticket to profile.
- Spiky batch job: move it off the request path.

## Rollback
- Revert the limit change in the deployment manifest.
