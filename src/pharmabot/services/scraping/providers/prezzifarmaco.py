import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from typing import Optional
from urllib.parse import quote_plus, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from pharmabot.exceptions import IncompleteOffersError, ScraperBlockedError
from pharmabot.services.scraping.base import BaseScraperProvider, ScrapedOffer
from pharmabot.shop_links import web_url

logger = logging.getLogger(__name__)
SHOP_PROFILE_PATH = re.compile(r"/scheda-negozio/[\w-]+-\d+/?")

PACK_SIZE = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?)[ -]*(ml|mg|mcg|g|kg|compresse|capsule|bustine)\b",
    re.I,
)


SHIPPING_AMOUNT = r"\d{1,3}(?:[.,]\d{1,2})?"
CURRENCY = r"(?:€|euro)"
SHIPPING_COST = re.compile(
    rf"(?:spedizion[ei]\s*:?\s*(?:{CURRENCY}\s*)?({SHIPPING_AMOUNT})\s*(?:{CURRENCY})?"
    rf"|\+\s*({SHIPPING_AMOUNT})\s*{CURRENCY}\s*di spedizion[ei])[.!]?",
    re.I,
)
FREE_SHIPPING = re.compile(r"spedizion[ei] (?:gratis|gratuit[ae])[.!]?", re.I)
FREE_THRESHOLD_PREFIX = (
    r"(?:gratis|spedizion[ei] (?:sono )?(?:gratis|gratuit[ae]))(?: per ordini)? "
    r"(?P<comparator>superiori (?:ai?|i)|a partire da|da|sopra|oltre)\b"
)
FREE_THRESHOLD = re.compile(
    rf"{FREE_THRESHOLD_PREFIX}\s*"
    r"(?P<currency>(?:€\s*)+)?"
    r"(?P<amount>\d{1,4}(?:[.,]\d{1,2})?)(?![\d.,]\d|[\d%])"
    rf"(?(currency)(?=\s|€|[.,]|$)|\s*{CURRENCY}(?!\w))",
    re.I,
)


def pack_sizes(name: str) -> set[tuple[Decimal, str]]:
    return {
        (Decimal(amount.replace(",", ".")), unit.lower())
        for amount, unit in PACK_SIZE.findall(name)
    }


def clean_price(price_str: str) -> Decimal:
    """Extract price decimal from a string formatted e.g. as '12,50 €' or '12.50'."""
    if not price_str:
        return Decimal("0.00")
    match = re.search(r"(\d+[\.,]\d{2})", price_str)
    if match:
        return Decimal(match.group(1).replace(",", "."))
    match_int = re.search(r"\b(\d+)\b", price_str)
    if match_int:
        return Decimal(match_int.group(1)).quantize(Decimal("0.01"))
    return Decimal("0.00")


class PrezziFarmacoProvider(BaseScraperProvider):
    name: str = "prezzifarmaco"
    base_url: str = "https://www.prezzifarmaco.it"

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = 15.0,
        client: Optional[httpx.Client] = None,
    ):
        if base_url:
            self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
        }
        self._client = client or httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            headers=self.headers,
        )
        self._shop_websites: dict[str, str | None] = {}
        self._shop_lookup_blocked = Event()

    def scrape(self, query: str) -> list[ScrapedOffer]:
        """Scrape offers from PrezziFarmaco for a MINSAN code or query string."""
        normalized_query = query.strip()
        if not normalized_query:
            return []

        # Use a direct lookup for a nine-digit MINSAN.
        minsan_match = re.match(r"^(\d{9})(?!\d)", normalized_query)
        requested_minsan = minsan_match[1] if minsan_match else None
        response = None

        if requested_minsan is not None:
            minsan_url = f"{self.base_url}/{requested_minsan}"
            try:
                response = self._client.get(minsan_url)
                if response.status_code == 404:
                    response = None
            except httpx.HTTPError as e:
                logger.warning(f"Error requesting MINSAN URL {minsan_url}: {e}")
                response = None

        if response is None:
            # 1. First attempt to resolve product via PrezziFarmaco Elasticsearch index
            resolved = self._search_product_by_text(normalized_query)
            if resolved:
                minsan, slug = resolved
                product_url = (
                    f"{self.base_url}/{minsan}-{slug}"
                    if slug
                    else f"{self.base_url}/{minsan}"
                )
                try:
                    response = self._client.get(product_url)
                except httpx.HTTPError as e:
                    logger.warning(
                        f"Error requesting resolved product URL {product_url}: {e}"
                    )
                    response = None

            # 2. Fallback to /cerca?query=... if not resolved or failed
            if response is None:
                cerca_url = (
                    f"{self.base_url}/cerca?query={quote_plus(normalized_query)}"
                )
                try:
                    response = self._client.get(cerca_url)
                except httpx.HTTPError as e:
                    logger.error(f"Error querying search URL {cerca_url}: {e}")
                    return []

        # Check for captcha or blocking
        if "captcha" in str(response.url) or response.status_code in (403, 429):
            raise ScraperBlockedError(
                f"PrezziFarmaco request blocked by captcha or rate limiting "
                f"(status={response.status_code}, url={response.url})"
            )

        if response.status_code != 200:
            logger.warning(
                f"Unexpected status code {response.status_code} for query '{query}'"
            )
            return []

        product_code = re.match(r"/(\d{9})(?:-|/|$)", response.url.path)
        if requested_minsan is not None and (
            product_code is None or product_code[1] != requested_minsan
        ):
            logger.warning(
                "Could not verify MINSAN %s from PrezziFarmaco URL %s",
                requested_minsan,
                response.url,
            )
            return []

        soup = BeautifulSoup(response.text, "html.parser")
        requested_sizes = pack_sizes(normalized_query)
        title = soup.find("h1")
        if requested_sizes and (
            title is None
            or not requested_sizes <= pack_sizes(title.get_text(" ", strip=True))
        ):
            logger.warning("Could not verify the requested pack size for %r", query)
            return []

        offers = self._parse_html(response.text)
        count = re.search(
            r"Confronta\s+(\d+)\s+offerte", soup.get_text(" ", strip=True), re.I
        )
        expected = int(count.group(1)) if count else None
        if product_code and soup.select_one("#loadMoreOfferts"):
            code = product_code.group(1)
            for page in range(2 if offers else 1, 101):
                try:
                    batch = self._client.get(
                        f"{self.base_url}/ajax/offerts/{code}/{page}",
                        params={"ord": "", "qty": 1},
                    )
                    if batch.status_code == 204:
                        break
                    batch.raise_for_status()
                    new_offers = [
                        offer
                        for offer in self._parse_html(batch.text)
                        if offer not in offers
                    ]
                    if not new_offers:
                        raise IncompleteOffersError(
                            f"PrezziFarmaco returned no new offers for {query!r} on page {page}"
                        )
                    offers.extend(new_offers)
                except httpx.HTTPError as exc:
                    raise IncompleteOffersError(
                        f"Could not finish loading PrezziFarmaco offers for {query!r}: {exc}"
                    ) from exc
            else:
                raise IncompleteOffersError(
                    f"PrezziFarmaco pagination limit reached for {query!r}"
                )
        if expected is not None and len(offers) < expected:
            raise IncompleteOffersError(
                f"PrezziFarmaco returned {len(offers)} of {expected} advertised offers for {query!r}"
            )
        self._load_shop_websites(offers)
        return offers

    def _load_shop_websites(self, offers: list[ScrapedOffer]) -> None:
        profiles = dict.fromkeys(
            offer.profile_url for offer in offers if offer.profile_url
        )
        missing = [
            profile for profile in profiles if profile not in self._shop_websites
        ]
        if missing and not self._shop_lookup_blocked.is_set():
            # The same shop usually appears on multiple products. Reuse its link
            # and limit concurrent profile requests to PrezziFarmaco.
            with ThreadPoolExecutor(max_workers=4) as pool:
                self._shop_websites.update(
                    zip(missing, pool.map(self._shop_website, missing))
                )
        for offer in offers:
            if offer.profile_url:
                offer.website_url = self._shop_websites.get(offer.profile_url)

    def _shop_website(self, profile_url: str) -> str | None:
        if self._shop_lookup_blocked.is_set():
            return None
        try:
            response = self._client.get(profile_url, follow_redirects=False, timeout=3)
        except httpx.RequestError as exc:
            logger.debug(
                "Could not load PrezziFarmaco shop profile %s: %s", profile_url, exc
            )
            return None
        if response.status_code in (403, 429) or "captcha" in response.headers.get(
            "Location", ""
        ):
            self._shop_lookup_blocked.set()
            return None

        website = None
        if response.is_success:
            soup = BeautifulSoup(response.text, "html.parser")
            for paragraph in soup.find_all("p"):
                if paragraph.get_text(" ", strip=True).lower().startswith("home page:"):
                    link = paragraph.find("a", href=True)
                    if link:
                        website = web_url(link.get("href"))
                    break
        return website

    def _search_product_by_text(
        self, query: str
    ) -> Optional[tuple[str, Optional[str]]]:
        """Search PrezziFarmaco's searchkit Elasticsearch endpoint for matching products.

        Returns a tuple of (minsan, slug) if found, else None.
        """
        search_url = f"{self.base_url}/ajax/searchkit/_msearch"
        query_body = {
            "query": {
                "multi_match": {
                    "query": query,
                    "fields": [
                        "descrizioneseo^3",
                        "seo_nome^3",
                        "brand^2",
                        "autocomplete^2",
                        "categoria1",
                        "categoria2",
                    ],
                }
            },
            "size": 20,
        }
        ndjson = (
            f"{json.dumps({'index': 'prodotti-index'})}\n{json.dumps(query_body)}\n"
        )
        try:
            resp = self._client.post(
                search_url,
                content=ndjson,
                headers={"Content-Type": "application/json"},
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            hits = data.get("responses", [{}])[0].get("hits", {}).get("hits", [])
            requested_sizes = pack_sizes(query)
            requested_code = re.match(r"^(\d{9})(?!\d)", query)
            for hit in hits:
                src = hit.get("_source", {})
                minsan = src.get("codice_ministeriale")
                slug = src.get("slug")
                if not minsan or (requested_code and str(minsan) != requested_code[1]):
                    continue
                candidate_name = str(slug or "").replace("-", " ")
                if requested_sizes <= pack_sizes(candidate_name):
                    return str(minsan), str(slug) if slug else None
        except Exception as e:
            logger.warning(f"Error searching product by text '{query}': {e}")
        return None

    def _parse_html(self, html_content: str) -> list[ScrapedOffer]:
        """Parse PrezziFarmaco product page HTML into list of ScrapedOffer."""
        soup = BeautifulSoup(html_content, "html.parser")
        card_elements = soup.find_all("div", class_="productCard")
        offers: list[ScrapedOffer] = []

        for card in card_elements:
            # Skip recommendation / carousel slides
            classes = card.get("class", [])
            if "swiper-slide" in classes:
                continue

            # 1. Pharmacy Name
            merchant_el = card.find("a", href=re.compile(r"/scheda-negozio/"))
            pharmacy_name = self._extract_pharmacy_name(card, merchant_el)
            profile_url = self._shop_profile_url(merchant_el)

            # 2. Price
            price = self._extract_price(card)
            if price is None:
                continue

            shipping_price, free_shipping_over, strict, conflict = (
                self._extract_shipping_policy(card)
            )

            offers.append(
                ScrapedOffer(
                    pharmacy_name=pharmacy_name,
                    price=price,
                    shipping_price=shipping_price,
                    free_shipping_over=free_shipping_over,
                    free_shipping_strict=strict,
                    shipping_conflict=conflict,
                    profile_url=profile_url,
                )
            )

        return offers

    def _shop_profile_url(self, merchant: Tag | None) -> str | None:
        if merchant is None:
            return None
        href = merchant.get("href")
        if not isinstance(href, str):
            return None
        try:
            url = urlsplit(urljoin(self.base_url, href))
        except ValueError:
            return None
        base = urlsplit(self.base_url)
        if (url.scheme, url.netloc) == (
            base.scheme,
            base.netloc,
        ) and SHOP_PROFILE_PATH.fullmatch(url.path):
            return urljoin(self.base_url, url.path.rstrip("/"))
        return None

    def _extract_pharmacy_name(self, card: Tag, merchant_el: Tag | None) -> str:
        """Extract pharmacy name from card, falling back to 'Unknown'."""
        img = card.find("img", src=re.compile(r"ajax/logo-negozio", re.I))
        if not img:
            img = card.find("img", srcset=re.compile(r"ajax/logo-negozio", re.I))

        if img and img.get("alt"):
            alt_text = img["alt"].strip()
            if alt_text:
                return alt_text

        if merchant_el:
            m_img = merchant_el.find("img")
            if m_img and m_img.get("alt") and m_img["alt"].strip():
                return m_img["alt"].strip()
            if merchant_el.get("aria-label") and merchant_el["aria-label"].strip():
                return merchant_el["aria-label"].strip()
            text = merchant_el.get_text(strip=True)
            if text:
                return text

        return "Unknown"

    def _extract_price(self, card) -> Optional[Decimal]:
        """Extract item price from card."""
        price_el = card.find(
            lambda el: el.name in ["span", "p", "div"]
            and (
                any(
                    c in el.get("class", [])
                    for c in ["price", "basic_price", "nero", "text-bigger"]
                )
                or ("€" in el.get_text() and "spedizion" not in el.get_text().lower())
            )
        )
        if price_el:
            m = re.search(r"(\d+[\.,]\d{2})", price_el.get_text())
            if m:
                return clean_price(m.group(1))

        # Fallback regex in card text
        m = re.search(r"(\d+[\.,]\d{2})\s*€", card.get_text())
        if m:
            return clean_price(m.group(1))

        return None

    def _extract_shipping_policy(
        self, card: Tag
    ) -> tuple[Optional[Decimal], Optional[Decimal], bool, bool]:
        """Read explicit rates and minimums without treating badges as policy text."""
        card_text = " ".join(card.get_text(" ", strip=True).split())
        thresholds = {
            (
                Decimal(match["amount"].replace(",", ".")),
                match["comparator"].lower() not in {"da", "a partire da"},
            )
            for match in FREE_THRESHOLD.finditer(card_text)
        }
        rates: set[Decimal] = set()
        has_conditions = bool(re.search(FREE_THRESHOLD_PREFIX, card_text, re.I))
        has_conditions |= bool(
            re.search(
                r"spedizion[ei] (?:gratis|gratuit[ae])\s+(?:solo|se|per|con|su|a|in|dopo|sopra|oltre)\b",
                card_text,
                re.I,
            )
        )
        for element in card.find_all(["span", "div", "p"]):
            text = " ".join(element.get_text(" ", strip=True).split())
            free_badge = FREE_SHIPPING.fullmatch(text)
            paid_badge = SHIPPING_COST.fullmatch(text)
            if not (free_badge or paid_badge) and {"text-muted", "small"}.issubset(
                element.get("class", [])
            ):
                has_conditions |= bool(
                    re.search(r"spedizion|gratuit|gratis|ordine minimo", text, re.I)
                )
            if free_badge:
                paragraph = element.find_parent("p")
                if paragraph is None or FREE_SHIPPING.fullmatch(
                    " ".join(paragraph.stripped_strings)
                ):
                    rates.add(Decimal(0))
            elif paid_badge:
                rates.add(Decimal((paid_badge[1] or paid_badge[2]).replace(",", ".")))

        if thresholds or has_conditions:
            # A free badge can describe this offer at its displayed product price.
            # It does not establish a rate for orders below the minimum.
            rates.discard(Decimal(0))

        if len(rates) > 1 or len(thresholds) > 1:
            return None, None, False, True
        threshold, strict = next(iter(thresholds), (None, False))
        return next(iter(rates), None), threshold, strict, False
