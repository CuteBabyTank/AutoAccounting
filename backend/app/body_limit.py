"""Bound streamed request bodies before handing bytes to the body parser."""

from collections.abc import Awaitable, Callable
import re


Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]


class _BodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    def __init__(self, app, max_bytes: int, multipart_max_bytes: int,
                 route_limits: tuple[tuple, ...] = (),
                 authorized: Callable[[str], bool] | None = None) -> None:
        self.app = app
        # Route allowances above max_bytes need a signature-valid bearer token (or the inbound mail secret): an
        # anonymous request is otherwise received and parsed in full before the route's own authentication rejects
        # it. A row may end with ``public=True`` (an anonymous page's upload): its allowance needs no token.
        self.authorized = authorized
        self.max_bytes = max_bytes
        self.multipart_max_bytes = multipart_max_bytes
        self.route_limits = [(row[0], re.compile(row[1]), row[2], row[3], bool(row[4]) if len(row) > 4 else False)
                             for row in route_limits]

    async def __call__(self, scope: dict, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Starlette reads the first Content-Type; refuse duplicates so the limit and the parser agree.
        types = [v for k, v in scope.get("headers", []) if k.lower() == b"content-type"]
        if len(types) > 1:
            body = b'{"detail":"Duplicate Content-Type header"}'
            await send({"type": "http.response.start", "status": 400, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        multipart = (types[0] if types else b"").lower().startswith(b"multipart/form-data")
        limit = self.multipart_max_bytes if multipart else self.max_bytes
        public = False
        for method, path, is_multipart, allowance, is_public in self.route_limits:
            if (scope.get("method") == method and multipart == is_multipart
                    and path.fullmatch(scope.get("path", ""))):
                limit, public = allowance, is_public
                break
        if limit > self.max_bytes and not public and self.authorized is not None:
            auth = next((v for k, v in scope.get("headers", []) if k.lower() == b"authorization"), b"")
            if not self.authorized(auth.decode("latin-1")):
                limit = self.max_bytes
        received = 0
        exceeded = rejected = started = False

        async def reject() -> None:
            nonlocal rejected
            if rejected:
                return
            if started:
                raise _BodyTooLarge()  # a streaming response has already sent its status
            rejected = True
            detail = (f"Upload too large: drop up to {limit // (1024 * 1024)} MB at a time" if multipart
                      else f"Request body too large (max {limit // (1024 * 1024)} MB)")
            body = ('{"detail":"%s"}' % detail).encode()
            await send({"type": "http.response.start", "status": 413, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})

        async def limited_receive() -> dict:
            nonlocal received, exceeded
            if exceeded:
                raise _BodyTooLarge()
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge()
            return message

        async def limited_send(message: dict) -> None:
            nonlocal started
            # Some parsers turn receive errors into 400s; keep the actual 413.
            if exceeded:
                await reject()
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, limited_send)
        except Exception:
            if not exceeded:
                raise
            await reject()

