# Error rate spike after a deploy
tags: deploy, release, 500, 5xx, error rate, regression, exception, crash loop, CrashLoopBackOff

## Symptoms
- Error rate rises within minutes of a deploy. New exception types in logs. CrashLoopBackOff.

## Diagnosis
1. Correlate the first error timestamp with the deploy time.
2. Diff the release: config changes, migrations, dependency bumps.

## Remediation
- `rollback_deploy` first, investigate second. This is the default for any regression after a deploy.
- If a database migration ran, check it is backward compatible before rolling back code.

## Rollback
- Roll forward with a fix once the cause is known.
