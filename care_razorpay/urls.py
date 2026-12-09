from rest_framework.routers import DefaultRouter

from care_razorpay.api.viewsets.health_check import HealthCheckViewSet
from care_razorpay.api.viewsets.payment_link import PaymentLinkViewSet
from care_razorpay.api.viewsets.pos import (
    POSConfigViewSet,
    POSPaymentViewSet,
    POSTerminalViewSet,
)
from care_razorpay.api.viewsets.qr_code import QRCodeViewSet
from care_razorpay.api.viewsets.razorpay_account import RazorpayAccountViewSet
from care_razorpay.api.viewsets.webhook import WebhookViewSet

router = DefaultRouter()

router.register("health_check", HealthCheckViewSet, basename="razorpay__health_check")
router.register("payment_link", PaymentLinkViewSet, basename="razorpay__payment_link")
router.register("qr_code", QRCodeViewSet, basename="razorpay__qr_code")
router.register("webhook", WebhookViewSet, basename="razorpay__webhook")
router.register(
    "razorpay_account", RazorpayAccountViewSet, basename="razorpay__razorpay_account"
)
router.register("pos_config", POSConfigViewSet, basename="razorpay__pos_config")
router.register("pos_terminal", POSTerminalViewSet, basename="razorpay__pos_terminal")
router.register("pos_payment", POSPaymentViewSet, basename="razorpay__pos_payment")

urlpatterns = router.urls
