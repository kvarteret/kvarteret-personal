from datetime import UTC, datetime
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates
from jinja2 import pass_context

from app.shared.semester import get_current_semester_code
from app.web.i18n import get_template_gettext, get_template_ngettext


OSLO_TIMEZONE = ZoneInfo("Europe/Oslo")


def format_datetime_oslo(value: datetime | None) -> str:
    """Format an instant for Norwegian admin-facing pages."""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(OSLO_TIMEZONE).strftime("%d.%m.%Y %H:%M")


STATIC_ROOT = Path("app/static")


@lru_cache(maxsize=256)
def _static_asset_version(path: str) -> str | None:
    try:
        return sha256((STATIC_ROOT / path).read_bytes()).hexdigest()[:12]
    except OSError:
        return None


@pass_context
def asset_url(context, path: str) -> str:
    """Static URL with a content-hash query, cached as immutable on Vercel."""
    url = str(context["request"].url_for("static", path=path))
    version = _static_asset_version(path)
    return f"{url}?v={version}" if version else url


_CONTRACT_SIGNED_LABELS: dict[str, tuple[str, str]] = {
    "nb": ("Interngoder", "Godkjent kontrakt"),
    "en": ("Internal benefits", "Approved contract"),
}


def contract_signed_labels(locale: str | None = None) -> tuple[str, str]:
    """Return ``(active_semester_label, inactive_semester_label)`` for *locale*."""
    normalized = (locale or "nb").split("-", 1)[0].lower()
    if normalized == "en":
        return _CONTRACT_SIGNED_LABELS["en"]
    return _CONTRACT_SIGNED_LABELS["nb"]


def contract_signed_label(
    semester_code: int | None = None,
    current_semester_code: int | None = None,
    *,
    locale: str | None = None,
) -> str:
    """Return the signed-assignment label for active vs. non-active semesters."""
    active_label, inactive_label = contract_signed_labels(locale)
    active_semester = (
        current_semester_code
        if current_semester_code is not None
        else get_current_semester_code()
    )
    if semester_code is not None and semester_code != active_semester:
        return inactive_label
    return active_label


templates = Jinja2Templates(directory="app/templates")
templates.env.add_extension("jinja2.ext.i18n")
templates.env.install_gettext_callables(
    gettext=get_template_gettext,
    ngettext=get_template_ngettext,
    newstyle=True,
)
templates.env.globals["format_datetime_oslo"] = format_datetime_oslo
templates.env.globals["asset_url"] = asset_url
templates.env.globals["contract_signed_labels"] = contract_signed_labels
templates.env.globals["contract_signed_label"] = contract_signed_label
templates.env.globals["get_current_semester_code"] = get_current_semester_code
