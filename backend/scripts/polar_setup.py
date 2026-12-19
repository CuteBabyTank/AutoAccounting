"""Create the Polar products for the plan catalogue and write their ids to `plans.polar_product_ids`.

Run once per environment, by a person: python -m scripts.polar_setup --server sandbox|production [--dry-run]
Uses POLAR_ACCESS_TOKEN. Nine products: Pro and Max (month / year), Company Pro seat and Company Max seat (seat-based,
month / year) and the Page pack (one-time). Prices come from the `plans` rows (USD cents). Refuses when any of these
plans already has product ids, so it never creates duplicates (after a failure part-way, the ids created so far are
written: finish the rest by hand); `--dry-run` prints the product bodies only.
"""

import argparse
import asyncio
import json
import sys

from sqlalchemy import select

from app.config import settings
from app.database import async_session
from app.models.plans import Plan
from app.services.polar.client import PolarClient

PLAN_KEYS = ("pro", "max", "company", "pack")
_LABEL = {"month": "monthly", "year": "yearly"}


def _fixed(cents: int) -> list[dict]:
    return [{"amount_type": "fixed", "price_amount": int(cents), "price_currency": "usd"}]


def _per_seat(cents: int) -> list[dict]:
    return [{"amount_type": "seat_based", "price_currency": "usd", "seat_tiers": {
        "seat_tier_type": "volume", "tiers": [{"min_seats": 1, "max_seats": None, "price_per_seat": int(cents)}]}}]


def product_bodies(plans: dict[str, Plan]) -> list[tuple[tuple[str, ...], dict]]:
    """(where the id goes in `polar_product_ids`: plan key, then the path, body) for each of the nine products."""
    out: list[tuple[tuple[str, ...], dict]] = []
    for key in ("pro", "max"):
        p = plans[key]
        for interval, cents in (("month", p.price_month_cents), ("year", p.price_year_cents)):
            out.append(((key, interval), {"name": f"AutoAccounting {p.name} ({_LABEL[interval]})",
                                          "recurring_interval": interval, "prices": _fixed(cents)}))
    company = plans["company"]
    for level in ("pro", "max"):
        lvl = (company.seat_levels or {})[level]
        for interval, cents in (("month", lvl["price_month_cents"]), ("year", lvl["price_year_cents"])):
            out.append((("company", level, interval), {
                "name": f"AutoAccounting Company {level.capitalize()} seat ({_LABEL[interval]})",
                "recurring_interval": interval, "prices": _per_seat(cents)}))
    pack = plans["pack"]
    out.append((("pack", "once"), {"name": f"AutoAccounting {pack.name} ({pack.pages} pages)",
                                   "recurring_interval": None, "prices": _fixed(pack.price_month_cents)}))
    return out


def place(ids: dict[str, dict], where: tuple[str, ...], product_id: str) -> None:
    node = ids.setdefault(where[0], {})
    for part in where[1:-1]:
        node = node.setdefault(part, {})
    node[where[-1]] = product_id


async def run(server: str, dry_run: bool) -> int:
    async with async_session() as db:
        plans = {p.key: p for p in (await db.execute(select(Plan).where(Plan.key.in_(PLAN_KEYS)))).scalars().all()}
        missing = [k for k in PLAN_KEYS if k not in plans]
        if missing:
            print(f"missing plans: {', '.join(missing)}", file=sys.stderr)
            return 2
        already = [k for k in PLAN_KEYS if plans[k].polar_product_ids]
        if already:
            print(f"refusing: product ids already set for {', '.join(already)}", file=sys.stderr)
            return 2
        bodies = product_bodies(plans)
        if dry_run:
            for where, body in bodies:
                print(".".join(where), json.dumps(body))
            return 0
        if not settings.polar_access_token:
            print("POLAR_ACCESS_TOKEN is not set", file=sys.stderr)
            return 2
        client = PolarClient(settings.polar_access_token, server)
        ids: dict[str, dict] = {}
        try:
            for where, body in bodies:
                created = await client.create_product(body)
                place(ids, where, str(created["id"]))
                print(".".join(where), created["id"])
        finally:
            # Whatever was created is written, even after a failure: a re-run then refuses instead of duplicating.
            for key, value in ids.items():
                plans[key].polar_product_ids = value
            if ids:
                await db.commit()
    print("product ids written to plans.polar_product_ids")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", choices=("sandbox", "production"), required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.server != settings.polar_server:
        print(f"refusing: --server {args.server} but POLAR_SERVER is {settings.polar_server}", file=sys.stderr)
        return 2
    return asyncio.run(run(args.server, args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
