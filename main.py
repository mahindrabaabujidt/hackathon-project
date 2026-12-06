"""Root FastAPI ASGI entrypoint for TRACE (used by Vercel Zero-Config FastAPI and uvicorn main:app)."""

from echo.app import app  # noqa: F401
