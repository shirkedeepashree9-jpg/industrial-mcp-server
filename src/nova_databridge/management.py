"""Admin-only HTTP routes for audit inspection and Prometheus scraping."""

import asyncio
import sqlite3

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nova_databridge.observability import Observability, RequestSpan
from nova_databridge.security import Principal, SecurityController


NO_STORE = {"Cache-Control": "no-store"}


class Management:
    def __init__(
        self, security: SecurityController, observability: Observability
    ) -> None:
        self.security = security
        self.observability = observability

    def routes(self) -> list[Route]:
        return [
            Route("/metrics", self.metrics, methods=["GET"]),
            Route("/management/audit", self.audit, methods=["GET"]),
        ]

    async def metrics(self, request: Request) -> Response:
        principal = self.security.authenticate(request.headers)
        if principal is not None and "admin" in principal.roles:
            return Response(
                self.observability.prometheus(),
                media_type="text/plain; version=0.0.4",
                headers=NO_STORE,
            )
        async with self.observability.observe(self._span("metrics", principal)) as span:
            return self._denial(principal, span)

    async def audit(self, request: Request) -> Response:
        principal = self.security.authenticate(request.headers)
        async with self.observability.observe(
            self._span("audit_list", principal)
        ) as span:
            if principal is None or "admin" not in principal.roles:
                return self._denial(principal, span)
            span.authorization = "allowed"
            values = request.query_params.getlist("limit")
            value = values[0] if values else "50"
            if (
                len(values) > 1
                or len(value) > 3
                or not value.isascii()
                or not value.isdecimal()
                or not 1 <= int(value) <= 100
            ):
                span.fail("invalid_arguments")
                return self._error("invalid_arguments", 400, span)
            try:
                events = await asyncio.to_thread(
                    self.observability.store.latest, int(value)
                )
            except (sqlite3.Error, OSError):
                span.fail("audit_unavailable")
                return self._error("audit_unavailable", 503, span)
            span.succeed(len(events))
            return JSONResponse(
                {"request_id": span.request_id, "events": events}, headers=NO_STORE
            )

    @staticmethod
    def _span(operation: str, principal: Principal | None) -> RequestSpan:
        identity = principal.identity if principal is not None else None
        return RequestSpan("streamable_http", "management", operation, identity)

    @staticmethod
    def _denial(principal: Principal | None, span: RequestSpan) -> Response:
        span.fail("access_denied", rejected=True)
        headers = (
            NO_STORE | {"WWW-Authenticate": "Bearer"} if principal is None else NO_STORE
        )
        return Management._error(
            "access_denied", 401 if principal is None else 403, span, headers
        )

    @staticmethod
    def _error(
        code: str, status: int, span: RequestSpan, headers: dict[str, str] = NO_STORE
    ) -> Response:
        return JSONResponse(
            {"error": code, "request_id": span.request_id},
            status_code=status,
            headers=headers,
        )
