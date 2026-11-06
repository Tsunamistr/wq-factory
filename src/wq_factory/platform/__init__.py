"""Platform access package."""

from .auth import AuthenticationError, BiometricAuthRequired, Credentials, load_credentials
from .client import PlatformClient, PlatformError

__all__ = [
    "AuthenticationError",
    "BiometricAuthRequired",
    "Credentials",
    "load_credentials",
    "PlatformClient",
    "PlatformError",
]
