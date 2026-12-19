"""Plan catalogue seed (idempotent: existing rows, including admin edits, are never overwritten). Prices in USD cents."""

import json

_PRO = {"pages": 2000, "casper_tokens": 600000, "price_month_cents": 2500, "price_year_cents": 25000}
_MAX = {"pages": 10000, "casper_tokens": 3000000, "price_month_cents": 10000, "price_year_cents": 100000}

SEED_PLANS: list[dict] = [
    {"key": "trial", "name": "Trial", "kind": "personal", "price_month_cents": 0, "price_year_cents": 0,
     "pages": 1000, "casper_tokens": 600000, "seat_levels": None, "min_seats": 1, "max_seats": 1,
     "public": False, "sort": 0},
    {"key": "pro", "name": "Pro", "kind": "personal", **_PRO, "seat_levels": None,
     "min_seats": 1, "max_seats": 1, "public": True, "sort": 10},
    {"key": "max", "name": "Max", "kind": "personal", **_MAX, "seat_levels": None,
     "min_seats": 1, "max_seats": 1, "public": True, "sort": 20},
    {"key": "company", "name": "Company", "kind": "seats", "price_month_cents": 0, "price_year_cents": 0,
     "pages": 0, "casper_tokens": 0,
     "seat_levels": {"pro": {**_PRO, "price_month_cents": 2200, "price_year_cents": 22000},
                     "max": {**_MAX, "price_month_cents": 9000, "price_year_cents": 90000}},
     "min_seats": 2, "max_seats": None, "public": True, "sort": 30},
    # One-time price lives in price_month_cents.
    {"key": "pack", "name": "Page pack", "kind": "pack", "price_month_cents": 500, "price_year_cents": 0,
     "pages": 500, "casper_tokens": 0, "seat_levels": None, "min_seats": 1, "max_seats": None,
     "public": False, "sort": 40},
    # Admin-set limits; shown as "contact us". NEVER delete this row (archive plans instead): its first insert arms
    # the one-shot backfill that puts every existing firm on Custom (services/accounting/schema.py), so deleting it
    # would run that backfill again on the next start.
    {"key": "custom", "name": "Custom", "kind": "custom", "price_month_cents": 0, "price_year_cents": 0,
     "pages": 0, "casper_tokens": 0, "seat_levels": None, "min_seats": 1, "max_seats": None,
     "public": True, "sort": 50},
]


def _quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _insert(p: dict) -> str:
    levels = "NULL" if p["seat_levels"] is None else _quote(json.dumps(p["seat_levels"])) + "::jsonb"
    max_seats = "NULL" if p["max_seats"] is None else str(int(p["max_seats"]))
    return (
        "INSERT INTO plans (key, name, kind, price_month_cents, price_year_cents, pages, casper_tokens, "
        "seat_levels, min_seats, max_seats, public, sort) VALUES ("
        f"{_quote(p['key'])}, {_quote(p['name'])}, {_quote(p['kind'])}, {int(p['price_month_cents'])}, "
        f"{int(p['price_year_cents'])}, {int(p['pages'])}, {int(p['casper_tokens'])}, {levels}, "
        f"{int(p['min_seats'])}, {max_seats}, {'true' if p['public'] else 'false'}, {int(p['sort'])}) "
        "ON CONFLICT (key) DO NOTHING")


def custom_plan_insert() -> str:
    """The `custom` row's insert. Only the one-shot subscription backfill (schema.py) runs it, as a CTE."""
    return _insert(next(p for p in SEED_PLANS if p["key"] == "custom"))


def seed_statements() -> list[str]:
    """Every plan but `custom` (see custom_plan_insert)."""
    out = []
    for p in SEED_PLANS:
        if p["key"] == "custom":
            continue
        out.append(_insert(p))
    return out
