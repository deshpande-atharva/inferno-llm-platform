"""Gateway service entry point: `uvicorn main:app` (unchanged from the course core).

The professor's single-file gateway was split into the `app` package in
Phase 3a; the /v1/chat contract is unchanged (pinned by tests/test_contract.py).
See app/routes.py for the request path."""

from app.routes import create_app

app = create_app()
