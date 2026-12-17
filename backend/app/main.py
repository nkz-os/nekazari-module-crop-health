"""
Crop Health Module — FastAPI Application

Main entry point. Lifespan manages Redis connection.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware

from app.auth import ensure_signature_enforced
from app.config import get_settings
from app.api import router as api_router
from app.services.prediction_log import close_prediction_log, get_prediction_log
from app.services.redis_state import RedisState

logger = logging.getLogger(__name__)

# Module-level reference so API handlers can access it
_redis_state: RedisState | None = None


def get_redis_state() -> RedisState:
    """Dependency: get the Redis state client."""
    if _redis_state is None:
        raise RuntimeError("Redis not initialised — app not fully started")
    return _redis_state


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: connect/disconnect Redis."""
    global _redis_state
    settings = get_settings()

    # Configure structured logging
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )

    logger.info(
        "%s v%s starting — prefix=%s debug=%s",
        settings.app_name,
        settings.app_version,
        settings.api_prefix,
        settings.debug,
    )
    ensure_signature_enforced()

    # Prediction log: logs CRITICAL when no database URL is set; the service runs on
    get_prediction_log()

    _redis_state = await RedisState.create()

    yield

    # Cleanup
    try:
        await close_prediction_log()
    except Exception:
        logger.exception("prediction_log pool close failed")
    if _redis_state:
        await _redis_state.close()
    logger.info("%s shut down", settings.app_name)


def create_app() -> FastAPI:
    """Application factory."""
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Crop Health Engine — Async biophysical inference for Nekazari Platform",
        docs_url=f"{settings.api_prefix}/docs",
        redoc_url=f"{settings.api_prefix}/redoc",
        openapi_url=f"{settings.api_prefix}/openapi.json",
        lifespan=lifespan,
    )

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Health check (root level for K8s probes)
    @app.get("/health")
    async def health_check():
        redis_health = {}
        if _redis_state:
            redis_health = await _redis_state.health_check()
        return {
            "status": "healthy",
            "service": settings.app_name,
            "version": settings.app_version,
            **redis_health,
        }

    # Startup probe only: Kubernetes stops asking after the first success, so a later Redis
    # outage never takes the pod out of service.
    @app.get("/health/startup")
    async def startup_check(response: Response):
        redis = (await _redis_state.health_check())["redis"] if _redis_state else "not_connected"
        if redis != "connected":
            response.status_code = 503
        return {"redis": redis}

    # API routes
    app.include_router(api_router, prefix=settings.api_prefix)

    return app


# Create application instance
app = create_app()
