"""Polar API client (plain httpx; never called from tests: they pass an ``httpx.MockTransport``).

Paths checked against https://polar.sh/docs/api-reference (2026-12): ``POST /checkouts/``, ``POST /customer-sessions/``,
``GET`` / ``PATCH /subscriptions/{id}`` (the update accepts ``seats`` + ``proration_behavior``,
``cancel_at_period_end``, or ``product_id`` + ``proration_behavior`` for a plan change), ``DELETE
/subscriptions/{id}`` (revoke: ends it at once), ``POST /products/``, ``POST /discounts/``.
"""

from __future__ import annotations

import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

BASE_URLS = {"sandbox": "https://sandbox-api.polar.sh/v1", "production": "https://api.polar.sh/v1"}
TIMEOUT_SECONDS = 15.0
CHARGE_TIMEOUT_SECONDS = 40.0  # calls that charge a card before they answer
CREDIT_KEY = "aa_upgrade_credit"  # discount metadata: the unused time of the plan an upgrade replaced


def has_credit(fresh: dict) -> bool:
    """Whether an upgrade credit of ours is (still) attached to this subscription."""
    discount = fresh.get("discount")
    return isinstance(discount, dict) and bool((discount.get("metadata") or {}).get(CREDIT_KEY))


class PolarUnavailable(Exception):
    """Polar can't be used right now (worth retrying): a transport error, a 5xx, a 429 (rate limited), a 401 (bad
    token) or an answer that isn't JSON. ``status`` is the HTTP status when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class PolarRejected(PolarUnavailable):
    """Polar refused the request (any other 4xx): retrying the same request won't help."""

    def __init__(self, status: int, path: str) -> None:
        super().__init__(f"Polar refused {path} ({status})", status)


class PolarClient:
    def __init__(self, token: str, server: str = "sandbox", transport: httpx.AsyncBaseTransport | None = None):
        if server not in BASE_URLS:
            raise ValueError(f"Unknown Polar server {server!r}")
        self.token, self.base_url, self.transport = token, BASE_URLS[server], transport

    async def _call(self, method: str, path: str, body: dict | None = None,
                    timeout: float = TIMEOUT_SECONDS) -> dict:
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=timeout, transport=self.transport,
                                         headers={"Authorization": f"Bearer {self.token}",
                                                  "Accept": "application/json"}) as http:
                resp = await http.request(method, path, json=body)
        except httpx.HTTPError as e:
            logger.warning("polar.transport_error method=%s path=%s error=%s", method, path, type(e).__name__)
            raise PolarUnavailable(f"Polar unreachable ({type(e).__name__})") from e
        if resp.status_code in (401, 429) or resp.status_code >= 500:
            logger.warning("polar.unavailable method=%s path=%s status=%d", method, path, resp.status_code)
            raise PolarUnavailable(f"Polar answered {resp.status_code}", resp.status_code)
        if resp.status_code >= 400:
            logger.warning("polar.rejected method=%s path=%s status=%d", method, path, resp.status_code)
            raise PolarRejected(resp.status_code, path)
        try:
            data = resp.json()
        except ValueError as e:
            raise PolarUnavailable("Polar answered with something that isn't JSON") from e
        if not isinstance(data, dict):
            raise PolarUnavailable("Polar answered with something unexpected")
        return data

    @staticmethod
    def _field(data: dict, key: str) -> str:
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise PolarUnavailable(f"Polar's answer has no {key}")
        return value

    async def create_checkout(self, products: list[str], external_customer_id: str, metadata: dict,
                              success_url: str, seats: int | None = None, customer_email: str | None = None) -> str:
        body: dict = {"products": list(products), "external_customer_id": external_customer_id,
                      "metadata": {str(k): str(v) for k, v in metadata.items()}, "success_url": success_url}
        if seats is not None:
            body["seats"] = int(seats)
        if customer_email:
            body["customer_email"] = customer_email
        return self._field(await self._call("POST", "/checkouts/", body), "url")

    async def create_credit(self, cents: int, product_id: str, ends_at: str, metadata: dict) -> str:
        """A one-time, single-use USD discount without a code (nobody can type it), for one product."""
        return self._field(await self._call("POST", "/discounts/", {
            "type": "fixed", "duration": "once", "name": "Unused time on your current plan",
            "amounts": {"usd": int(cents)}, "products": [product_id], "max_redemptions": 1, "ends_at": ends_at,
            "metadata": metadata}), "id")

    async def customer_portal(self, external_customer_id: str, return_url: str) -> str:
        data = await self._call("POST", "/customer-sessions/",
                                {"external_customer_id": external_customer_id, "return_url": return_url})
        return self._field(data, "customer_portal_url")

    async def get_subscription(self, subscription_id: str) -> dict:
        return await self._call("GET", f"/subscriptions/{_safe(subscription_id)}")

    async def update_seats(self, subscription_id: str, seats: int, charge_now: bool = False) -> dict:
        """Change the seat count: the difference for the days left is charged now (402 = card declined) or goes on
        the next bill. A scheduled product change stays."""
        return await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}",
                                {"seats": int(seats), "proration_behavior": "invoice" if charge_now else "prorate"},
                                CHARGE_TIMEOUT_SECONDS)

    async def cancel_at_period_end(self, subscription_id: str, flag: bool) -> dict:
        return await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}",
                                {"cancel_at_period_end": bool(flag)})

    async def revoke(self, subscription_id: str) -> None:
        """End a subscription at once (`DELETE`). One already revoked (403) is done; one locked by a pending update
        (409) is worth retrying."""
        try:
            await self._call("DELETE", f"/subscriptions/{_safe(subscription_id)}")
        except PolarRejected as e:
            if e.status == 409:
                raise PolarUnavailable("Polar is still updating the subscription", 409) from e
            if e.status != 403:
                raise

    async def schedule_product(self, subscription_id: str, product_id: str) -> dict:
        """Change the product when the current period ends; nothing is charged or credited now. Polar answers with
        `pending_update`, replaces an earlier one, and leaves `modified_at` as it was."""
        return await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}",
                                {"product_id": product_id, "proration_behavior": "next_period"})

    async def clear_scheduled(self, subscription_id: str) -> None:
        """Drop a scheduled change. 422 = there is none any more."""
        try:
            await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}", {"pending_update": None})
        except PolarRejected as e:
            if e.status != 422:
                raise

    async def upgrade_product(self, subscription_id: str, product_id: str, discount_id: str | None) -> dict:
        """Charge the full new price now (less the discount) and restart the billing date. 402 = card declined."""
        body = {"product_id": product_id, "proration_behavior": "reset", "discount_id": discount_id}
        return await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}", body, CHARGE_TIMEOUT_SECONDS)

    async def reset_seats(self, subscription_id: str, seats: int) -> dict:
        """Charge all `seats` now (less the attached discount) and restart the billing date."""
        return await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}",
                                {"seats": int(seats), "proration_behavior": "reset"}, CHARGE_TIMEOUT_SECONDS)

    async def set_discount(self, subscription_id: str, discount_id: str | None) -> dict:
        return await self._call("PATCH", f"/subscriptions/{_safe(subscription_id)}", {"discount_id": discount_id})

    async def create_product(self, body: dict) -> dict:
        """Used only by ``scripts.polar_setup`` (run by a person)."""
        return await self._call("POST", "/products/", body)


def _safe(subscription_id: str) -> str:
    """An id from Polar or our row, never a path: refuse anything but letters, digits, - and _."""
    if not subscription_id or not all(c.isalnum() or c in "-_" for c in subscription_id):
        raise PolarRejected(400, "/subscriptions/{id}")
    return subscription_id


def configured() -> bool:
    return bool(settings.polar_access_token)


def sandbox_in_production() -> bool:
    return settings.environment == "production" and settings.polar_server == "sandbox"


def firm_allowed(firm_id) -> bool:
    """Whether this firm may use Polar billing: always, except while the sandbox runs in production, when only the
    firms in `POLAR_SANDBOX_FIRMS` may (a sandbox payment is fake money, so it must never hand out real limits)."""
    if not sandbox_in_production():
        return True
    allowed = {part.strip().lower() for part in settings.polar_sandbox_firms.split(",") if part.strip()}
    return str(firm_id).lower() in allowed


def configured_for(firm_id) -> bool:
    return configured() and firm_allowed(firm_id)


def get_client() -> PolarClient:
    """The configured client (callers check ``configured()`` first)."""
    return PolarClient(settings.polar_access_token, settings.polar_server)
