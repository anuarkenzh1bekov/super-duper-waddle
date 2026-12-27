"""The route class of the api."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute
from psycopg import errors as pg_errors

log = logging.getLogger("af.api")
PAUSES = (0.05, 0.25)


class RepeatingRoute(APIRoute):
    """Repeats a request whose transaction Postgres broke off in favour of another one (a deadlock, a serialization failure).

    Nothing of such a transaction is kept, and Postgres itself asks for the repetition. The locks are taken in one order, so
    this is for the case that somebody breaks it; without it a user would see an error for something that works at once."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def repeating(request: Request) -> Response:
            for pause in PAUSES:
                try:
                    return await handler(request)
                except (pg_errors.DeadlockDetected, pg_errors.SerializationFailure) as e:
                    log.warning("%s %s is repeated: the database stopped its transaction in favour of another one",
                                request.method, self.path, exc_info=e)
                    await asyncio.sleep(pause)
            return await handler(request)

        return repeating
