"""ASGI entrypoint.

Kept at the repository root so the required ``uvicorn main:app`` command works
while the implementation lives in the :mod:`nightwatch` package.
"""

from nightwatch.main import app

__all__ = ["app"]
