from datetime import datetime, timedelta, timezone
from decimal import Decimal
import csv
from io import StringIO
from pathlib import Path
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import case, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.templating import Jinja2Templates

from crossvault.core.database import get_db
from crossvault.core.dependencies import require_admin
from crossvault.core.models import (
    Bank,
    BinIinMapping,
    Card,
    CartItem,
    Merchant,
    OtpRequest,
    Product,
    SecurityLog,
    Transaction,
    TransactionItem,
    User,
)
from crossvault.core.security import get_csrf_token, validate_csrf_token
from crossvault.services.accounts import open_merchant_account


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
router = APIRouter(prefix="/admin")
COUNTRY_CODE_PATTERN = re.compile(r"^[A-Z]{2}$")
BIN_PREFIX_PATTERN = re.compile(r"^\d{6,8}$")
NETWORK_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9 -]{0,23}$")


def _context(request: Request, user: User, **values) -> dict:
    return {"user": user, "csrf_token": get_csrf_token(request), **values}


def _safe_csv_value(value: str) -> str:
    if value.lstrip(" \t\r\n\ufeff")[:1] in {"=", "+", "-", "@"}:
        return "'" + value
    return value


def _render_product_form(request: Request, user: User, db: Session, product: Product | None = None, message: str | None = None) -> HTMLResponse:
    merchants = db.scalars(select(Merchant).order_by(Merchant.name)).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/product_form.html",
        context=_context(request, user, product=product, message=message, merchants=merchants),
        status_code=400 if message else 200,
    )


def _valid_product_price(price: Decimal) -> bool:
    return (
        price.is_finite()
        and Decimal("0.01") <= price <= Decimal("9999999999.99")
        and price == price.quantize(Decimal("0.01"))
    )


def _render_bank_form(request: Request, user: User, bank: Bank | None = None, message: str | None = None) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/bank_form.html",
        context=_context(request, user, bank=bank, message=message),
        status_code=400 if message else 200,
    )


def _render_bin_form(
    request: Request,
    user: User,
    db: Session,
    mapping: BinIinMapping | None = None,
    message: str | None = None,
) -> HTMLResponse:
    banks = db.scalars(select(Bank).order_by(Bank.name)).all()
    card_count = db.scalar(select(func.count(Card.id)).where(Card.bin_mapping_id == mapping.id)) if mapping else 0
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/bin_mapping_form.html",
        context=_context(request, user, mapping=mapping, banks=banks, card_count=card_count or 0, message=message),
        status_code=400 if message else 200,
    )


def _render_merchant_form(
    request: Request,
    user: User,
    db: Session,
    merchant: Merchant | None = None,
    message: str | None = None,
) -> HTMLResponse:
    transaction_count = (
        db.scalar(select(func.count(Transaction.id)).where(Transaction.merchant_id == merchant.id))
        if merchant
        else 0
    )
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/merchant_form.html",
        context=_context(request, user, merchant=merchant, transaction_count=transaction_count or 0, message=message),
        status_code=400 if message else 200,
    )


@router.get("", response_class=HTMLResponse, name="admin_home")
def admin_home(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    counts = {
        "customers": db.scalar(select(func.count(User.id)).where(User.role == "customer")) or 0,
        "cards": db.scalar(select(func.count(Card.id))) or 0,
        "transactions": db.scalar(select(func.count(Transaction.id))) or 0,
        "domestic": db.scalar(select(func.count(Transaction.id)).where(Transaction.transaction_type == "domestic")) or 0,
        "international": db.scalar(select(func.count(Transaction.id)).where(Transaction.transaction_type == "international")) or 0,
        "approved": db.scalar(select(func.count(Transaction.id)).where(Transaction.status == "approved")) or 0,
        "declined": db.scalar(select(func.count(Transaction.id)).where(Transaction.status == "declined")) or 0,
        "pending_otp": db.scalar(
            select(func.count(OtpRequest.id)).where(
                OtpRequest.status == "pending",
                OtpRequest.expires_at > datetime.now(timezone.utc),
            )
        ) or 0,
    }
    recent_transactions = db.scalars(
        select(Transaction)
        .options(joinedload(Transaction.merchant), joinedload(Transaction.customer))
        .order_by(Transaction.created_at.desc())
        .limit(8)
    ).all()
    recent_security = db.scalars(
        select(SecurityLog).options(joinedload(SecurityLog.actor)).order_by(SecurityLog.created_at.desc()).limit(8)
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/home.html",
        context=_context(request, user, counts=counts, recent_transactions=recent_transactions, recent_security=recent_security),
    )


@router.get("/reports", response_class=HTMLResponse, name="admin_reports")
def reports_page(
    request: Request,
    days: str = Query(default="30", pattern="^(7|30|90|all)$"),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    now = datetime.now(timezone.utc)
    window_days = int(days) if days != "all" else None
    start_at = now - timedelta(days=window_days) if window_days else None
    filters = [Transaction.created_at >= start_at] if start_at else []
    total_count = db.scalar(select(func.count(Transaction.id)).where(*filters)) or 0
    approved_count = db.scalar(
        select(func.count(Transaction.id)).where(*filters, Transaction.status == "approved")
    ) or 0
    declined_count = db.scalar(
        select(func.count(Transaction.id)).where(*filters, Transaction.status == "declined")
    ) or 0
    pending_count = db.scalar(
        select(func.count(Transaction.id)).where(*filters, Transaction.status == "pending")
    ) or 0
    approved_value = db.scalar(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(*filters, Transaction.status == "approved")
    ) or Decimal("0.00")
    decided_count = approved_count + declined_count
    approval_rate = round(approved_count * 100 / decided_count, 1) if decided_count else 0.0
    type_rows = db.execute(
        select(
            Transaction.transaction_type.label("transaction_type"),
            func.count(Transaction.id).label("count"),
            func.coalesce(
                func.sum(case((Transaction.status == "approved", Transaction.amount), else_=0)), 0
            ).label("approved_value"),
        )
        .where(*filters)
        .group_by(Transaction.transaction_type)
        .order_by(Transaction.transaction_type)
    ).all()
    type_summary = [
        {
            "transaction_type": row.transaction_type,
            "count": row.count,
            "approved_value": row.approved_value,
        }
        for row in type_rows
    ]
    merchant_rows = db.execute(
        select(
            Merchant.name.label("name"),
            Merchant.country_code.label("country_code"),
            func.count(Transaction.id).label("count"),
            func.coalesce(
                func.sum(case((Transaction.status == "approved", Transaction.amount), else_=0)), 0
            ).label("approved_value"),
        )
        .join(Merchant, Merchant.id == Transaction.merchant_id)
        .where(*filters)
        .group_by(Merchant.id)
        .order_by(func.count(Transaction.id).desc(), Merchant.name)
        .limit(10)
    ).all()
    merchant_summary = [
        {"name": row.name, "country_code": row.country_code, "count": row.count, "approved_value": row.approved_value}
        for row in merchant_rows
    ]
    country_rows = db.execute(
        select(
            Transaction.card_country_code.label("card_country"),
            Transaction.merchant_country_code.label("merchant_country"),
            func.count(Transaction.id).label("count"),
            func.coalesce(
                func.sum(case((Transaction.status == "approved", Transaction.amount), else_=0)), 0
            ).label("approved_value"),
        )
        .where(*filters, Transaction.transaction_type == "international")
        .group_by(Transaction.card_country_code, Transaction.merchant_country_code)
        .order_by(func.count(Transaction.id).desc())
        .limit(10)
    ).all()
    country_summary = [
        {
            "card_country": row.card_country or "Unknown",
            "merchant_country": row.merchant_country,
            "count": row.count,
            "approved_value": row.approved_value,
        }
        for row in country_rows
    ]
    daily_rows = db.execute(
        select(
            func.date(Transaction.created_at).label("day"),
            func.count(Transaction.id).label("count"),
            func.coalesce(
                func.sum(case((Transaction.status == "approved", Transaction.amount), else_=0)), 0
            ).label("approved_value"),
        )
        .where(Transaction.created_at >= now - timedelta(days=13))
        .group_by(func.date(Transaction.created_at))
        .order_by(func.date(Transaction.created_at))
    ).all()
    daily_summary = [
        {"day": row.day, "count": row.count, "approved_value": row.approved_value} for row in daily_rows
    ]
    filter_labels = {"7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days", "all": "All time"}
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/reports.html",
        context=_context(
            request,
            user,
            days=days,
            filter_label=filter_labels[days],
            total_count=total_count,
            approved_count=approved_count,
            declined_count=declined_count,
            pending_count=pending_count,
            approved_value=approved_value,
            approval_rate=approval_rate,
            type_summary=type_summary,
            merchant_summary=merchant_summary,
            country_summary=country_summary,
            daily_summary=daily_summary,
        ),
    )


@router.get("/reports.csv", name="admin_reports_csv")
def reports_csv(
    days: str = Query(default="30", pattern="^(7|30|90|all)$"),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Response:
    start_at = datetime.now(timezone.utc) - timedelta(days=int(days)) if days != "all" else None
    query = select(Transaction, Merchant.name.label("merchant_name")).join(
        Merchant, Merchant.id == Transaction.merchant_id
    )
    if start_at is not None:
        query = query.where(Transaction.created_at >= start_at)
    transactions = db.execute(query.order_by(Transaction.created_at.desc())).all()
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(
        (
            "transaction_id",
            "created_at_utc",
            "status",
            "authentication_status",
            "transaction_type",
            "card_country",
            "merchant_country",
            "merchant",
            "currency",
            "amount",
        )
    )
    for transaction, merchant_name in transactions:
        writer.writerow(
            (
                transaction.public_id,
                transaction.created_at.isoformat(),
                transaction.status,
                transaction.authentication_status,
                transaction.transaction_type,
                transaction.card_country_code or "Unknown",
                transaction.merchant_country_code,
                _safe_csv_value(merchant_name),
                transaction.currency_code,
                f"{transaction.amount:.2f}",
            )
        )
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="crossvault-transactions.csv"'},
    )


@router.get("/customers", response_class=HTMLResponse, name="admin_customers")
def customers_page(
    request: Request,
    q: str | None = Query(default=None, max_length=120),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    card_count = select(func.count(Card.id)).where(Card.owner_id == User.id).scalar_subquery()
    transaction_count = select(func.count(Transaction.id)).where(Transaction.customer_id == User.id).scalar_subquery()
    query = select(User, card_count.label("card_count"), transaction_count.label("transaction_count")).where(User.role == "customer")
    if q and q.strip():
        search = f"%{q.strip().lower()}%"
        query = query.where(func.lower(User.full_name).like(search) | func.lower(User.email).like(search))
    customers = db.execute(query.order_by(User.created_at.desc()).limit(100)).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/customers.html",
        context=_context(request, user, customers=customers, search=q or ""),
    )


@router.get("/customers/{customer_id}", response_class=HTMLResponse, name="admin_customer_detail")
def customer_detail(
    customer_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    customer = db.scalar(select(User).where(User.id == customer_id, User.role == "customer"))
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found.")
    cards = db.scalars(
        select(Card)
        .where(Card.owner_id == customer.id)
        .options(selectinload(Card.bin_mapping).joinedload(BinIinMapping.bank))
        .order_by(Card.created_at.desc())
    ).all()
    transactions = db.scalars(
        select(Transaction)
        .where(Transaction.customer_id == customer.id)
        .options(joinedload(Transaction.merchant))
        .order_by(Transaction.created_at.desc())
        .limit(10)
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/customer_detail.html",
        context=_context(request, user, customer=customer, cards=cards, transactions=transactions),
    )


@router.post("/customers/{customer_id}/active")
def set_customer_active(
    customer_id: int,
    request: Request,
    is_active: bool = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    customer = db.scalar(select(User).where(User.id == customer_id, User.role == "customer").with_for_update())
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found.")
    customer.is_active = is_active
    db.add(
        SecurityLog(
            actor_user_id=user.id,
            event_type="customer_activated" if is_active else "customer_deactivated",
            details={"customer_id": customer.id},
        )
    )
    db.commit()
    return RedirectResponse(url=f"/admin/customers/{customer_id}", status_code=303)


@router.get("/cards", response_class=HTMLResponse, name="admin_cards")
def cards_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    cards = db.scalars(
        select(Card)
        .options(joinedload(Card.owner), joinedload(Card.bin_mapping).joinedload(BinIinMapping.bank))
        .order_by(Card.created_at.desc())
        .limit(200)
    ).all()
    return TEMPLATES.TemplateResponse(request=request, name="admin/cards.html", context=_context(request, user, cards=cards))


@router.get("/transactions", response_class=HTMLResponse, name="admin_transactions")
def transactions_page(
    request: Request,
    transaction_type: str | None = Query(default=None, pattern="^(domestic|international)$"),
    status_filter: str | None = Query(default=None, pattern="^(pending|approved|declined)$"),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    query = select(Transaction).options(joinedload(Transaction.merchant), joinedload(Transaction.customer))
    if transaction_type:
        query = query.where(Transaction.transaction_type == transaction_type)
    if status_filter:
        query = query.where(Transaction.status == status_filter)
    transactions = db.scalars(query.order_by(Transaction.created_at.desc()).limit(200)).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/transactions.html",
        context=_context(request, user, transactions=transactions, transaction_type=transaction_type or "", status_filter=status_filter or ""),
    )


@router.get("/transactions/{public_id}", response_class=HTMLResponse, name="admin_transaction_detail")
def transaction_detail(
    public_id: str,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    transaction = db.scalar(
        select(Transaction)
        .where(Transaction.public_id == public_id)
        .options(
            joinedload(Transaction.customer),
            joinedload(Transaction.merchant),
            joinedload(Transaction.card).joinedload(Card.bin_mapping).joinedload(BinIinMapping.bank),
            selectinload(Transaction.items),
        )
    )
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/transaction_detail.html",
        context=_context(request, user, transaction=transaction),
    )


@router.get("/otp", response_class=HTMLResponse, name="admin_otp")
def otp_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    requests = db.scalars(
        select(OtpRequest)
        .options(
            joinedload(OtpRequest.transaction).joinedload(Transaction.customer),
            joinedload(OtpRequest.transaction).joinedload(Transaction.merchant),
        )
        .order_by(OtpRequest.created_at.desc())
        .limit(200)
    ).all()
    return TEMPLATES.TemplateResponse(request=request, name="admin/otp.html", context=_context(request, user, requests=requests))


@router.get("/security", response_class=HTMLResponse, name="admin_security")
def security_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    logs = db.scalars(
        select(SecurityLog)
        .options(joinedload(SecurityLog.actor), joinedload(SecurityLog.transaction))
        .order_by(SecurityLog.created_at.desc())
        .limit(200)
    ).all()
    return TEMPLATES.TemplateResponse(request=request, name="admin/security.html", context=_context(request, user, logs=logs))


@router.get("/products", response_class=HTMLResponse, name="admin_products")
def products_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    products = db.scalars(select(Product).order_by(Product.category, Product.name).limit(300)).all()
    return TEMPLATES.TemplateResponse(request=request, name="admin/products.html", context=_context(request, user, products=products))


@router.get("/products/new", response_class=HTMLResponse, name="admin_product_new")
def new_product_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    return _render_product_form(request, user, db)


def _listing_details(db, product, merchant_id, ships_from, shipping_cost):
    # Older clients can save drafts without a seller. Never reset fields omitted on edit.
    origin = ships_from.strip().upper() if ships_from is not None else product.ships_from
    seller = merchant_id if merchant_id is not None else product.merchant_id
    if bool(origin) != (seller is not None) or (origin and not COUNTRY_CODE_PATTERN.fullmatch(origin)):
        return "Choose a merchant and enter a two-letter shipping country."
    if seller is not None:
        merchant = db.get(Merchant, seller)
        if merchant is None or merchant.currency_code != "INR":
            return "Choose an existing INR merchant."
    if shipping_cost is not None and shipping_cost != 0 and not _valid_product_price(shipping_cost):
        return "Shipping must be zero or a positive INR amount with up to two decimal places."
    product.merchant_id = seller
    product.ships_from = origin
    if shipping_cost is not None:
        product.shipping_cost = shipping_cost
    return None


@router.post("/products", response_model=None)
def create_product(
    request: Request,
    merchant_id: int | None = Form(None),
    ships_from: str | None = Form(None, max_length=2),
    shipping_cost: Decimal | None = Form(None),
    name: str = Form(..., max_length=180),
    category: str = Form(..., max_length=80),
    description: str = Form(default="", max_length=3000),
    price: Decimal = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    normalized_name = name.strip()
    normalized_category = category.strip()
    if (
        not normalized_name
        or not normalized_category
        or not _valid_product_price(price)
    ):
        return _render_product_form(request, user, db, message="Enter a name, category, and a finite price greater than zero.")
    product = Product(
        name=normalized_name,
        category=normalized_category,
        description=description.strip(),
        price=price.quantize(Decimal("0.01")),
        currency_code="INR",
        is_active=True,
    )
    error = _listing_details(db, product, merchant_id, ships_from, shipping_cost)
    if error:
        return _render_product_form(request, user, db, message=error)
    db.add(product)
    db.flush()
    db.add(SecurityLog(actor_user_id=user.id, event_type="product_created", details={"product_id": product.id}))
    db.commit()
    return RedirectResponse(url=f"/admin/products/{product.id}/edit?saved=1", status_code=303)


@router.get("/products/{product_id}/edit", response_class=HTMLResponse, name="admin_product_edit")
def edit_product_page(
    product_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    return _render_product_form(request, user, db, product)


@router.post("/products/{product_id}/edit", response_model=None)
def update_product(
    product_id: int,
    request: Request,
    merchant_id: int | None = Form(None),
    ships_from: str | None = Form(None, max_length=2),
    shipping_cost: Decimal | None = Form(None),
    name: str = Form(..., max_length=180),
    category: str = Form(..., max_length=80),
    description: str = Form(default="", max_length=3000),
    price: Decimal = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    product = db.scalar(select(Product).where(Product.id == product_id).with_for_update())
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    normalized_name = name.strip()
    normalized_category = category.strip()
    if (
        not normalized_name
        or not normalized_category
        or not _valid_product_price(price)
    ):
        return _render_product_form(request, user, db, product, "Enter a name, category, and a finite price greater than zero.")
    error = _listing_details(db, product, merchant_id, ships_from, shipping_cost)
    if error:
        return _render_product_form(request, user, db, product, error)
    product.name = normalized_name
    product.category = normalized_category
    product.description = description.strip()
    product.price = price.quantize(Decimal("0.01"))
    db.add(SecurityLog(actor_user_id=user.id, event_type="product_updated", details={"product_id": product.id}))
    db.commit()
    return RedirectResponse(url=f"/admin/products/{product.id}/edit?saved=1", status_code=303)


@router.post("/products/{product_id}/active")
def set_product_active(
    product_id: int,
    request: Request,
    is_active: bool = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    product = db.scalar(select(Product).where(Product.id == product_id).with_for_update())
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")
    product.is_active = is_active
    if not is_active:
        db.execute(delete(CartItem).where(CartItem.product_id == product.id))
    db.add(
        SecurityLog(
            actor_user_id=user.id,
            event_type="product_activated" if is_active else "product_deactivated",
            details={"product_id": product.id},
        )
    )
    db.commit()
    return RedirectResponse(url="/admin/products", status_code=303)


@router.get("/reference-data", response_class=HTMLResponse, name="admin_reference_data")
def reference_data_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    banks = db.execute(
        select(
            Bank,
            func.count(func.distinct(BinIinMapping.id)).label("mapping_count"),
            func.count(func.distinct(Card.id)).label("card_count"),
        )
        .outerjoin(BinIinMapping, BinIinMapping.bank_id == Bank.id)
        .outerjoin(Card, Card.bin_mapping_id == BinIinMapping.id)
        .group_by(Bank.id)
        .order_by(Bank.name)
    ).all()
    mappings = db.execute(
        select(BinIinMapping, func.count(Card.id).label("card_count"))
        .outerjoin(Card, Card.bin_mapping_id == BinIinMapping.id)
        .options(joinedload(BinIinMapping.bank))
        .group_by(BinIinMapping.id)
        .order_by(BinIinMapping.prefix)
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/reference_data.html",
        context=_context(request, user, banks=banks, mappings=mappings),
    )


@router.get("/banks/new", response_class=HTMLResponse, name="admin_bank_new")
def new_bank_page(request: Request, user: User = Depends(require_admin)) -> HTMLResponse:
    return _render_bank_form(request, user)


@router.post("/banks", response_model=None)
def create_bank(
    request: Request,
    name: str = Form(..., max_length=120),
    country_code: str = Form(..., max_length=2),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    normalized_name = name.strip()
    normalized_country = country_code.strip().upper()
    if len(normalized_name) < 2 or not COUNTRY_CODE_PATTERN.fullmatch(normalized_country):
        return _render_bank_form(request, user, message="Enter a bank name and a two-letter country code.")
    if db.scalar(select(Bank.id).where(func.lower(Bank.name) == normalized_name.lower())) is not None:
        return _render_bank_form(request, user, message="A bank with that name already exists.")
    bank = Bank(name=normalized_name, country_code=normalized_country, is_active=True)
    db.add(bank)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return _render_bank_form(request, user, message="A bank with that name already exists.")
    db.add(SecurityLog(actor_user_id=user.id, event_type="bank_created", details={"bank_id": bank.id}))
    db.commit()
    return RedirectResponse(url="/admin/reference-data?bank_saved=1", status_code=303)


@router.get("/banks/{bank_id}/edit", response_class=HTMLResponse, name="admin_bank_edit")
def edit_bank_page(
    bank_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    bank = db.get(Bank, bank_id)
    if bank is None:
        raise HTTPException(status_code=404, detail="Bank not found.")
    return _render_bank_form(request, user, bank)


@router.post("/banks/{bank_id}/edit", response_model=None)
def update_bank(
    bank_id: int,
    request: Request,
    name: str = Form(..., max_length=120),
    country_code: str = Form(..., max_length=2),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    bank = db.scalar(select(Bank).where(Bank.id == bank_id).with_for_update())
    if bank is None:
        raise HTTPException(status_code=404, detail="Bank not found.")
    normalized_name = name.strip()
    normalized_country = country_code.strip().upper()
    if len(normalized_name) < 2 or not COUNTRY_CODE_PATTERN.fullmatch(normalized_country):
        return _render_bank_form(request, user, bank, "Enter a bank name and a two-letter country code.")
    duplicate = db.scalar(select(Bank.id).where(func.lower(Bank.name) == normalized_name.lower(), Bank.id != bank.id))
    if duplicate is not None:
        return _render_bank_form(request, user, bank, "A bank with that name already exists.")
    bank.name = normalized_name
    bank.country_code = normalized_country
    db.add(SecurityLog(actor_user_id=user.id, event_type="bank_updated", details={"bank_id": bank.id}))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_bank_form(request, user, db.get(Bank, bank_id), "A bank with that name already exists.")
    return RedirectResponse(url="/admin/reference-data?bank_saved=1", status_code=303)


@router.post("/banks/{bank_id}/active")
def set_bank_active(
    bank_id: int,
    request: Request,
    is_active: bool = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    bank = db.scalar(select(Bank).where(Bank.id == bank_id).with_for_update())
    if bank is None:
        raise HTTPException(status_code=404, detail="Bank not found.")
    bank.is_active = is_active
    db.add(SecurityLog(actor_user_id=user.id, event_type="bank_activated" if is_active else "bank_deactivated", details={"bank_id": bank.id}))
    db.commit()
    return RedirectResponse(url="/admin/reference-data", status_code=303)


@router.get("/bin-mappings/new", response_class=HTMLResponse, name="admin_bin_mapping_new")
def new_bin_mapping_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    return _render_bin_form(request, user, db)


@router.post("/bin-mappings", response_model=None)
def create_bin_mapping(
    request: Request,
    prefix: str = Form(..., max_length=8),
    bank_id: int = Form(...),
    network: str = Form(..., max_length=24),
    issuing_country_code: str = Form(..., max_length=2),
    card_type: str = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    normalized_prefix = prefix.strip()
    normalized_network = network.strip()
    normalized_country = issuing_country_code.strip().upper()
    bank = db.get(Bank, bank_id)
    if (
        not BIN_PREFIX_PATTERN.fullmatch(normalized_prefix)
        or not NETWORK_PATTERN.fullmatch(normalized_network)
        or not COUNTRY_CODE_PATTERN.fullmatch(normalized_country)
        or card_type not in {"debit", "credit"}
        or bank is None
        or not bank.is_active
    ):
        return _render_bin_form(request, user, db, message="Enter a 6–8 digit prefix, an active bank, a network, a two-letter country, and a valid card type.")
    if db.scalar(select(BinIinMapping.id).where(BinIinMapping.prefix == normalized_prefix)) is not None:
        return _render_bin_form(request, user, db, message="That fictional card prefix is already registered.")
    mapping = BinIinMapping(
        prefix=normalized_prefix,
        bank_id=bank.id,
        network=normalized_network,
        issuing_country_code=normalized_country,
        card_type=card_type,
        is_active=True,
    )
    db.add(mapping)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return _render_bin_form(request, user, db, message="That fictional card prefix is already registered.")
    db.add(SecurityLog(actor_user_id=user.id, event_type="bin_mapping_created", details={"mapping_id": mapping.id, "prefix": mapping.prefix}))
    db.commit()
    return RedirectResponse(url="/admin/reference-data?mapping_saved=1", status_code=303)


@router.get("/bin-mappings/{mapping_id}/edit", response_class=HTMLResponse, name="admin_bin_mapping_edit")
def edit_bin_mapping_page(
    mapping_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    mapping = db.scalar(
        select(BinIinMapping).where(BinIinMapping.id == mapping_id).options(joinedload(BinIinMapping.bank))
    )
    if mapping is None:
        raise HTTPException(status_code=404, detail="BIN/IIN mapping not found.")
    return _render_bin_form(request, user, db, mapping)


@router.post("/bin-mappings/{mapping_id}/edit", response_model=None)
def update_bin_mapping(
    mapping_id: int,
    request: Request,
    prefix: str = Form(..., max_length=8),
    bank_id: int = Form(...),
    network: str = Form(..., max_length=24),
    issuing_country_code: str = Form(..., max_length=2),
    card_type: str = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    mapping = db.scalar(
        select(BinIinMapping)
        .where(BinIinMapping.id == mapping_id)
        .with_for_update(of=BinIinMapping)
        .options(joinedload(BinIinMapping.bank))
    )
    if mapping is None:
        raise HTTPException(status_code=404, detail="BIN/IIN mapping not found.")
    normalized_prefix = prefix.strip()
    normalized_network = network.strip()
    normalized_country = issuing_country_code.strip().upper()
    bank = db.get(Bank, bank_id)
    if (
        not BIN_PREFIX_PATTERN.fullmatch(normalized_prefix)
        or not NETWORK_PATTERN.fullmatch(normalized_network)
        or not COUNTRY_CODE_PATTERN.fullmatch(normalized_country)
        or card_type not in {"debit", "credit"}
        or bank is None
        or (not bank.is_active and bank.id != mapping.bank_id)
    ):
        return _render_bin_form(request, user, db, mapping, "Enter a 6–8 digit prefix, an active bank, a network, a two-letter country, and a valid card type.")
    duplicate = db.scalar(select(BinIinMapping.id).where(BinIinMapping.prefix == normalized_prefix, BinIinMapping.id != mapping.id))
    if duplicate is not None:
        return _render_bin_form(request, user, db, mapping, "That fictional card prefix is already registered.")
    has_cards = db.scalar(select(func.count(Card.id)).where(Card.bin_mapping_id == mapping.id)) or 0
    identity_changed = (
        mapping.prefix != normalized_prefix
        or mapping.bank_id != bank.id
        or mapping.network != normalized_network
        or mapping.issuing_country_code != normalized_country
        or mapping.card_type != card_type
    )
    if has_cards and identity_changed:
        return _render_bin_form(
            request,
            user,
            db,
            mapping,
            "This mapping already has registered cards. Its prefix and issuer details are locked to preserve those cards' geographic identity. You can deactivate it instead.",
        )
    mapping.prefix = normalized_prefix
    mapping.bank_id = bank.id
    mapping.network = normalized_network
    mapping.issuing_country_code = normalized_country
    mapping.card_type = card_type
    db.add(SecurityLog(actor_user_id=user.id, event_type="bin_mapping_updated", details={"mapping_id": mapping.id, "prefix": mapping.prefix}))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        current = db.scalar(
            select(BinIinMapping).where(BinIinMapping.id == mapping_id).options(joinedload(BinIinMapping.bank))
        )
        return _render_bin_form(request, user, db, current, "That fictional card prefix is already registered.")
    return RedirectResponse(url="/admin/reference-data?mapping_saved=1", status_code=303)


@router.post("/bin-mappings/{mapping_id}/active")
def set_bin_mapping_active(
    mapping_id: int,
    request: Request,
    is_active: bool = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    mapping = db.scalar(select(BinIinMapping).where(BinIinMapping.id == mapping_id).with_for_update())
    if mapping is None:
        raise HTTPException(status_code=404, detail="BIN/IIN mapping not found.")
    mapping.is_active = is_active
    db.add(SecurityLog(actor_user_id=user.id, event_type="bin_mapping_activated" if is_active else "bin_mapping_deactivated", details={"mapping_id": mapping.id, "prefix": mapping.prefix}))
    db.commit()
    return RedirectResponse(url="/admin/reference-data", status_code=303)


@router.get("/merchants", response_class=HTMLResponse, name="admin_merchants")
def merchants_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    merchants = db.execute(
        select(Merchant, func.count(Transaction.id).label("transaction_count"))
        .outerjoin(Transaction, Transaction.merchant_id == Merchant.id)
        .group_by(Merchant.id)
        .order_by(Merchant.country_code, Merchant.name)
    ).all()
    return TEMPLATES.TemplateResponse(
        request=request,
        name="admin/merchants.html",
        context=_context(request, user, merchants=merchants),
    )


@router.get("/merchants/new", response_class=HTMLResponse, name="admin_merchant_new")
def new_merchant_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    return _render_merchant_form(request, user, db)


@router.post("/merchants", response_model=None)
def create_merchant(
    request: Request,
    requests_otp: bool = Form(True),
    name: str = Form(..., max_length=160),
    country_code: str = Form(..., max_length=2),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    normalized_name = name.strip()
    normalized_country = country_code.strip().upper()
    if len(normalized_name) < 2 or not COUNTRY_CODE_PATTERN.fullmatch(normalized_country):
        return _render_merchant_form(request, user, db, message="Enter a merchant name and a two-letter country code.")
    if db.scalar(select(Merchant.id).where(func.lower(Merchant.name) == normalized_name.lower())) is not None:
        return _render_merchant_form(request, user, db, message="A merchant with that name already exists.")
    merchant = Merchant(name=normalized_name, country_code=normalized_country, currency_code="INR",
                        requests_otp=requests_otp, is_active=True)
    db.add(merchant)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return _render_merchant_form(request, user, db, message="A merchant with that name already exists.")
    open_merchant_account(db, merchant)
    db.add(SecurityLog(actor_user_id=user.id, event_type="merchant_created", details={"merchant_id": merchant.id}))
    db.commit()
    return RedirectResponse(url="/admin/merchants?saved=1", status_code=303)


@router.get("/merchants/{merchant_id}/edit", response_class=HTMLResponse, name="admin_merchant_edit")
def edit_merchant_page(
    merchant_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    merchant = db.get(Merchant, merchant_id)
    if merchant is None:
        raise HTTPException(status_code=404, detail="Merchant not found.")
    return _render_merchant_form(request, user, db, merchant)


@router.post("/merchants/{merchant_id}/edit", response_model=None)
def update_merchant(
    merchant_id: int,
    request: Request,
    requests_otp: bool | None = Form(None),
    name: str = Form(..., max_length=160),
    country_code: str = Form(..., max_length=2),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    validate_csrf_token(request, csrf_token)
    merchant = db.scalar(select(Merchant).where(Merchant.id == merchant_id).with_for_update())
    if merchant is None:
        raise HTTPException(status_code=404, detail="Merchant not found.")
    normalized_name = name.strip()
    normalized_country = country_code.strip().upper()
    if len(normalized_name) < 2 or not COUNTRY_CODE_PATTERN.fullmatch(normalized_country):
        return _render_merchant_form(request, user, db, merchant, "Enter a merchant name and a two-letter country code.")
    duplicate = db.scalar(
        select(Merchant.id).where(func.lower(Merchant.name) == normalized_name.lower(), Merchant.id != merchant.id)
    )
    if duplicate is not None:
        return _render_merchant_form(request, user, db, merchant, "A merchant with that name already exists.")
    transaction_count = db.scalar(select(func.count(Transaction.id)).where(Transaction.merchant_id == merchant.id)) or 0
    if transaction_count and normalized_name != merchant.name:
        return _render_merchant_form(
            request,
            user,
            db,
            merchant,
            "This merchant has transaction history, so its name is locked. You may still change the country for future checkouts.",
        )
    merchant.name = normalized_name
    merchant.country_code = normalized_country
    if requests_otp is not None:
        merchant.requests_otp = requests_otp
    db.add(SecurityLog(actor_user_id=user.id, event_type="merchant_updated",
                       details={"merchant_id": merchant.id, "requests_otp": merchant.requests_otp}))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_merchant_form(request, user, db, db.get(Merchant, merchant_id), "A merchant with that name already exists.")
    return RedirectResponse(url="/admin/merchants?saved=1", status_code=303)


@router.post("/merchants/{merchant_id}/active")
def set_merchant_active(
    merchant_id: int,
    request: Request,
    is_active: bool = Form(...),
    csrf_token: str = Form(...),
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    validate_csrf_token(request, csrf_token)
    merchant = db.scalar(select(Merchant).where(Merchant.id == merchant_id).with_for_update())
    if merchant is None:
        raise HTTPException(status_code=404, detail="Merchant not found.")
    merchant.is_active = is_active
    db.add(
        SecurityLog(
            actor_user_id=user.id,
            event_type="merchant_activated" if is_active else "merchant_deactivated",
            details={"merchant_id": merchant.id},
        )
    )
    db.commit()
    return RedirectResponse(url="/admin/merchants", status_code=303)
