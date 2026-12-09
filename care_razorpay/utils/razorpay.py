import razorpay
import requests

from care_razorpay.settings import plugin_settings

CONNECT_TIMEOUT = 3


class TimeoutSession(requests.Session):
    """Bounds every call the SDK makes; on its own it sets no timeout at all."""

    def request(self, method, url, **kwargs):
        kwargs.setdefault(
            "timeout", (CONNECT_TIMEOUT, plugin_settings.RAZORPAY_REQUEST_TIMEOUT)
        )
        return super().request(method, url, **kwargs)


razorpay_client = razorpay.Client(
    session=TimeoutSession(),
    auth=(
        plugin_settings.RAZORPAY_KEY_ID,
        plugin_settings.RAZORPAY_KEY_SECRET,
    ),
)
