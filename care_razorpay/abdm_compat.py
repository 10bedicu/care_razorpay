"""What Razorpay needs from the optional ABDM plug's scan-and-pay guard.

While a scan-and-pay order is open, ABDM refuses any change to its invoice,
including a new payment. Without the plug every function here is a no-op.
"""

from contextlib import nullcontext

from django.apps import apps


def installed() -> bool:
    """Whether ABDM may be imported.

    Importing the package is not a safe test: when it is importable but not an
    installed app, its models raise RuntimeError rather than ImportError.
    """
    return apps.is_installed("abdm")


def scan_pay_provider():
    """The module that serves ABDM scan-and-pay; importing it registers the provider."""
    if not installed():
        return None
    try:
        from care_razorpay import provider
    except ImportError:
        # an ABDM release without payment providers
        return None
    return provider


def _guard():
    if not installed():
        return None
    try:
        from abdm import open_payment_link
    except ImportError:
        # an ABDM release without the guard blocks nothing
        return None
    return open_payment_link


def scan_pay_blocked_message(invoice) -> str | None:
    """Why this invoice cannot be collected on right now, if ABDM holds it."""
    guard = _guard()
    return guard.blocked_edit_message(invoice.pk) if guard else None


def scan_pay_order_open(invoice) -> bool:
    return scan_pay_blocked_message(invoice) is not None


def allow_scan_pay_mutation():
    """Context in which a confirmed payment may be recorded despite an open order."""
    guard = _guard()
    return guard.allow_open_payment_link_mutation() if guard else nullcontext()
