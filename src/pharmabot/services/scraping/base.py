from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional
from pharmabot.exceptions import ScraperBlockedError


@dataclass
class ScrapedOffer:
    pharmacy_name: str
    price: Decimal
    shipping_price: Optional[Decimal] = None
    free_shipping_over: Optional[Decimal] = None
    shipping_conflict: bool = False
    free_shipping_strict: bool = False
    website_url: Optional[str] = None
    profile_url: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pharmacy": self.pharmacy_name,
            "price": self.price,
            "shipping_price": self.shipping_price,
            "free_shipping_over": self.free_shipping_over,
            "free_shipping_strict": self.free_shipping_strict,
            "shipping_conflict": self.shipping_conflict,
            "website_url": self.website_url,
            "profile_url": self.profile_url,
        }


class BaseScraperProvider(ABC):
    name: str

    @abstractmethod
    def scrape(self, query: str) -> list[ScrapedOffer]:
        """Scrape product offers for a given MINSAN or search query."""
        pass


__all__ = ["ScrapedOffer", "BaseScraperProvider", "ScraperBlockedError"]
