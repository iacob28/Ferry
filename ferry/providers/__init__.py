"""Registered source providers."""

from __future__ import annotations

from .android import AndroidProvider
from .bambu import BambuProvider
from .base import Provider
from .gopro import GoProProvider
from .iphone import IphoneProvider
from .usbstorage import UsbStorageProvider

PROVIDERS: list[type[Provider]] = [GoProProvider, UsbStorageProvider, BambuProvider, IphoneProvider, AndroidProvider]
