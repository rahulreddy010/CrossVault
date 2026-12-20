from pathlib import Path
from uuid import UUID

from starlette.templating import Jinja2Templates

from crossvault.core.models import User
from crossvault.core.web_auth import make_auth_router
from crossvault.services.accounts import customer_account_id


def resume_review(request, user):
    reference = request.session.get("review_after_login")
    if user.role != "customer" or reference is None:
        return None
    try:
        return "/customer/approvals/" + str(UUID(reference))
    except ValueError:
        return "/customer/approvals"


router = make_auth_router(
    Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates"),
    User, "user_id", lambda user: "/admin" if user.role == "admin" else "/customer",
    provision=customer_account_id, resume_login=resume_review,
)
