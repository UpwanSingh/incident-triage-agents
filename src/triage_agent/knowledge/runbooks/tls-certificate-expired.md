# TLS certificate expired or untrusted
tags: tls, ssl, x509, certificate expired, handshake failure, certificate verify failed

## Symptoms
- "x509: certificate has expired or is not yet valid", "certificate verify failed", handshake errors.

## Diagnosis
1. `openssl s_client -connect host:443 -servername host | openssl x509 -noout -dates`
2. Check whether cert-manager or the renewal job failed.

## Remediation
- `rotate_certificate` by re-running the renewal job or issuing a new cert.
- If an intermediate CA changed, update the trust bundle on clients.

## Rollback
- Restore the previous certificate secret if the new one is wrong (only if it has not expired).
