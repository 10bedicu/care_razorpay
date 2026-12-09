import logging

from celery import current_app, shared_task

from care.utils.lock import Lock, ObjectLocked
from care_razorpay import payments, pos, transfers, webhooks
from care_razorpay.models import RazorpayPayment, RazorpayQRCode
from care_razorpay.settings import plugin_settings as settings

logger = logging.getLogger(__name__)

POLL_LOCK_KEY = "razorpay:poll_pending_payments"
POLL_LOCK_TIMEOUT = 300


@shared_task(ignore_result=True)
def poll_pending_payments() -> None:
    if not settings.RAZORPAY_POLLING_ENABLED:
        return
    if not RazorpayPayment.objects.filter(status__in=payments.OPEN_STATUSES).exists():
        return
    try:
        with Lock(POLL_LOCK_KEY, POLL_LOCK_TIMEOUT):
            payments.poll_pending_payments()
    except ObjectLocked:
        logger.info("Previous Razorpay poll is still running; skipping this tick")


@shared_task(ignore_result=True)
def poll_pos_payments() -> None:
    # re-checked here: a stale beat entry outlives a settings change
    if not (settings.RAZORPAY_POS_POLLING_ENABLED and settings.RAZORPAY_POS_BASE_URL):
        return
    pos.poll_payments()


@shared_task(ignore_result=True)
def replay_failed_webhook_events() -> None:
    replayed = webhooks.replay_failed()
    if replayed:
        logger.info("Replayed %s failed Razorpay webhook(s)", replayed)


@shared_task(ignore_result=True)
def create_qr_transfer(captured_payment_id: int) -> None:
    """Queued once the settlement that recorded the payment has committed."""
    try:
        transfers.ensure_transfer(captured_payment_id)
    except ObjectLocked:
        logger.info(
            "Razorpay transfer %s is being handled elsewhere; the retry sweep "
            "comes back to it",
            captured_payment_id,
        )


@shared_task(ignore_result=True)
def retry_qr_transfers() -> None:
    if not settings.RAZORPAY_QR_TRANSFER_ENABLED:
        return
    transfers.retry_transfers()


@shared_task(ignore_result=True)
def close_stale_qr(qr_code_id: int) -> None:
    """Retire a QR code that a newer one replaced, once that one is committed."""
    record = (
        RazorpayQRCode.objects.select_related("invoice__account", "invoice__facility")
        .filter(pk=qr_code_id, status=RazorpayQRCode.Status.ACTIVE)
        .first()
    )
    if not record:
        return
    try:
        closed = payments.retire_qr_code(record)
    except Exception:
        logger.exception("Failed to retire Razorpay QR code %s", record.qr_id)
        return
    if not closed:
        logger.error(
            "Razorpay QR code %s was replaced but could not be closed; it is "
            "still active",
            record.qr_id,
        )


@current_app.on_after_finalize.connect
def setup_periodic_tasks(sender, **kwargs) -> None:
    # A no-op beat task every few seconds would still recycle the worker, so
    # the POS poller is only scheduled where POS can be used.
    pos_polling = bool(
        settings.RAZORPAY_POS_POLLING_ENABLED and settings.RAZORPAY_POS_BASE_URL
    )
    if pos_polling:
        interval = settings.RAZORPAY_POS_POLL_INTERVAL
        sender.add_periodic_task(
            interval,
            poll_pos_payments.s().set(expires=interval),
            name="razorpay_poll_pos_payments",
        )
    logger.info(
        "pos_poll scheduled=%s interval=%s base_url_set=%s",
        pos_polling,
        settings.RAZORPAY_POS_POLL_INTERVAL,
        bool(settings.RAZORPAY_POS_BASE_URL),
    )
    sender.add_periodic_task(
        settings.RAZORPAY_WEBHOOK_REPLAY_INTERVAL,
        replay_failed_webhook_events.s(),
        name="razorpay_replay_failed_webhook_events",
    )
    # expiring stale runs stops a backlog of them executing back-to-back
    if settings.RAZORPAY_QR_TRANSFER_ENABLED:
        interval = settings.RAZORPAY_QR_TRANSFER_RETRY_INTERVAL
        sender.add_periodic_task(
            interval,
            retry_qr_transfers.s().set(expires=interval),
            name="razorpay_retry_qr_transfers",
        )
    if settings.RAZORPAY_POLLING_ENABLED:
        interval = settings.RAZORPAY_POLLING_INTERVAL
        sender.add_periodic_task(
            interval,
            poll_pending_payments.s().set(expires=interval),
            name="razorpay_poll_pending_payments",
        )
