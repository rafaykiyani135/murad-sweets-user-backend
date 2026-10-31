from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.api.v1.router import api_router
from app.db.base import Base
from app.db.session import engine

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions: Import all models to register them on Base.metadata
    from app.models.category import Category
    from app.models.product import Product, ProductOption, CustomBoxRule
    from app.models.customer import Customer
    from app.models.order import Order, OrderItem
    from app.models.inquiry import Inquiry
    from app.models.admin_user import AdminUser
    from app.models.setting import AppSetting
    
    # Auto-create tables for development convenience
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        
    yield
    # Shutdown actions (if any)

app = FastAPI(
    title="Murad Sweets API",
    description="Python FastAPI backend serving as the single source of truth for the Murad Sweets application.",
    version="1.0.0",
    lifespan=lifespan
)

# CORS configuration — fully driven by .env CORS_ORIGINS and FRONTEND_ORIGIN
cors_options = {
    "allow_origins": settings.cors_origins_list,
    "allow_credentials": True,
    "allow_methods": ["*"],
    "allow_headers": ["*"],
}

if settings.APP_ENV != "production":
    # In development the browser may be opened via localhost, 127.0.0.1, [::1]
    # or the LAN address Next.js prints as "Network". Those origins are not in
    # CORS_ORIGINS, so without this the preflight returns 400 and the browser
    # reports axios "Network Error".
    cors_options["allow_origin_regex"] = (
        r"^https?://("
        r"localhost|127\.0\.0\.1|\[::1\]"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
        r")(:\d+)?$"
    )

app.add_middleware(CORSMiddleware, **cors_options)

@app.get("/")
async def root():
    return {
        "status": "healthy",
        "app": "Murad Sweets API",
        "documentation": "/docs"
    }

@app.get("/health")
async def health():
    return {"status": "healthy"}


# Register all API endpoints
app.include_router(api_router, prefix="/api/v1")
