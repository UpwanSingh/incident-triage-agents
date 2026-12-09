# Message queue backlog growing
tags: queue, backlog, kafka, rabbitmq, sqs, consumer lag, lag

## Symptoms
- Consumer lag rising, messages delayed, "consumer group lag" alerts.

## Diagnosis
1. Are consumers running and healthy? Check for crash loops.
2. Did producer volume jump, or did consumers slow down (slow downstream, poison message)?

## Remediation
- `scale_replicas` of the consumer if it is healthy but outpaced.
- Move a poison message to the dead-letter queue if one message keeps failing.
- `restart_service` if consumers are stuck.

## Rollback
- Scale consumers back once lag is cleared.
