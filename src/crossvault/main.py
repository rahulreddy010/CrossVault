from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.sessions import SessionMiddleware

from crossvault.core.config import get_settings
from crossvault.core.database import engine
from crossvault.routes.admin import router as admin_router
from crossvault.routes.approvals import router as approvals_router
from crossvault.routes.auth import router as auth_router
from crossvault.routes.cards import router as cards_router
from crossvault.routes.customer import router as customer_router
from crossvault.core.web import set_security_headers
from crossvault.routes.payments import router as payments_router
from crossvault.routes.profile import router as profile_router
from crossvault.routes.security_activity import router as security_activity_router


BASE_DIR = Path(__file__).resolve().parent
settings = get_settings()

templates = Jinja2Templates(directory=BASE_DIR / "templates")


def home(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"app_name": settings.app_name},
    )


def health() -> dict[str, str]:
    return {"status": "ok", "app": settings.app_name}


def database_health() -> dict[str, str] | JSONResponse:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected"}
    except SQLAlchemyError:
        return JSONResponse(
            status_code=503,
            content={"status": "error", "database": "unavailable", "hint": "Check DATABASE_URL and the local PostgreSQL role/database."},
        )


def create_bank_app() -> FastAPI:
    bank = FastAPI(title=settings.app_name, version="0.1.0")
    bank.add_middleware(
        SessionMiddleware, secret_key=settings.secret_key, session_cookie="crossvault_session",
        max_age=60 * 60 * 8, same_site="lax", https_only=settings.app_env.lower() == "production",
    )
    bank.middleware("http")(set_security_headers)
    bank.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    bank.add_api_route("/", home, response_class=HTMLResponse)
    bank.add_api_route("/health", health)
    bank.add_api_route("/health/database", database_health, response_model=None)
    for router in (auth_router, approvals_router, cards_router, customer_router, profile_router,
                   security_activity_router, payments_router, admin_router):
        bank.include_router(router)
    return bank


app = create_bank_app()


@app.get("/shop")
def storefront():
    return RedirectResponse(settings.shop_url.rstrip("/") + "/", status_code=303)


@app.get("/shop/products/{product_id}")
def storefront_product(product_id: int):
    return RedirectResponse(f"{settings.shop_url.rstrip('/')}/products/{product_id}", status_code=303)


@app.get("/shop/cart")
@app.get("/checkout")
def storefront_cart():
    return RedirectResponse(settings.shop_url.rstrip("/") + "/cart", status_code=303)
