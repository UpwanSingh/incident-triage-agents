# Third-party API rate limiting (429)
tags: 429, rate limit, too many requests, quota exceeded, throttled, third-party api

## Symptoms
- HTTP 429 from a third-party API, "quota exceeded", "rate limit exceeded".

## Diagnosis
1. Check which caller is sending the most requests. A new job or a retry loop is the usual cause.
2. Check the provider's quota dashboard.

## Remediation
- Add exponential backoff with jitter on the caller.
- `enable_feature_flag` to pause the non-critical job that is burning quota.
- Request a quota increase if traffic is legitimate.

## Rollback
- Re-enable the paused job once quota resets.
