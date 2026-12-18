"""
Purge recruiting data past the retention period.

    python -m app.jobs.purge_recruiting            # uses RECRUITING_RETENTION_DAYS
    python -m app.jobs.purge_recruiting --dry-run  # only report what would be purged
    python -m app.jobs.purge_recruiting --days 365

Run it once a day from cron or a systemd timer, from the backend directory, with
the same .env as the API. Start the API at least once after upgrading first, so
the schema sync has added the columns this job uses.
"""
import argparse
import asyncio
import json
import sys

from app.config import settings
from app.database import AsyncSessionLocal
from app.services.retention import purge


async def main(days: int, dry_run: bool) -> dict:
    async with AsyncSessionLocal() as db:
        result = await purge(db, days, dry_run=dry_run)
        if not dry_run:
            await db.commit()
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--days", type=int, default=settings.recruiting_retention_days,
                        help="retention period in days (default: RECRUITING_RETENTION_DAYS; 0 disables purging)")
    parser.add_argument("--dry-run", action="store_true", help="report counts without changing anything")
    args = parser.parse_args()
    if args.days <= 0:
        print("Retention is disabled (RECRUITING_RETENTION_DAYS is 0); nothing was purged.")
        sys.exit(0)
    print(json.dumps(asyncio.run(main(args.days, args.dry_run)), indent=2))
