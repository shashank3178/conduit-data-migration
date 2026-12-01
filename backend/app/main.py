from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import (
    analytics,
    connections,
    database_metrics,
    discovery,
    health,
    migration_plans,
    migration_runs,
    projects,
    users,
)
from app.core.config import settings
from app.db.migrations import ensure_database_schema


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_database_schema()
    yield

app = FastAPI(
    title=settings.app_name,
    version="0.6.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api/v1")
app.include_router(analytics.router, prefix="/api/v1")
app.include_router(database_metrics.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(projects.router, prefix="/api/v1")
app.include_router(connections.router, prefix="/api/v1")
app.include_router(discovery.router, prefix="/api/v1")
app.include_router(migration_plans.router, prefix="/api/v1")
app.include_router(migration_runs.router, prefix="/api/v1")


@app.get("/")
def root():
    return {
        "application": "Conduit",
        "version": "0.6.0",
        "docs": "/docs",
    }
