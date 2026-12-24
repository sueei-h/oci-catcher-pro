"""OCI API error classification engine combining HTTP status analysis and deny-list safety."""

from __future__ import annotations

import re
from typing import Optional

import oci

from oci_catcher.models import ClassifiedError, RetryCategory


_CAPACITY_PATTERNS = re.compile(
    r"out of host capacity|out of capacity|outofhostcapacity|outofcapacity|"
    r"insufficient capacity|host capacity",
    re.IGNORECASE,
)

_FATAL_CODES = {
    "limitexceeded",
    "quotaviolated",
    "quotaexceeded",
    "notauthenticated",
    "authenticationfailed",
    "notauthorized",
    "authorizationfailed",
    "notauthorizedornotfound",
    "invalidparameter",
    "missingparameter",
    "cannotparseerequest",
    "cannotparserequest",
    "incorrectstate",
    "invalidatedretrytoken",
    "tenantidmismatch",
    "invalidsubnet",
    "invalidimagecompartment",
}

_FATAL_MESSAGE_PATTERNS = re.compile(
    r"does not exist|not found in compartment|invalid ocid|unsubscribed region|"
    r"not subscribed to this region|limit exceeded|quota exceeded|"
    r"service limit|maximum number of|not authorized|authentication failed",
    re.IGNORECASE,
)

_NETWORK_EXCEPTIONS = (
    oci.exceptions.RequestException,
    oci.exceptions.ConnectTimeout,
    ConnectionError,
    TimeoutError,
)


def hint_for_error(status: Optional[int], code: str, message: str) -> Optional[str]:
    """Actionable Vietnamese troubleshooting hint for fatal OCI errors."""
    code_low = (code or "").lower()
    msg_low = (message or "").lower()

    if code_low in ("limitexceeded", "quotaexceeded", "quotaviolated") or "limit" in msg_low:
        return (
            "Bạn đã chạm trần hạn mức Always Free của tài khoản OCI "
            "(Tài khoản mới từ 06/2026: tối đa 2 OCPU / 12 GB ARM; tài khoản cũ/PAYG: 4 OCPU / 24 GB; "
            "AMD Micro: tối đa 2 máy; Tổng ổ cứng Boot + Block Volume: tối đa 200 GB). "
            "Hãy giảm OCPUS/MEMORY_GB xuống (vd: /shape 1 6) hoặc xóa bớt instance/boot volume cũ trên OCI Console."
        )
    if status == 401 or code_low in ("notauthenticated", "authenticationfailed"):
        return (
            "Xác thực API Key thất bại (HTTP 401). Hãy kiểm tra: (1) Fingerprint và Private Key (.pem) khớp với key trên OCI Console, "
            "(2) Region cấu hình đúng là Home Region tài khoản đã đăng ký (OCI trả về 401 nếu gọi vào region chưa subscribe), "
            "(3) Giờ hệ thống VPS đồng bộ NTP chuẩn xác."
        )
    if status in (403, 404) or code_low in ("notauthorizedornotfound", "notauthorized"):
        return (
            "Không tìm thấy tài nguyên hoặc thiếu quyền IAM (HTTP 403/404). "
            "Hãy kiểm tra COMPARTMENT_ID, SUBNET_ID, IMAGE_ID có thuộc cùng Region hiện tại hay không, "
            "hoặc để trống SUBNET_ID / IMAGE_ID để tool tự động dò tìm."
        )
    if code_low == "invalidatedretrytoken":
        return "Retry token cũ đã hết hiệu lực hoặc xung đột tài nguyên đã bị xóa."
    if status == 400 or code_low in ("invalidparameter", "missingparameter"):
        return (
            "Tham số cấu hình máy không hợp lệ (HTTP 400). Kiểm tra lại IMAGE_ID có đúng kiến trúc CPU "
            "(aarch64 cho A1.Flex, x86_64 cho E2.1.Micro) và SUBNET_ID có cho phép gán Public IP không."
        )
    return None


def classify_oci_exception(exc: BaseException) -> ClassifiedError:
    """Classify any exception raised during LaunchInstance into a deterministic RetryCategory."""
    # 1. Pure transport / network timeout (request might have succeeded on OCI!)
    if isinstance(exc, _NETWORK_EXCEPTIONS):
        return ClassifiedError(
            category=RetryCategory.NETWORK_ERROR,
            status=None,
            code=type(exc).__name__,
            message=str(exc).strip() or "Lỗi kết nối mạng / Timeout tới máy chủ OCI",
        )

    # 2. Structured OCI ServiceError
    if isinstance(exc, oci.exceptions.ServiceError):
        status = exc.status
        code = exc.code or f"Http{status}"
        message = (exc.message or "").strip()
        code_low = code.lower()

        # Always check capacity phrase FIRST because OCI returns capacity errors on both HTTP 500 and HTTP 400!
        if _CAPACITY_PATTERNS.search(message) or _CAPACITY_PATTERNS.search(code):
            return ClassifiedError(
                category=RetryCategory.OUT_OF_CAPACITY,
                status=status,
                code=code,
                message=message or "Out of host capacity.",
            )

        # HTTP 429 TooManyRequests -> Exponential Backoff
        if status == 429 or code_low == "toomanyrequests":
            return ClassifiedError(
                category=RetryCategory.THROTTLED,
                status=status or 429,
                code=code,
                message=message or "Too many requests (Rate Limited).",
            )

        # Known non-retryable fatal codes or messages
        if code_low in _FATAL_CODES or _FATAL_MESSAGE_PATTERNS.search(message):
            return ClassifiedError(
                category=RetryCategory.FATAL,
                status=status,
                code=code,
                message=message,
                hint=hint_for_error(status, code, message),
            )

        # HTTP 5xx server-side transient failure
        if status is not None and status >= 500:
            return ClassifiedError(
                category=RetryCategory.SERVER_ERROR,
                status=status,
                code=code,
                message=message or "OCI Internal/Gateway Server Error.",
            )

        # Other 4xx errors (400..499 except 429 and capacity): bad request, stop immediately
        if status is not None and 400 <= status < 500:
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

    # 3. Local config / validation errors raised by OCI SDK
    if isinstance(exc, (oci.exceptions.ConfigFileNotFound, oci.exceptions.InvalidConfig, oci.exceptions.InvalidKeyFilePath)):
        return ClassifiedError(
            category=RetryCategory.FATAL,
            status=None,
            code=type(exc).__name__,
            message=str(exc),
            hint="Kiểm tra lại đường dẫn file ~/.oci/config và quyền đọc file Private Key (.pem).",
        )

    # 4. Any other unexpected Python / SSL / socket glitch -> keep alive via safety valve
    msg = str(exc).strip() or repr(exc)
    if "timed out" in msg.lower() or "connection" in msg.lower() or "eof" in msg.lower() or "reset" in msg.lower():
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
