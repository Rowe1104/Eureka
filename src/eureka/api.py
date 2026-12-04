"""FastAPI composition root."""

from fastapi import FastAPI

app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)


@app.get("/healthz")
def health() -> dict[str, str]:
    """Report API process liveness."""
    return {"status": "ok"}
