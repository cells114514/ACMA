"""供应商请求失败的**稳定脱敏分类**（不含上游报文、密钥、端点或原始用户数据）。

分类只用 SDK 的明确异常类型，外加已知状态码：

| 分类 | 判据 |
| --- | --- |
| `timeout` | `openai.APITimeoutError` / `httpx.TimeoutException` / 类名含 Timeout |
| `connection` | `openai.APIConnectionError` / `httpx.TransportError` / 类名含 Connect |
| `response_validation` | `openai.APIResponseValidationError` / `pydantic.ValidationError` / `JSONDecodeError` |
| `http` | 带整数 `status_code` 的异常（`APIStatusError` 及其子类） |
| `unknown` | 其余一切（含无状态码的 `APIError`）：保持原来的 unknown 语义，不猜 |

行为保持不变：**零自动重试**、上层终止逻辑不变；调用方仍然只看到 `ProviderRequestError`。
"""
from __future__ import annotations

import json
import time

try:                                  # 缺少 SDK 时降级为按类名判断
    from openai import (APIConnectionError, APIResponseValidationError, APIStatusError,
                        APITimeoutError, APIError)
except Exception:                     # pragma: no cover - 仅在缺少 SDK 的环境
    APIConnectionError = APIResponseValidationError = APIStatusError = APITimeoutError = None
    APIError = None

try:
    import httpx
except Exception:                     # pragma: no cover
    httpx = None

try:
    from pydantic import ValidationError
except Exception:                     # pragma: no cover
    ValidationError = None

CATEGORIES = ('http', 'timeout', 'connection', 'response_validation', 'unknown')


def attributable_errors():
    """**明确可归因**的异常元组：只含类型确定的传输/校验异常，绝不包含裸 Exception。

    - `openai.APIError`（含 `APIStatusError`/`APIConnectionError`/`APITimeoutError`/
      `APIResponseValidationError`）：SDK 自己包装过的入口；
    - `httpx.TimeoutException` / `httpx.TransportError`：SDK 未包装而直接抛出的传输层异常；
    - `pydantic.ValidationError`、`json.JSONDecodeError`：响应校验/解析层的明确异常。
    """
    found = []
    for candidate in (APIError, APITimeoutError, APIConnectionError, APIResponseValidationError,
                      ValidationError, json.JSONDecodeError,
                      getattr(httpx, 'TimeoutException', None) if httpx else None,
                      getattr(httpx, 'TransportError', None) if httpx else None):
        if isinstance(candidate, type) and not any(candidate is item for item in found):
            found.append(candidate)
    return tuple(found)


TRANSPORT_ERRORS = attributable_errors()


def _is(instance, *classes):
    return any(cls is not None and isinstance(instance, cls) for cls in classes)


def classify(error):
    """返回 (category, status_code)。只看类型与状态码，从不读报文体。"""
    status = getattr(error, 'status_code', None)
    if not isinstance(status, int):
        status = None
    if _is(error, APITimeoutError) or (httpx is not None and _is(error, httpx.TimeoutException)) \
            or 'Timeout' in type(error).__name__:
        return 'timeout', status
    if _is(error, APIConnectionError) or (httpx is not None and _is(error, httpx.TransportError)) \
            or 'Connect' in type(error).__name__:
        return 'connection', status
    if _is(error, APIResponseValidationError) or (ValidationError is not None
                                                  and _is(error, ValidationError)) \
            or _is(error, json.JSONDecodeError):
        return 'response_validation', status
    if status is not None:
        return 'http', status
    return 'unknown', None


def describe(category, status_code=None, elapsed=None, retry='未自动重试'):
    parts = ['分类=' + category]
    if isinstance(status_code, int):
        parts.append('状态码=%d' % status_code)
    if elapsed is not None:
        parts.append('已用时=%.2fs' % float(elapsed))
    return '模型供应商请求失败（' + '，'.join(parts) + '）；' + retry


class ProviderRequestError(RuntimeError):
    """公开错误：稳定分类 + 状态码 + 耗时，绝不夹带上游报文或凭据。"""

    def __init__(self, status_code=None, category=None, elapsed=None, *, error=None, retry='未自动重试'):
        if error is not None:
            category, status_code = classify(error)
        self.category = category or ('http' if isinstance(status_code, int) else 'unknown')
        self.status_code = status_code if isinstance(status_code, int) else None
        self.elapsed = None if elapsed is None else round(float(elapsed), 2)
        super().__init__(describe(self.category, self.status_code, self.elapsed, retry))

    @classmethod
    def from_error(cls, error, started_at=None):
        """按 SDK 异常类型分类并附耗时；不做任何重试。"""
        elapsed = None if started_at is None else max(0.0, time.monotonic() - started_at)
        return cls(None, None, elapsed, error=error)
