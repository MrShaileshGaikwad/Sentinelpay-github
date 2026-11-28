import base64
import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def _encryption_key():
    configured_key = settings.BANK_DETAILS_ENCRYPTION_KEY
    try:
        key = configured_key.encode("ascii")
        Fernet(key)
    except (AttributeError, UnicodeEncodeError, TypeError, ValueError) as exc:
        raise ImproperlyConfigured(
            "Set BANK_DETAILS_ENCRYPTION_KEY to a valid Fernet key before managing bank beneficiaries."
        ) from exc
    return key


def encrypt_account_number(account_number):
    return Fernet(_encryption_key()).encrypt(account_number.encode("ascii")).decode("ascii")


def decrypt_account_number(encrypted_account_number):
    try:
        return Fernet(_encryption_key()).decrypt(
            encrypted_account_number.encode("ascii")
        ).decode("ascii")
    except InvalidToken as exc:
        raise ImproperlyConfigured(
            "Bank account data cannot be decrypted; verify BANK_DETAILS_ENCRYPTION_KEY."
        ) from exc


def account_number_fingerprint(account_number):
    key_material = base64.urlsafe_b64decode(_encryption_key())
    fingerprint_key = hashlib.sha256(
        key_material + b":sentinelpay-beneficiary-fingerprint-v1"
    ).digest()
    return hmac.new(
        fingerprint_key,
        account_number.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
