"""Clear answers for requests that cannot be served.

FastAPI's own answers fail when a refusal holds something JSON cannot carry (a
date, "NaN", half a character), and a database error for an impossible value is
unhandled. Both reached the page as "Internal Server Error", which hides the
reason.
"""
from __future__ import annotations

import logging
import math
from decimal import InvalidOperation

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import DataError, NoResultFound
from starlette.exceptions import HTTPException

logger = logging.getLogger(__name__)


def json_safe(value):
    """The same value with everything JSON cannot hold turned into text."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {json_safe(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def _answer(status: int, detail, headers=None) -> Response:
    return JSONResponse({"detail": json_safe(jsonable_encoder(detail))}, status_code=status, headers=headers)


async def _refused(_request: Request, exc: HTTPException) -> Response:
    if exc.status_code in {204, 304} or exc.status_code < 200:
        return Response(status_code=exc.status_code, headers=exc.headers)
    return _answer(exc.status_code, exc.detail, exc.headers)


async def _wrong_request(_request: Request, exc: RequestValidationError) -> Response:
    return _answer(422, exc.errors())


async def _impossible_value(request: Request, exc: Exception) -> Response:
    # The driver's text holds the whole statement: it goes to the log, not to the page.
    logger.warning("Impossible value: %s %s", request.method, request.url.path, exc_info=exc)
    return _answer(422, "A value is too long, too large, or holds a character that cannot be stored.")


async def _unknown_record(request: Request, exc: NoResultFound) -> Response:
    logger.warning("Record not found: %s %s", request.method, request.url.path, exc_info=exc)
    return _answer(404, "There is no such record.")


def install_error_answers(app: FastAPI) -> None:
    app.add_exception_handler(HTTPException, _refused)
    app.add_exception_handler(RequestValidationError, _wrong_request)
    # A text with half a character, and a price too large to round, fail before the database sees them.
    for kind in (DataError, UnicodeEncodeError, InvalidOperation):
        app.add_exception_handler(kind, _impossible_value)
    app.add_exception_handler(NoResultFound, _unknown_record)
