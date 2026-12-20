from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import get_current_user
from crossvault.core.models import CartItem, Product, User
from crossvault.core.security import get_csrf_token, validate_csrf_token


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter(prefix="/shop")
MAX_CART_QUANTITY = 99


def _optional_user(request: Request, db: Session) -> User | None:
    user_id = request.session.get("user_id")
    if not isinstance(user_id, int):
        return None
    user = db.get(User, user_id)
    return user if user is not None and user.is_active else None


def _cart_count(db: Session, user: User | None) -> int:
    if user is None:
        return 0
    return db.scalar(select(func.coalesce(func.sum(CartItem.quantity), 0)).where(CartItem.customer_id == user.id)) or 0


def _shared_context(request: Request, db: Session, user: User | None) -> dict:
    return {
        "user": user,
        "csrf_token": get_csrf_token(request),
        "cart_count": _cart_count(db, user),
    }


@router.get("", response_class=HTMLResponse, name="shop")
def shop_home(
    request: Request,
    category: str | None = Query(default=None, max_length=80),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    categories = db.scalars(select(Product.category).where(Product.is_active.is_(True)).distinct().order_by(Product.category)).all()
    query = select(Product).where(Product.is_active.is_(True)).order_by(Product.category, Product.name)
    if category:
        query = query.where(Product.category == category)
    products = db.scalars(query).all()
    user = _optional_user(request, db)
    return TEMPLATES.TemplateResponse(
        request=request,
        name="shop/index.html",
        context={
            **_shared_context(request, db, user),
            "products": products,
            "categories": categories,
            "selected_category": category,
        },
    )


@router.get("/products/{product_id}", response_class=HTMLResponse, name="product_detail")
def product_detail(product_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    product = db.scalar(select(Product).where(Product.id == product_id, Product.is_active.is_(True)))
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    user = _optional_user(request, db)
    return TEMPLATES.TemplateResponse(
        request=request,
        name="shop/detail.html",
        context={**_shared_context(request, db, user), "product": product},
    )


@router.post("/products/{product_id}/add")
def add_to_cart(
    product_id: int,
    request: Request,
    quantity: int = Form(default=1),
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    if quantity < 1 or quantity > MAX_CART_QUANTITY:
        raise HTTPException(status_code=400, detail=f"Choose a quantity from 1 to {MAX_CART_QUANTITY}.")

    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None or not locked_user.is_active:
        raise HTTPException(status_code=403, detail="This account is not active.")

    product = db.scalar(
        select(Product).where(Product.id == product_id, Product.is_active.is_(True)).with_for_update()
    )
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")

    item = db.scalar(
        select(CartItem)
        .where(CartItem.customer_id == user.id, CartItem.product_id == product.id)
        .with_for_update()
    )
    if item is None:
        item = CartItem(customer_id=user.id, product_id=product.id, quantity=quantity)
        db.add(item)
    elif item.quantity + quantity > MAX_CART_QUANTITY:
        raise HTTPException(status_code=400, detail=f"A cart item cannot exceed {MAX_CART_QUANTITY} units.")
    else:
        item.quantity += quantity
    db.commit()
    return RedirectResponse(url="/shop/cart?added=1", status_code=303)


@router.get("/cart", response_class=HTMLResponse, name="cart")
def cart_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    items = db.scalars(
        select(CartItem)
        .where(CartItem.customer_id == user.id)
        .options(joinedload(CartItem.product))
        .order_by(CartItem.created_at)
    ).all()
    cart_lines = [
        {"item": item, "line_total": item.product.price * item.quantity}
        for item in items
    ]
    total = sum((line["line_total"] for line in cart_lines), Decimal("0.00"))
    return TEMPLATES.TemplateResponse(
        request=request,
        name="shop/cart.html",
        context={
            **_shared_context(request, db, user),
            "cart_lines": cart_lines,
            "total": total,
            "added": request.query_params.get("added"),
        },
    )


@router.post("/cart/items/{item_id}/update")
def update_cart_quantity(
    item_id: int,
    request: Request,
    quantity: int = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    if quantity < 1 or quantity > MAX_CART_QUANTITY:
        raise HTTPException(status_code=400, detail=f"Choose a quantity from 1 to {MAX_CART_QUANTITY}.")
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None or not locked_user.is_active:
        raise HTTPException(status_code=403, detail="This account is not active.")
    item = db.scalar(
        select(CartItem).where(CartItem.id == item_id, CartItem.customer_id == user.id).with_for_update()
    )
    if item is not None:
        item.quantity = quantity
        db.commit()
    return RedirectResponse(url="/shop/cart", status_code=303)


@router.post("/cart/items/{item_id}/remove")
def remove_cart_item(
    item_id: int,
    request: Request,
    csrf_token: str = Form(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None or not locked_user.is_active:
        raise HTTPException(status_code=403, detail="This account is not active.")
    item = db.scalar(select(CartItem).where(CartItem.id == item_id, CartItem.customer_id == user.id))
    if item is not None:
        db.delete(item)
        db.commit()
    return RedirectResponse(url="/shop/cart", status_code=303)
