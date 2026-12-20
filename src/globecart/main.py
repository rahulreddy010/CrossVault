import hashlib
import hmac
import mimetypes
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from card_network import network
from card_network.contracts import PaymentError
from crossvault.core.config import get_settings
from crossvault.core.database import get_db
from crossvault.core.models import CartItem, Merchant, Order, OrderItem, Product, ShopUser
from crossvault.core.security import get_csrf_token, validate_csrf_token
from crossvault.core.web import set_security_headers
from crossvault.core.web_auth import make_auth_router

ROOT = Path(__file__).resolve().parent
# Some Windows MIME registries serve WebP files as generic downloads.
mimetypes.add_type("image/webp", ".webp")
settings = get_settings()
app = FastAPI(title="GlobeCart")
# Cookies are shared across localhost ports. Use a distinct signer and identity field.
app.add_middleware(
    SessionMiddleware, session_cookie="globecart_session",
    secret_key=hmac.digest(settings.secret_key.encode(), b"globecart/session/v1", "sha256").hex(),
    max_age=28800, same_site="lax", https_only=settings.app_env.lower() == "production",
)
app.state.image_sources = "https://image.cdn.shpy.in https://cdn.beebom.com https://media-ik.croma.com"
app.middleware("http")(set_security_headers)
app.mount("/static", StaticFiles(directory=ROOT.parent / "crossvault" / "static"), name="static")
app.mount("/assets", StaticFiles(directory=ROOT / "static"), name="assets")
templates = Jinja2Templates(directory=ROOT / "templates")
templates.env.globals["bank_url"] = settings.bank_url
COUNTRIES = {"IN": "India", "US": "United States", "GB": "United Kingdom", "JP": "Japan"}
templates.env.filters["country"] = lambda code: COUNTRIES.get(code, code or "Unknown")
templates.env.filters["money"] = lambda n: f"{n:,.2f}"
def order_label(order, attempt):
    if order.status != "open":
        return order.status.title()
    if not attempt:
        return "Awaiting payment"
    return {
        "otp_required": "Bank OTP required",
        "retry_allowed": "Ready to retry",
        "approval_expired": "Approval expired",
        "approval_required": "Approval required",
        "insufficient_funds": "Insufficient funds",
        "received_by_bank": "Sent to Demo Bank",
        "withdrawn": "Request withdrawn",
        "delivery_failed": "Email delivery failed",
        "otp_expired": "OTP expired",
        "otp_locked": "OTP locked",
    }.get(attempt.reason, "Payment declined")


templates.env.globals["order_label"] = order_label
app.include_router(make_auth_router(templates, ShopUser, "shop_user_id", lambda user: "/"))


def shopper(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get("shop_user_id")
    if isinstance(uid, int):
        return db.scalar(select(ShopUser).where(ShopUser.id == uid, ShopUser.is_active))


def required(user=Depends(shopper)):
    if user is None:
        raise HTTPException(303, headers={"Location": "/login"})
    return user


def writer(request: Request, csrf_token: str = Form(...), user=Depends(required), db: Session = Depends(get_db)):
    validate_csrf_token(request, csrf_token)
    # Serialize cart and payment submissions for this shopper, including duplicate submissions.
    owner = db.scalar(select(ShopUser).where(ShopUser.id == user.id, ShopUser.is_active).with_for_update())
    if not owner:
        raise HTTPException(403)
    return owner


def page(request, name, user, **context):
    return templates.TemplateResponse(request=request, name=name + ".html", context={
        "user": user, "csrf_token": get_csrf_token(request), **context,
    })


@app.exception_handler(HTTPException)
async def explain(request, error):
    if error.status_code == 303:
        return RedirectResponse(error.headers["Location"], 303)
    return templates.TemplateResponse(request=request, name="error.html", status_code=error.status_code,
        headers=error.headers, context={"message": error.detail})


@app.get("/health")
def health():
    return {"status": "ok", "app": "GlobeCart"}


catalog = select(Product, Merchant).join(Merchant, Product.merchant_id == Merchant.id).where(
    Product.is_active, Merchant.is_active, Product.ships_from.is_not(None),
    Product.currency_code == Merchant.currency_code,
)


@app.get("/")
def home(request: Request, category: str = "", origin: str = "", acquiring: str = "",
         user=Depends(shopper), db: Session = Depends(get_db)):
    rows = db.execute(catalog.order_by(Product.name)).all()
    matches = [(p, m) for p, m in rows
               if (not category or p.category == category)
               and (not origin or (p.ships_from != "IN" if origin == "imports" else p.ships_from == origin))
               and (not acquiring or m.country_code == acquiring)]
    return page(request, "catalog", user, rows=matches, category=category, origin=origin, acquiring=acquiring,
                categories=sorted({p.category for p, _ in rows}),
                origins=sorted({p.ships_from for p, _ in rows}),
                markets=sorted({m.country_code for _, m in rows}))


@app.get("/products/{product_id}")
def detail(product_id: int, request: Request, user=Depends(shopper), db: Session = Depends(get_db)):
    row = db.execute(catalog.where(Product.id == product_id)).first()
    if not row:
        raise HTTPException(404, "This product is unavailable.")
    return page(request, "detail", user, product=row[0], merchant=row[1])


@app.post("/products/{product_id}/add")
def add(product_id: int, quantity: int = Form(1, ge=1, le=99), user=Depends(writer), db: Session = Depends(get_db)):
    if not db.execute(catalog.where(Product.id == product_id)).first():
        raise HTTPException(404, "This product is unavailable.")
    item = db.scalar(select(CartItem).where(CartItem.shop_user_id == user.id, CartItem.product_id == product_id))
    if item:
        if item.quantity + quantity > 99:
            raise HTTPException(400, "The maximum quantity per product is 99.")
        item.quantity += quantity
    else:
        db.add(CartItem(shop_user_id=user.id, product_id=product_id, quantity=quantity))
    db.commit()
    return RedirectResponse("/cart", 303)


@app.post("/cart/{item_id}")
def change(item_id: int, quantity: int = Form(..., ge=0, le=99), user=Depends(writer), db: Session = Depends(get_db)):
    item = db.scalar(select(CartItem).where(CartItem.shop_user_id == user.id, CartItem.id == item_id))
    if not item:
        raise HTTPException(404, "Cart item unavailable.")
    if quantity:
        item.quantity = quantity
    else:
        db.delete(item)
    db.commit()
    return RedirectResponse("/cart", 303)


def baskets(db, uid, merchant_id=None):
    query = (select(CartItem, Product, Merchant).join(Product, CartItem.product_id == Product.id)
             .outerjoin(Merchant, Merchant.id == Product.merchant_id)
             .where(CartItem.shop_user_id == uid).order_by(Product.id))
    if merchant_id is not None:
        query = query.where(Product.merchant_id == merchant_id).with_for_update(of=(CartItem, Product))
    groups = {}
    for item, product, merchant in db.execute(query):
        group = groups.setdefault(product.merchant_id, dict(merchant=merchant, lines=[], available=True))
        group["lines"].append((item, product))
        if not (merchant and merchant.is_active and product.is_active and product.ships_from
                and merchant.currency_code == product.currency_code):
            group["available"] = False
    for group in groups.values():
        lines = group["lines"]
        group["shipping"] = sum(i.quantity * p.shipping_cost for i, p in lines)
        group["total"] = group["shipping"] + sum(i.quantity * p.price for i, p in lines)
        snapshot = [(i.id, i.quantity, p.id, p.name, p.price, p.shipping_cost, p.currency_code,
                     p.merchant_id, p.ships_from) for i, p in lines]
        group["revision"] = hashlib.sha256(repr(snapshot).encode()).hexdigest()
    return groups


@app.get("/cart")
def cart(request: Request, user=Depends(required), db: Session = Depends(get_db)):
    return page(request, "cart", user, groups=baskets(db, user.id).values())


@app.post("/orders")
def create_order(merchant_id: int = Form(...), revision: str = Form(...),
                 user=Depends(writer), db: Session = Depends(get_db)):
    merchant = db.scalar(select(Merchant).where(Merchant.id == merchant_id, Merchant.is_active).with_for_update())
    group = baskets(db, user.id, merchant_id).get(merchant_id)
    if not merchant or not group or not group["available"] or group["revision"] != revision:
        raise HTTPException(409, "Your cart changed or the order was already saved. Review your cart and orders.")
    if not 0 < group["total"] < 10**10:
        raise HTTPException(400, "This order total is outside the demo range.")
    order = Order(shop_user_id=user.id, merchant_id=merchant.id, amount=group["total"],
                  currency_code=merchant.currency_code)
    db.add(order)
    db.flush()
    for item, product in group["lines"]:
        db.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                         quantity=item.quantity, unit_price=product.price, unit_shipping=product.shipping_cost,
                         ships_from=product.ships_from))
        db.delete(item)
    location = "/orders/" + order.public_id
    db.commit()
    return RedirectResponse(location, 303)


@app.get("/orders")
def orders(request: Request, user=Depends(required), db: Session = Depends(get_db)):
    network.refresh_expirations(db, user.id)
    rows = db.execute(select(Order, Merchant).join(Merchant).where(Order.shop_user_id == user.id)
                      .order_by(Order.id.desc())).all()
    return page(request, "orders", user, rows=rows, attempts=network.latest_for_orders(db, user.id))


@app.get("/orders/{reference}")
def receipt(reference: str, request: Request, user=Depends(required), db: Session = Depends(get_db)):
    network.refresh_expirations(db, user.id)
    order = db.scalar(select(Order).where(Order.public_id == reference, Order.shop_user_id == user.id))
    if not order:
        raise HTTPException(404, "Order unavailable.")
    lines = db.scalars(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)).all()
    merchant = db.get(Merchant, order.merchant_id)
    attempt = network.latest(db, user.id, reference)
    ticket = None
    if order.status == "open" and merchant.is_active and (not attempt or attempt.status == "declined"):
        ticket = network.checkout_ticket(order, merchant, attempt)
    return page(request, "receipt", user, order=order, merchant=merchant, lines=lines,
                attempt=attempt, ticket=ticket)


async def payment_fields(request: Request):
    # Never let validation errors echo submitted card data. Accept only the three
    # fields the form needs. Prices, ownership and bank decisions come from the server.
    form = await request.form()
    expected = {"csrf_token", "ticket", "card_number"}
    if set(form) != expected or any(len(form.getlist(k)) != 1 or not isinstance(form[k], str) for k in expected):
        raise HTTPException(400, "Invalid payment form. Reopen your order.")
    if len(form["card_number"]) > 32 or len(form["ticket"]) > 1024:
        raise HTTPException(400, "Check the fictional card number and reopen your order.")
    return form["ticket"], form["card_number"]


@app.post("/orders/{reference}/payment")
def request_payment(reference: str, user=Depends(writer), fields=Depends(payment_fields),
                    db: Session = Depends(get_db)):
    try:
        network.submit(db, user.id, reference, *fields)
    except PaymentError as error:
        raise HTTPException(409, str(error)) from None
    db.commit()
    return RedirectResponse("/orders/" + reference, 303)


@app.post("/orders/{reference}/payment/{attempt}/withdraw")
def withdraw_payment(reference: str, attempt: str, user=Depends(writer), db: Session = Depends(get_db)):
    try:
        network.withdraw(db, user.id, reference, attempt)
    except PaymentError as error:
        raise HTTPException(409, str(error)) from None
    db.commit()
    return RedirectResponse("/orders/" + reference, 303)
