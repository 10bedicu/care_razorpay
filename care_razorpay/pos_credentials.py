from dataclasses import dataclass

from care_razorpay.models import RazorpayPOSConfig
from care_razorpay.settings import plugin_settings as settings

SOURCE_FACILITY = "facility"
SOURCE_DEPLOYMENT = "deployment"


@dataclass(frozen=True)
class POSCredentials:
    """What the vendor needs with every call. The key never shows in repr()."""

    username: str
    api_key: str
    org_code: str = ""
    source: str = SOURCE_DEPLOYMENT

    def __repr__(self) -> str:
        return f"POSCredentials(source={self.source!r})"


def deployment_configured() -> bool:
    return bool(
        settings.RAZORPAY_POS_BASE_URL
        and settings.RAZORPAY_POS_USERNAME
        and settings.RAZORPAY_POS_APP_KEY
    )


def pos_credentials(facility) -> POSCredentials | None:
    """The credentials POS calls for a facility (or facility pk) use.

    None means POS is not configured for it. The facility's own row wins over
    the deployment settings; an incomplete row is treated as not configured
    rather than sending the facility's payments to the deployment's merchant.
    """
    if not settings.RAZORPAY_POS_BASE_URL:
        return None
    override = (
        RazorpayPOSConfig.objects.filter(facility_id=getattr(facility, "pk", facility))
        .only("username", "api_key", "org_code")
        .first()
    )
    if override is not None:
        if not (override.username and override.api_key):
            return None
        return POSCredentials(
            username=override.username.strip(),
            api_key=override.api_key,
            org_code=override.org_code.strip(),
            source=SOURCE_FACILITY,
        )
    if not (settings.RAZORPAY_POS_USERNAME and settings.RAZORPAY_POS_APP_KEY):
        return None
    return POSCredentials(
        username=settings.RAZORPAY_POS_USERNAME.strip(),
        api_key=settings.RAZORPAY_POS_APP_KEY,
        org_code=settings.RAZORPAY_POS_ORG_CODE.strip(),
        source=SOURCE_DEPLOYMENT,
    )
