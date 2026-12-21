"""Shared pure checks for volunteer/application promotion profile completeness."""

from __future__ import annotations

from datetime import date, datetime

PROFILE_FIELD_LABELS_NO: dict[str, str] = {
    "submission": "innsendt utfyllingsskjema",
    "last_name": "etternavn",
    "phone": "telefon",
    "birth_date": "fødselsdato",
    "address": "adresse",
    "postal_code": "postnummer (4 siffer)",
    "photo": "profilbilde",
}

PROFILE_FIELD_LABELS_EN: dict[str, str] = {
    "submission": "submitted profile form",
    "last_name": "last name",
    "phone": "phone number",
    "birth_date": "birth date",
    "address": "address",
    "postal_code": "4-digit postal code",
    "photo": "profile photo",
}


def has_profile_photo(sha1: str | None, filetype: str | None) -> bool:
    return bool(sha1 and sha1.strip() and filetype and filetype.strip())


def missing_required_profile_fields(
    *,
    last_name: str | None,
    phone: str | None,
    birth_date: date | datetime | None,
    address: str | None,
    postal_code: str | None,
    has_photo: bool,
) -> tuple[str, ...]:
    """Return canonical keys for required profile fields that are missing."""
    missing: list[str] = []
    if not (last_name and last_name.strip()):
        missing.append("last_name")
    if not (phone and phone.strip()):
        missing.append("phone")
    if birth_date is None:
        missing.append("birth_date")
    if not (address and address.strip()):
        missing.append("address")
    if not (postal_code and len(postal_code) == 4 and postal_code.isdigit()):
        missing.append("postal_code")
    if not has_photo:
        missing.append("photo")
    return tuple(missing)


def missing_profile_field_labels(
    missing_fields: tuple[str, ...], *, locale: str = "nb"
) -> tuple[str, ...]:
    """Map canonical missing-field keys to human-readable labels."""
    labels = PROFILE_FIELD_LABELS_EN if locale == "en" else PROFILE_FIELD_LABELS_NO
    return tuple(labels[field] for field in missing_fields if field in labels)
