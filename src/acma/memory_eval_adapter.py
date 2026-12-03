"""Shared evaluation adapter: configuration must succeed before any model call."""
from .provider_native import configure_model


class AdapterConfigError(RuntimeError):
    pass


def configure_and_invoke(model, messages, *, thinking, reasoning_effort, timeout_seconds,
                         configure=None):
    configure = configure or configure_model
    try:
        prepared = configure(model,
                                   {'thinking': thinking, 'reasoning_effort': reasoning_effort},
                                   timeout=timeout_seconds)
    except Exception as error:  # noqa: BLE001 - fail closed before dispatch
        raise AdapterConfigError('adapter_config_failed: ' + type(error).__name__ + ': '
                                 + str(error)[:120]) from error
    return prepared.invoke(messages)
