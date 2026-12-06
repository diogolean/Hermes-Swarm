"""Provider failures. Messages name the status, not the credential."""

from __future__ import annotations


class InferenceError(RuntimeError):
    """The provider call did not return a usable completion."""


class AuthenticationError(InferenceError):
    """The provider rejected the credential. The value is not included."""


class RateLimitError(InferenceError):
    """The provider returned HTTP 429. The client does not retry."""


class ProviderTimeout(InferenceError):
    """The provider did not answer before the deadline."""


class ProviderUnavailable(InferenceError):
    """A connection failure or an HTTP 5xx response."""


class ProviderNotVerified(InferenceError):
    """The provider is declared and has not been called."""
