"""REST API. Every run-scoped endpoint checks the caller's role and project access (see ``deps.get_run``)."""

from fastapi import APIRouter

from .routers import contract, datasets, executions, overview, reports, requirements, runs, standalone, synthetic, testing, transformations

router = APIRouter(prefix="/api")
for _module in (overview, runs, requirements, standalone, datasets, transformations, testing, executions, reports, synthetic, contract):
    router.include_router(_module.router)
