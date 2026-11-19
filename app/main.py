from fastapi import FastAPI, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.openapi.docs import get_swagger_ui_html
from app.config.settings import settings
from app.config.database import ensure_postgis_extension, create_all_tables
from app.routes.v1 import api_v1_router
import logging

logging.basicConfig(level=logging.INFO if not settings.DEBUG else logging.DEBUG)
logger = logging.getLogger("geoserver_service")

app = FastAPI(
    title="GeoServer Microservice API",
    description="Layanan mikro terisolasi untuk integrasi GeoServer, ingest data spasial PostGIS, dan API Key Management mandiri",
    version="2.0.0",
    docs_url="/docs" if settings.ENABLE_DOCS else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.ENABLE_DOCS else None
)

# CORS (Model Opsi A: Izinkan semua origin via X-API-Key authentication)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup_event():
    logger.info("Initializing GeoServer Microservice v2.0...")
    try:
        ensure_postgis_extension()
        create_all_tables()
        from sqlalchemy import text
        from .config.database import engine
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS quota_bytes BIGINT DEFAULT 524288000;"))
    except Exception as e:
        logger.warning(f"Could not connect or initialize tables on startup: {e}")

    try:
        from sqlalchemy import text
        from .config.database import engine
        with engine.begin() as conn:
            conn.execute(text("UPDATE ingest_jobs SET status = 'FAILED', error_message = 'Job terminated unexpectedly due to service restart.' WHERE status IN ('QUEUED', 'RUNNING');"))
        logger.info("Stale ingest jobs marked as failed on startup.")
    except Exception as e:
        logger.warning(f"Could not update stale ingest jobs: {e}")

    try:
        from .clients.geoserver_client import geoserver_client
        assets_folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
        geoserver_client.sync_svg_assets(assets_folder)
        logger.info("SVG style assets synchronized to GeoServer global and workspace resource stores.")
    except Exception as e:
        logger.warning(f"Could not synchronize SVG assets to GeoServer: {e}")

# 1. Mount official V1 API Router
app.include_router(api_v1_router)

# Mount Static Assets (SVG icons for vector styling)
import os
from fastapi.staticfiles import StaticFiles
ASSETS_DIR = os.path.join(os.path.dirname(__file__), "assets")
os.makedirs(ASSETS_DIR, exist_ok=True)
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")

# 2. Dedicated Swagger UI and OpenAPI Schema for v1
@app.get("/api/v1/openapi.json", include_in_schema=False)
def get_v1_openapi():
    full_schema = get_openapi(
        title="GeoServer Microservice API - v1",
        version="1.0.0",
        description="Spesifikasi resmi API v1 untuk GeoServer Microservice dan Spatial Data Management",
        routes=app.routes
    )
    v1_paths = {p: item for p, item in full_schema.get("paths", {}).items() if p.startswith("/api/v1")}
    full_schema["paths"] = v1_paths
    return JSONResponse(full_schema)

@app.get("/api/v1/docs", include_in_schema=False)
def get_v1_docs():
    return get_swagger_ui_html(
        openapi_url="/api/v1/openapi.json",
        title="GeoServer Microservice API v1 Documentation"
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT, reload=settings.DEBUG)
