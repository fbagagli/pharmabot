import sqlite3
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

from pharmabot import database
from pharmabot.database import get_session as real_get_session
from pharmabot.models import BasketItem, Offer, Pharmacy, ProductCatalog
from pharmabot.services import scraper
from pharmabot.services.scraping.providers.prezzifarmaco import PrezziFarmacoProvider
from pharmabot.shop_links import shop_url

PROFILE_PATH = "/scheda-negozio/farmainforma-343"
PROFILE_URL = f"https://www.prezzifarmaco.it{PROFILE_PATH}"
WEBSITE_URL = "https://www.farmainforma.net"
CARD = f"""
<div class="productCard">
    <a aria-label="farmainforma" href="{PROFILE_PATH}">
        <img src="/ajax/logo-negozio/xs/farmainforma-343.png" alt="farmainforma">
    </a>
    <span class="price">12,92 €</span>
</div>
"""


@pytest.mark.parametrize("profile_status", [200, 429])
def test_scrape_shop_profile_then_use_cache_or_fallback(profile_status: int) -> None:
    requested_profiles = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/982473682", "/927170605"}:
            return httpx.Response(200, text=CARD)
        assert request.url.path == PROFILE_PATH
        requested_profiles.append(str(request.url))
        return httpx.Response(
            profile_status,
            text=f'<p>Home page: <a href="{WEBSITE_URL}">www.farmainforma.net</a></p>',
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = PrezziFarmacoProvider(client=client)
        for minsan in ("982473682", "927170605"):
            (offer,) = provider.scrape(minsan)
            result = offer.to_dict()
            assert result["pharmacy"] == "farmainforma"
            assert result["profile_url"] == PROFILE_URL
            assert shop_url(result["website_url"], result["profile_url"]) == (
                WEBSITE_URL if profile_status == 200 else PROFILE_URL
            )
    assert requested_profiles == [PROFILE_URL]


def test_external_profile_is_ignored() -> None:
    html = CARD.replace(PROFILE_PATH, f"https://other.example{PROFILE_PATH}")
    (offer,) = PrezziFarmacoProvider()._parse_html(html)
    assert offer.profile_url is None
    assert shop_url("javascript:alert(1)", None) is None


def test_keep_saved_website_when_refresh_has_only_profile(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    product = ProductCatalog(name="Sedivitax", minsan="982473682")
    session.add(BasketItem(product=product))
    session.commit()
    profile_available = True

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/982473682":
            return httpx.Response(200, text=CARD)
        assert request.url.path == PROFILE_PATH
        if profile_available:
            return httpx.Response(
                200, text=f'<p>Home page: <a href="{WEBSITE_URL}">Sito</a></p>'
            )
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(
            scraper,
            "get_scraper_provider",
            lambda _: PrezziFarmacoProvider(client=client),
        )
        scraper.scrape_basket(session)
        profile_available = False
        scraper.scrape_basket(session, incremental=False)

    pharmacy = session.exec(select(Pharmacy)).one()
    assert pharmacy.website_url == WEBSITE_URL
    assert pharmacy.profile_url == PROFILE_URL
    assert session.exec(select(Offer)).one().price == Decimal("12.92")


def test_open_database_with_shipping_migration_and_without_shop_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as connection:
        connection.executescript("""
            CREATE TABLE pharmacy (
                id INTEGER PRIMARY KEY, name VARCHAR NOT NULL UNIQUE,
                base_shipping_cost NUMERIC(5, 2), free_shipping_threshold NUMERIC(6, 2),
                free_shipping_strict BOOLEAN, shipping_conflict BOOLEAN NOT NULL
            );
            INSERT INTO pharmacy VALUES (343, 'farmainforma', NULL, 50, 0, 0);
        """)
    monkeypatch.setattr(
        database, "engine", database.create_engine(f"sqlite:///{db_path}")
    )
    monkeypatch.setattr(database, "_is_connected", False)

    with real_get_session() as session:
        pharmacy = session.exec(select(Pharmacy)).one()
        assert pharmacy.name == "farmainforma"
        assert pharmacy.free_shipping_threshold == Decimal("50")
        assert pharmacy.website_url is None
        assert pharmacy.profile_url is None
        pharmacy.website_url = WEBSITE_URL
        session.commit()

    database.init_db(str(db_path))
    with real_get_session() as session:
        assert session.get(Pharmacy, 343).website_url == WEBSITE_URL
