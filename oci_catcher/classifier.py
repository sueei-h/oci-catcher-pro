"""OCI API error classification engine.

Order of precedence (eliminating false-positive fatal exits):
1. Pure transport/socket/timeout exceptions -> NETWORK_ERROR (preserve opc-retry-token).
2. Capacity phrases on ANY HTTP status (400, 500, 503) -> OUT_OF_CAPACITY.
3. HTTP 429 or TooManyRequests code (extracting Retry-After header if present) -> THROTTLED.
4. HTTP 5xx (>= 500) or transient 409 Conflict -> SERVER_ERROR (always retryable, never fatal).
5. Genuine fatal 4xx codes / messages (LimitExceeded, 401, 403, 404, InvalidParameter) -> FATAL.
   Note: `is_limit_exceeded=True` flags quota errors so CatcherWorker can run live instance
   reconciliation first in case the target VM was actually created during a prior dropped packet!
6. Unrecognized exceptions -> UNKNOWN_TRANSIENT (guarded by max_consecutive_unknown).
"""

from __future__ import annotations

import re
from typing import Any, Optional

import oci

from oci_catcher.models import ClassifiedError, RetryCategory


_CAPACITY_PATTERNS = re.compile(
    r"out of host capacity|out of capacity|outofhostcapacity|outofcapacity|"
    r"insufficient capacity|no capacity|host capacity|capacity is not available",
    re.IGNORECASE,
)

_THROTTLE_CODES = {
    "toomanyrequests",
    "throttled",
    "ratelimitexceeded",
}

_LIMIT_CODES = {
    "limitexceeded",
    "quotaviolated",
    "quotaexceeded",
}

_TRANSIENT_4XX_CODES = {
    "conflict",
    "incorrectstate",  # Sometimes VNIC/Subnet state is briefly transitioning
}

_FATAL_4XX_CODES = {
    "notauthenticated",
    "authenticationfailed",
    "notauthorized",
    "authorizationfailed",
    "notauthorizedornotfound",
    "invalidparameter",
    "missingparameter",
    "cannotparseerequest",
    "cannotparserequest",
    "invalidatedretrytoken",
    "tenantidmismatch",
    "invalidsubnet",
    "invalidimagecompartment",
}

_FATAL_4XX_MESSAGES = re.compile(
    r"does not exist|not found in compartment|invalid ocid|unsubscribed region|"
    r"not subscribed to this region|not authorized|authentication failed",
    re.IGNORECASE,
)

_LIMIT_MESSAGES = re.compile(
    r"limit exceeded|quota exceeded|service limits were exceeded|maximum number of",
    re.IGNORECASE,
)

_NETWORK_EXCEPTIONS = (
    oci.exceptions.RequestException,
    oci.exceptions.ConnectTimeout,
    ConnectionError,
    TimeoutError,
)


def _extract_retry_after(headers: Any) -> Optional[float]:
    if not headers:
        return None
    try:
        for k, v in dict(headers).items():
            if str(k).lower() == "retry-after":
                val = float(str(v).strip())
                if 0 < val <= 600:
                    return val
    except (ValueError, TypeError):
        pass
    return None


def hint_for_error(status: Optional[int], code: str, message: str) -> Optional[str]:
    """Concise Vietnamese troubleshooting hint for non-retryable OCI errors."""
    code_low = (code or "").lower()
    msg_low = (message or "").lower()

    if code_low in _LIMIT_CODES or _LIMIT_MESSAGES.search(msg_low):
        return (
            "Cham tran han muc tai khoan OCI (Free moi sau 06/2026: 2 OCPU / 12 GB ARM; "
            "Free cu hoac PAYG: 4 OCPU / 24 GB ARM; AMD Micro: 2 may; Tong o cung: 200 GB). "
            "Dung /shape 1 6 hoac /shape 2 12 tren Telegram, hoac xoa instance/boot volume cu."
        )
    if status == 401 or code_low in ("notauthenticated", "authenticationfailed"):
        return (
            "Loi xac thuc API Key (HTTP 401): Kiem tra Fingerprint, Private Key (.pem), "
            "Region phai dung Home Region da dang ky, va dong ho VPS dong bo NTP."
        )
    if status in (403, 404) or code_low in ("notauthorizedornotfound", "notauthorized"):
        return (
            "Khong tim thay OCID hoac thieu quyen IAM (HTTP 403/404): Kiem tra COMPARTMENT_ID, "
            "SUBNET_ID, IMAGE_ID co cung Region hay khong (hoac de trong de tu dong do tim)."
        )
    if code_low == "invalidatedretrytoken":
        return "Retry token cu da het hieu luc."
    if status == 400 or code_low in ("invalidparameter", "missingparameter"):
        return (
            "Tham so cau hinh khong hop le (HTTP 400): Kiem tra IMAGE_ID dung kien truc CPU "
            "(aarch64 cho A1.Flex, x86_64 cho E2.1.Micro) va SUBNET_ID ho tro Public IP."
        )
    return None


def classify_oci_exception(exc: BaseException) -> ClassifiedError:
    """Classify an exception from OCI SDK into a deterministic RetryCategory."""
    if isinstance(exc, _NETWORK_EXCEPTIONS):
        return ClassifiedError(
            category=RetryCategory.NETWORK_ERROR,
            status=None,
            code=type(exc).__name__,
            message=str(exc).strip() or "Network timeout / connection error",
        )

    if isinstance(exc, oci.exceptions.ServiceError):
        status = exc.status
        code = (exc.code or f"Http{status or 'Error'}").strip()
        message = (exc.message or "").strip()
        code_low = code.lower()

        # 1. Capacity phrases win regardless of HTTP 400 / 500 / 503 status
        if _CAPACITY_PATTERNS.search(message) or _CAPACITY_PATTERNS.search(code):
            return ClassifiedError(
                category=RetryCategory.OUT_OF_CAPACITY,
                status=status,
                code=code,
                message=message or "Out of host capacity.",
            )

        # 2. Throttling / Rate limit (HTTP 429 or TooManyRequests code)
        if status == 429 or code_low in _THROTTLE_CODES or "too many requests" in message.lower():
            return ClassifiedError(
                category=RetryCategory.THROTTLED,
                status=status or 429,
                code=code,
                message=message or "Too many requests",
                retry_after=_extract_retry_after(getattr(exc, "headers", None)),
            )

        # 3. HTTP 5xx is ALWAYS an OCI server-side transient failure (never fatal!)
        if status is not None and status >= 500:
            return ClassifiedError(
                category=RetryCategory.SERVER_ERROR,
                status=status,
                code=code,
                message=message or "OCI Server Error",
            )

        # 4. Quota / Service Limit exceeded (4xx) -> flagged for live reconciliation check
        if code_low in _LIMIT_CODES or _LIMIT_MESSAGES.search(message):
            return ClassifiedError(
                category=RetryCategory.FATAL,
                status=status,
                code=code,
                message=message,
                hint=hint_for_error(status, code, message),
                is_limit_exceeded=True,
            )

        # 5. Transient 409 state conflicts
        if status == 409 or code_low in _TRANSIENT_4XX_CODES:
            return ClassifiedError(
                category=RetryCategory.SERVER_ERROR,
                status=status,
                code=code,
                message=message or "Transient resource state conflict",
            )

        # 6. Non-retryable 4xx client/auth/config errors
        if (
            code_low in _FATAL_4XX_CODES
            or _FATAL_4XX_MESSAGES.search(message)
            or (status is not None and 400 <= status < 500)
        ):
            return ClassifiedError(
                category=RetryCategory.FATAL,
                status=status,
                code=code,
                message=message,
                hint=hint_for_error(status, code, message),
            )

        return ClassifiedError(
            category=RetryCategory.UNKNOWN_TRANSIENT,
            status=status,
            code=code,
            message=message,
        )

    if isinstance(
        exc,
        (
            oci.exceptions.ConfigFileNotFound,
            oci.exceptions.InvalidConfig,
            oci.exceptions.InvalidKeyFilePath,
        ),
    ):
        return ClassifiedError(
            category=RetryCategory.FATAL,
            status=None,
            code=type(exc).__name__,
            message=str(exc),
            hint="Kiem tra duong dan ~/.oci/config va file Private Key (.pem).",
        )

    msg = str(exc).strip() or repr(exc)
    msg_low = msg.lower()
    if any(tok in msg_low for tok in ("timed out", "timeout", "connection", "eof", "reset", "broken pipe", "ssl")):
        return ClassifiedError(
            category=RetryCategory.NETWORK_ERROR,
            status=None,
            code=type(exc).__name__,
            message=msg,
        )

    return ClassifiedError(
        category=RetryCategory.UNKNOWN_TRANSIENT,
        status=None,
        code=type(exc).__name__,
        message=msg,
    )
