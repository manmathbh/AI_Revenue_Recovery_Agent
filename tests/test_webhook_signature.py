"""Webhook signature checks (pure, no DB)."""

import hashlib
import hmac

from app.config import get_settings
from app.main import _verify_signature

BODY = b'{"id": "evt_1"}'


def test_valid_signature_accepted():
    secret = get_settings().razorpay_webhook_secret.encode()
    assert _verify_signature(BODY, hmac.new(secret, BODY, hashlib.sha256).hexdigest())


def test_other_signatures_rejected():
    for signature in (None, "", "demo", "0" * 64):
        assert not _verify_signature(BODY, signature)
