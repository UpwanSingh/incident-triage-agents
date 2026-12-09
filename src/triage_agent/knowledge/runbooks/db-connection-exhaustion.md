# Database connection pool exhaustion
tags: postgres, mysql, connection pool, too many connections, pool exhausted, max_connections

## Symptoms
- Errors like "too many connections", "remaining connection slots are reserved", "pool exhausted".
- Request latency spikes, then 500s from services that depend on the database.

## Diagnosis
1. Check active connections per client: `SELECT usename, application_name, count(*) FROM pg_stat_activity GROUP BY 1,2;`
2. Look for a recent deploy that raised replica count or pool size per replica (total = replicas x pool size).
3. Look for long-running or idle-in-transaction sessions holding connections.

## Remediation
- If a recent deploy caused it: `rollback_deploy` to the previous version. Low risk, fastest fix.
- If replicas were scaled up: `scale_replicas` back down, or lower pool size per replica.
- Terminate idle-in-transaction sessions older than 10 minutes (needs DBA approval).
- Do not raise `max_connections` on the database without a capacity review: it costs memory per connection.

## Rollback
- Re-apply the previous replica count or redeploy the rolled-back version.
