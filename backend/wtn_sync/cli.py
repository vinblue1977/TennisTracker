"""Scheduled WTN sync, run by GitHub Actions (ITF's Cloudflare blocks AWS IPs, so the Lambda can't fetch).

Usage, from backend/ with AWS credentials:
  TABLE_NAME=... VAPID_KEY_PARAM=... VAPID_SUBJECT=... [WTN_USER=<user>] python -m wtn_sync.cli
Exits 1 if any user failed. The Actions log is public, so it prints counts only, never user ids.
"""

import os
import sys
from collections import Counter

import boto3

from wtn_sync.handler import _one, profiles, sync_user


def main() -> int:
    table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])  # pyright: ignore[reportAttributeAccessIssue]
    only = os.environ.get("WTN_USER", "")  # set by "Sync now": that user only
    results = [sync_user(table, profile) for profile in (_one(table, only) if only else profiles(table))]
    print(f"synced {len(results)} profile(s): {dict(Counter(r['status'] for r in results))}")
    return 1 if any(r["status"] != "ok" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
