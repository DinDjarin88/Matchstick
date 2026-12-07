"""Shared data types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# Marketing names for product identifiers (taken from upstream Phosphor's tables).
PRODUCT_NAMES: dict[str, str] = {
    "iPad13,18": "iPad (10th gen)",
    "iPad13,19": "iPad (10th gen)",
    "iPad14,10": 'iPad Air M2 13"',
    "iPad14,11": 'iPad Air M2 13"',
    "iPad14,8": 'iPad Air M2 11"',
    "iPad14,9": 'iPad Air M2 11"',
    "iPad16,1": "iPad mini (7th gen)",
    "iPad16,2": "iPad mini (7th gen)",
    "iPad16,3": 'iPad Pro M4 11"',
    "iPad16,4": 'iPad Pro M4 11"',
    "iPad16,5": 'iPad Pro M4 13"',
    "iPad16,6": 'iPad Pro M4 13"',
    "iPhone13,1": "iPhone 12 mini",
    "iPhone13,2": "iPhone 12",
    "iPhone13,3": "iPhone 12 Pro",
    "iPhone13,4": "iPhone 12 Pro Max",
    "iPhone14,2": "iPhone 13 Pro",
    "iPhone14,3": "iPhone 13 Pro Max",
    "iPhone14,4": "iPhone 13 mini",
    "iPhone14,5": "iPhone 13",
    "iPhone14,6": "iPhone SE (3rd gen)",
    "iPhone14,7": "iPhone 14",
    "iPhone14,8": "iPhone 14 Plus",
    "iPhone15,2": "iPhone 14 Pro",
    "iPhone15,3": "iPhone 14 Pro Max",
    "iPhone15,4": "iPhone 15",
    "iPhone15,5": "iPhone 15 Plus",
    "iPhone16,1": "iPhone 15 Pro",
    "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro",
    "iPhone17,2": "iPhone 16 Pro Max",
    "iPhone17,3": "iPhone 16",
    "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,5": "iPhone 16e",
    "iPhone18,1": "iPhone 17 Pro",
    "iPhone18,2": "iPhone 17 Pro Max",
    "iPhone18,3": "iPhone 17",
    "iPhone18,4": "iPhone Air",
    "iPhone18,5": "iPhone 17e",
    "iPod9,1": "iPod touch (7th gen)",
}


def model_name(product_type: str) -> str:
    """Human name for a product identifier such as ``iPhone17,3``; the identifier itself if unknown."""
    return PRODUCT_NAMES.get(product_type, product_type)


USB = "USB"
NETWORK = "Network"


@dataclass
class Device:
    """A device this computer can currently see."""

    udid: str
    connection: str  # USB or NETWORK: the best route seen (USB wins when both are present)
    via: str = "usbmux"  # "usbmux", or "mobdev2" when found by Bonjour and reached by TCP
    name: str = ""
    product_type: str = ""
    ios_version: str = ""
    device_class: str = ""
    serial: str = ""
    address: str = ""  # network address when reached over Wi-Fi
    paired: bool = False
    wifi_enabled: Optional[bool] = None  # "show this device when on Wi-Fi"; None when unknown
    will_encrypt: Optional[bool] = None  # backup encryption switched on; None when unknown
    error: str = ""  # why details could not be read, if they could not
    transports: list[str] = field(default_factory=list)  # every route seen in this scan
    # More about the device, for show: keys from DETAIL_LABELS, values as text. Empty when unread.
    details: dict[str, str] = field(default_factory=dict)

    @property
    def is_wifi(self) -> bool:
        return self.connection == NETWORK

    @property
    def on_wifi(self) -> bool:
        """Reachable over the network right now (possibly as well as over USB)."""
        return NETWORK in self.transports or self.connection == NETWORK

    @property
    def on_usb(self) -> bool:
        return USB in self.transports or self.connection == USB

    @property
    def model(self) -> str:
        return model_name(self.product_type) or self.device_class or "iOS device"

    @property
    def display_name(self) -> str:
        return self.name or f"Device …{self.short_udid}"

    @property
    def short_udid(self) -> str:
        return self.udid[-8:] if self.udid else "Unknown"

    def to_dict(self) -> dict:
        return {
            "udid": self.udid,
            "name": self.name,
            "model": self.model,
            "product_type": self.product_type,
            "ios_version": self.ios_version,
            "connection": self.connection,
            "via": self.via,
            "address": self.address,
            "paired": self.paired,
            "wifi_enabled": self.wifi_enabled,
            "will_encrypt": self.will_encrypt,
            "transports": list(self.transports),
            "error": self.error,
        }
