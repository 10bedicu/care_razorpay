import hashlib
import time

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.db.transaction import TransactionManagementError

from care.utils.lock import Lock, ObjectLocked

# advisory lock namespaces: one writer per invoice, one creator per invoice
SETTLE_NS = "settle"
CREATE_NS = "create"

ADVISORY_RETRY_SECONDS = 0.1


class RazorpayPaymentLock(Lock):
    """Serialises settlement of one payment across webhook and polling workers."""

    def __init__(self, payment, timeout=settings.LOCK_TIMEOUT):
        self.key = f"lock:razorpay:payment:{payment.id}"
        self.timeout = timeout


class RazorpayQRCodeLock(Lock):
    """Serialises crediting one QR code between its webhook and a manual check."""

    def __init__(self, qr_id: str, timeout=settings.LOCK_TIMEOUT):
        self.key = f"lock:razorpay:qr_code:{qr_id}"
        self.timeout = timeout


def _require_transaction() -> None:
    # outside a transaction either lock would be released by the statement that took it
    if not connection.in_atomic_block:
        msg = "This lock is held until commit and needs an open transaction"
        raise TransactionManagementError(msg)


def lock_row(queryset, pk):
    """Fetch one row and keep it locked until the transaction ends.

    The cache locks above are released when their ``with`` block exits, which
    under ATOMIC_REQUESTS is before the request commits; this one is not. Raises
    ObjectLocked instead of waiting, and leaves the transaction usable.
    """
    _require_transaction()
    try:
        # the savepoint is what keeps a refused lock from aborting the transaction
        with transaction.atomic():
            return queryset.select_for_update(
                nowait=True, no_key=True, of=("self",)
            ).get(pk=pk)
    except OperationalError as exc:
        cause = exc.__cause__
        code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
        if code == "55P03":  # PostgreSQL lock_not_available
            raise ObjectLocked from exc
        raise


def _advisory_key(namespace: str, pk: int) -> int:
    digest = hashlib.sha256(f"care_razorpay:{namespace}:{pk}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def advisory_xact_lock(namespace: str, pk: int, *, attempts: int = 1) -> None:
    """Take a per-object advisory lock that is held until the transaction ends.

    Tries ``attempts`` times, 100 ms apart, then raises ObjectLocked.
    """
    _require_transaction()
    key = _advisory_key(namespace, pk)
    for attempt in range(attempts):
        if attempt:
            time.sleep(ADVISORY_RETRY_SECONDS)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [key])
            if cursor.fetchone()[0]:
                return
    raise ObjectLocked
