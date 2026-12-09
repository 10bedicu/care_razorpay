from typing import Any

import environ
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.signals import setting_changed
from django.dispatch import receiver
from rest_framework.settings import perform_import

from care_razorpay.apps import PLUGIN_NAME

env = environ.Env()


class PluginSettings:  # pragma: no cover
    """
    A settings object that allows plugin settings to be accessed as
    properties. For example:

        from plugin.settings import plugin_settings
        print(plugin_settings.API_KEY)

    Any setting with string import paths will be automatically resolved
    and return the class, rather than the string literal.

    """

    def __init__(
        self,
        plugin_name: str | None = None,
        defaults: dict | None = None,
        import_strings: set | None = None,
        required_settings: set | None = None,
    ) -> None:
        if not plugin_name:
            raise ValueError("Plugin name must be provided")
        self.plugin_name = plugin_name
        self.defaults = defaults or {}
        self.import_strings = import_strings or set()
        self.required_settings = required_settings or set()
        self._cached_attrs = set()
        self.validate()

    def __getattr__(self, attr) -> Any:
        if attr not in self.defaults:
            msg = f"Invalid setting: '{attr}'"
            raise AttributeError(msg)

        # Try to find the setting from user settings, then from environment variables
        val = self.defaults[attr]
        try:
            val = self.user_settings[attr]
        except KeyError:
            try:
                val = env(attr, cast=type(val))
            except environ.ImproperlyConfigured:
                # Fall back to defaults
                pass

        # Coerce import strings into classes
        if attr in self.import_strings:
            val = perform_import(val, attr)

        self._cached_attrs.add(attr)
        setattr(self, attr, val)
        return val

    @property
    def user_settings(self) -> dict:
        if not hasattr(self, "_user_settings"):
            self._user_settings = getattr(settings, "PLUGIN_CONFIGS", {}).get(
                self.plugin_name, {}
            )
        return self._user_settings

    def validate(self) -> None:
        """
        This method handles the validation of the plugin settings.
        It could be overridden to provide custom validation logic.

        the base implementation checks if all the required settings are truthy.
        """
        for setting in self.required_settings:
            if not getattr(self, setting):
                msg = (
                    f'The "{setting}" setting is required. '
                    f'Please set the "{setting}" in the environment or the {PLUGIN_NAME} plugin config.'
                )
                raise ImproperlyConfigured(msg)

    def reload(self) -> None:
        """
        Deletes the cached attributes so they will be recomputed next time they are accessed.
        """
        for attr in self._cached_attrs:
            delattr(self, attr)
        self._cached_attrs.clear()
        if hasattr(self, "_user_settings"):
            delattr(self, "_user_settings")


REQUIRED_SETTINGS = {
    "RAZORPAY_KEY_ID",
    "RAZORPAY_KEY_SECRET",
    "RAZORPAY_WEBHOOK_SECRET",
}

DEFAULTS = {
    "RAZORPAY_KEY_ID": "",
    "RAZORPAY_KEY_SECRET": "",
    "RAZORPAY_WEBHOOK_SECRET": "",
    "RAZORPAY_POLLING_ENABLED": False,
    "RAZORPAY_POLLING_INTERVAL": 10,
    "RAZORPAY_PAYMENT_MAX_AGE": 3600,
    # keep polling a locally expired link this long for late gateway updates
    "RAZORPAY_EXPIRY_GRACE_SECONDS": 900,
    # give up waiting for an unreachable gateway this long after the deadline
    "RAZORPAY_EXPIRY_HARD_CAP_SECONDS": 86400,
    # leave a payment alone this long after the gateway failed to answer about it
    "RAZORPAY_UNREACHABLE_BACKOFF": 120,
    "RAZORPAY_WEBHOOK_REPLAY_INTERVAL": 60,
    "RAZORPAY_WEBHOOK_MAX_ATTEMPTS": 5,
    # seconds Razorpay may take to answer one API call, after a 3 second connect
    "RAZORPAY_REQUEST_TIMEOUT": 8,
    # send captured QR payments on to the facility's Route account
    "RAZORPAY_QR_TRANSFER_ENABLED": False,
    # failed tries after which a transfer is left for a person to look at
    "RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS": 5,
    # seconds between sweeps for transfers that have not gone through
    "RAZORPAY_QR_TRANSFER_RETRY_INTERVAL": 300,
    # never transfer a payment captured longer ago than this many seconds
    "RAZORPAY_QR_TRANSFER_MAX_AGE": 86400,
    # POS Bridge (Ezetap p2padapter); POS is off while the base URL or the
    # credentials are empty. A facility's own credentials replace these three.
    "RAZORPAY_POS_BASE_URL": "",
    "RAZORPAY_POS_USERNAME": "",
    "RAZORPAY_POS_APP_KEY": "",
    "RAZORPAY_POS_ORG_CODE": "",
    "RAZORPAY_POS_CANCEL_PATH": "/api/3.0/p2padapter/cancel",
    # seconds the vendor may take to answer a push, a cancel or a poller status
    # call, after a 3 second connect
    "RAZORPAY_POS_REQUEST_TIMEOUT": 8,
    "RAZORPAY_POS_POLLING_ENABLED": True,
    "RAZORPAY_POS_POLL_INTERVAL": 10,
    # at most one status call per payment this often, however many ask
    "RAZORPAY_POS_STATUS_MIN_INTERVAL": 5,
    # a payment still waiting this long after the push is cancelled
    "RAZORPAY_POS_PAYMENT_TIMEOUT": 150,
    # the vendor may not know a request this soon after accepting it
    "RAZORPAY_POS_NOT_FOUND_GRACE": 30,
    # the terminal and invoice are freed (for review) this long after the push
    "RAZORPAY_POS_HOLD_HARD_CAP": 600,
    # how long a closed payment is still asked about, for a late success
    "RAZORPAY_POS_WATCH_GRACE": 900,
    "RAZORPAY_POS_WATCH_HARD_CAP": 86400,
}

plugin_settings = PluginSettings(
    PLUGIN_NAME, defaults=DEFAULTS, required_settings=REQUIRED_SETTINGS
)


@receiver(setting_changed)
def reload_plugin_settings(*args, **kwargs) -> None:
    setting = kwargs["setting"]
    if setting == "PLUGIN_CONFIGS":
        plugin_settings.reload()
