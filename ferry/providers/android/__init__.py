"""Android phones on USB: over ADB when USB debugging is allowed, otherwise File transfer (MTP)."""

from .provider import AndroidProvider

__all__ = ["AndroidProvider"]
