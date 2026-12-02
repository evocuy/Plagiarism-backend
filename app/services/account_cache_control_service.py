"""Keep account-dependent API responses out of HTTP caches."""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


ACCOUNT_API_PREFIXES = ("/api/auth", "/api/documents", "/api/plagiarism", "/api/dashboard", "/api/support")


class AccountCacheControlMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not any(
            path == prefix or path.startswith(prefix + "/") for prefix in ACCOUNT_API_PREFIXES
        ):
            await self.app(scope, receive, send)
            return

        async def set_cache_control(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        await self.app(scope, receive, set_cache_control)
