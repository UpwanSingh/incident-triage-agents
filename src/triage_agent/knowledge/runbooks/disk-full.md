# Disk full / no space left on device
tags: disk full, no space left on device, ENOSPC, volume, inode

## Symptoms
- "No space left on device", writes fail, databases go read-only.

## Diagnosis
1. `df -h` and `df -i` (inodes can run out too).
2. Find the largest directories: `du -xh / | sort -h | tail`.
3. Usual culprits: logs without rotation, temp files, old container images.

## Remediation
- `clear_disk` of rotated logs and temp files (safe paths only: /var/log/*.gz, /tmp).
- `expand_volume` if usage is legitimate growth.
- Fix log rotation so it does not recur.

## Rollback
- Volume expansion cannot be undone; plan it.
