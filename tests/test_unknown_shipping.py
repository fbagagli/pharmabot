import sqlite3
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from sqlmodel import Session, select
from typer.testing import CliRunner

from pharmabot import database
from pharmabot.database import get_session as real_get_session
from pharmabot.gui.pages import optimization
from pharmabot.main import app
from pharmabot.models import BasketItem, Offer, Pharmacy, ProductCatalog
from pharmabot.services import scraper
from pharmabot.services.basket import optimize_basket
from pharmabot.services.scraping.base import ScrapedOffer
from pharmabot.services.scraping.providers.prezzifarmaco import PrezziFarmacoProvider
from pharmabot.shipping_display import shipping_policy_text

CARD = """
<div class="productCard">
    <img src="/ajax/logo-negozio/625.png" alt="Farmacia del Corso" />
    <span class="price">12,92 €</span>
    {shipping}
</div>
"""


@pytest.mark.parametrize(
    ("shipping", "base", "threshold"),
    [
        ("", None, None),
        ("<span>Spedizione gratuita!</span>", "0", None),
        ('<div class="text-muted small">Spedizione gratuita</div>', "0", None),
        ("<p><span>Spedizione gratuita</span> sopra 39,99 €</p>", None, "39.99"),
        (
            "<div><span>Spedizione gratuita</span> solo per gli iscritti</div>",
            None,
            None,
        ),
        ("<p>Per gli iscritti: <span>Spedizione gratuita</span></p>", None, None),
        ("<span>+ 4,99 € di spedizioni!</span>", "4.99", None),
        ("<span>Spedizione 0,00 €</span>", "0", None),
        ("<span>Spedizione da 0,00 €</span>", None, None),
        ("<span>Spedizione -3,45 €</span>", None, None),
        ("<span>Spedizione 0,000 €</span>", None, None),
        ("<span>Gratis per ordini da 39,99 €</span>", None, "39.99"),
        ("<span>Gratis per ordini da 2 prodotti</span>", None, None),
        (
            "<span>Spedizione gratuita</span><p>Gratis per ordini da 10 €</p>",
            None,
            "10",
        ),
        (
            "<span>Spedizione gratuita</span><p>Gratis per ordini da verificare</p>",
            None,
            None,
        ),
    ],
)
def test_parse_shipping_policy(
    shipping: str, base: str | None, threshold: str | None
) -> None:
    (offer,) = PrezziFarmacoProvider()._parse_html(CARD.format(shipping=shipping))
    assert offer.pharmacy_name == "Farmacia del Corso"
    assert offer.price == Decimal("12.92")
    data = offer.to_dict()
    assert data["price"] == Decimal("12.92")
    assert data["shipping_price"] == (Decimal(base) if base is not None else None)
    assert data["free_shipping_over"] == (
        Decimal(threshold) if threshold is not None else None
    )


def add_product(session: Session, name: str, quantity: int = 1) -> ProductCatalog:
    product = ProductCatalog(name=name)
    session.add(BasketItem(product=product, quantity=quantity))
    session.flush()
    return product


@pytest.mark.parametrize(
    "shipping",
    [
        "<p>Gratis per ordini superiori a 25,84 €</p>",
        "<p><span>Spedizione gratuita</span> sopra 25,84 €</p>",
        "<p><span>Spedizione gratuita</span> oltre 25,84 €</p>",
        "<p><span>Spedizione gratis</span> per ordini superiori ai 25,84 €</p>",
    ],
)
def test_strict_threshold_is_not_met_at_equality(
    session: Session, monkeypatch: pytest.MonkeyPatch, shipping: str
) -> None:
    add_product(session, "Sedivitax", quantity=2)
    (offer,) = PrezziFarmacoProvider()._parse_html(CARD.format(shipping=shipping))
    provider = Mock(scrape=Mock(return_value=[offer]))
    monkeypatch.setattr(scraper, "get_scraper_provider", lambda _: provider)
    (stored,) = scraper.scrape_basket(session)
    assert stored.pharmacy.free_shipping_threshold == Decimal("25.84")
    assert stored.pharmacy.free_shipping_strict is True
    (pending,) = optimize_basket(session)
    assert pending.is_verified is False
    item = session.exec(select(BasketItem)).one()
    item.quantity = 3
    session.flush()
    (verified,) = optimize_basket(session)
    assert verified.is_verified and verified.orders[0].shipping_cost == Decimal(0)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("observations", "cost", "threshold", "conflict"),
    [
        ([("4.99", "39.99"), (None, None)], "4.99", "39.99", False),
        ([(None, "39.99"), ("4.99", None)], "4.99", "39.99", False),
        ([("0", None), ("ambiguous", None)], "0", None, False),
        ([("4.99", "39.99"), ("2.99", "49.99")], None, None, True),
        ([("4.99", "39.99"), (None, "49.99")], None, None, True),
        ([("0", None), (None, "39.99")], None, None, True),
    ],
)
def test_store_shipping_observations(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    reverse: bool,
    observations: list[tuple[str | None, str | None]],
    cost: str | None,
    threshold: str | None,
    conflict: bool,
) -> None:
    add_product(session, "First")
    add_product(session, "Second")
    session.commit()
    rows = []
    for base, free_over in observations:
        row = {"pharmacy": "Farmacia del Corso", "price": Decimal("12.92")}
        if base is not None:
            row["shipping_price"] = base
        if free_over is not None:
            row["free_shipping_over"] = free_over
        rows.append([row])
    if reverse:
        rows.reverse()
    # A final missing observation on a separate run must neither clear a known
    # shipping policy nor resolve a conflict.
    provider = Mock(
        scrape=Mock(
            side_effect=[*rows, [ScrapedOffer("Farmacia del Corso", Decimal("12.92"))]]
        )
    )
    monkeypatch.setattr(scraper, "get_scraper_provider", lambda _: provider)
    assert len(scraper.scrape_basket(session)) == 2
    add_product(session, "Third")
    session.commit()
    assert len(scraper.scrape_basket(session)) == 1

    pharmacy = session.exec(select(Pharmacy)).one()
    assert pharmacy.base_shipping_cost == (Decimal(cost) if cost is not None else None)
    assert pharmacy.free_shipping_threshold == (
        Decimal(threshold) if threshold is not None else None
    )
    assert pharmacy.shipping_conflict is conflict
    assert len(session.exec(select(Offer)).all()) == 3


def test_refresh_shipping_policy(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_product(session, "First")
    add_product(session, "Second")

    def rows(cost: str | None) -> list[ScrapedOffer]:
        return [
            ScrapedOffer("Farmacia", Decimal("12.92"), Decimal(cost) if cost else None)
        ]

    provider = Mock()
    monkeypatch.setattr(scraper, "get_scraper_provider", lambda _: provider)

    def refresh(first: str | None, second: str | None) -> Pharmacy:
        provider.scrape.side_effect = [rows(first), rows(second)]
        assert len(scraper.scrape_basket(session, incremental=False)) == 2
        return session.exec(select(Pharmacy)).one()

    assert refresh("4.99", "4.99").base_shipping_cost == Decimal("4.99")
    assert refresh("5.99", "5.99").base_shipping_cost == Decimal("5.99")
    assert refresh("5.99", "6.99").shipping_conflict
    assert refresh(None, None).shipping_conflict
    recovered = refresh(None, "6.99")
    assert not recovered.shipping_conflict and recovered.base_shipping_cost == Decimal(
        "6.99"
    )
    assert refresh(None, None).base_shipping_cost == Decimal("6.99")

    provider.scrape.side_effect = [rows("7.99"), []]
    assert len(scraper.scrape_basket(session, incremental=False)) == 1
    assert session.exec(select(Pharmacy)).one().shipping_conflict
    assert len(session.exec(select(Offer)).all()) == 2

    add_product(session, "Third")
    provider.scrape.side_effect = [rows("7.99")]
    assert len(scraper.scrape_basket(session, incremental=True)) == 1
    assert session.exec(select(Pharmacy)).one().shipping_conflict


@pytest.mark.parametrize("entry_point", ["cli", "init-db", "gui"])
def test_open_legacy_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry_point: str
) -> None:
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE pharmacy (
                id INTEGER PRIMARY KEY, name VARCHAR NOT NULL UNIQUE,
                base_shipping_cost NUMERIC(5, 2) NOT NULL,
                free_shipping_threshold NUMERIC(6, 2)
            );
            CREATE TABLE productcatalog (
                id INTEGER PRIMARY KEY, minsan VARCHAR, name VARCHAR NOT NULL UNIQUE
            );
            CREATE UNIQUE INDEX ix_productcatalog_minsan ON productcatalog(minsan);
            CREATE TABLE basketitem (
                id INTEGER PRIMARY KEY, quantity INTEGER NOT NULL,
                product_id INTEGER NOT NULL UNIQUE REFERENCES productcatalog(id)
            );
            CREATE TABLE offer (
                id INTEGER PRIMARY KEY, price NUMERIC(6, 2) NOT NULL,
                timestamp DATETIME NOT NULL, pharmacy_id INTEGER NOT NULL REFERENCES pharmacy(id),
                product_id INTEGER NOT NULL REFERENCES productcatalog(id)
            );
            INSERT INTO pharmacy VALUES (625, 'Farmacia del Corso', 0, 39.99);
            INSERT INTO pharmacy VALUES (626, 'Farmacia Beta', 5, 45);
            INSERT INTO productcatalog VALUES (9, '982473682', 'Sedivitax');
            INSERT INTO basketitem VALUES (8, 2, 9);
            INSERT INTO offer VALUES (7, 12.92, '2025-01-01 00:00:00', 625, 9);
        """)
    original = database.create_engine(f"sqlite:///{path}")
    monkeypatch.setattr(database, "engine", original)
    monkeypatch.setattr(database, "_is_connected", False)
    monkeypatch.setattr(database, "get_session", real_get_session)
    if entry_point == "gui":
        database.init_db(str(path))
        assert database.is_connected()
    elif entry_point == "init-db":
        assert CliRunner().invoke(app, ["init-db"]).exit_code == 0
    else:
        result = CliRunner().invoke(app, ["scraper", "list-offers"])
        assert result.exit_code == 0, result.exception
        assert "Sconosciuta" in result.stdout

    with real_get_session() as session:
        offer = session.get(Offer, 7)
        assert offer.price == Decimal("12.92")
        assert offer.product.minsan == "982473682"
        assert session.get(BasketItem, 8).quantity == 2
        assert offer.pharmacy.base_shipping_cost is None
        assert offer.pharmacy.free_shipping_threshold == Decimal("39.99")
        beta = session.get(Pharmacy, 626)
        assert beta.free_shipping_threshold == Decimal(45)
        assert beta.free_shipping_strict is None
        assert beta.shipping_for(Decimal("44.99")) == Decimal(5)
        assert beta.shipping_for(Decimal("45.00")) is None
        assert beta.shipping_for(Decimal("45.01")) == Decimal(0)
        assert "a parità da verificare" in shipping_policy_text(beta)
        add_offers(session, beta, (offer.product, "22.50"))
        pending = next(
            s for s in optimize_basket(session) if s.orders[0].pharmacy == beta
        )
        assert not pending.is_verified and pending.total_cost == Decimal(45)
        assert "a parità da verificare" in optimization.format_solution_text([pending])
        offer.pharmacy.base_shipping_cost = Decimal(0)  # Newly verified free.
        session.commit()

    # Open through a different engine so the schema checks run again.
    database.init_db(str(path))
    with real_get_session() as session:
        assert session.get(Pharmacy, 625).base_shipping_cost == Decimal(0)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def add_offers(
    session: Session, pharmacy: Pharmacy, *offers: tuple[ProductCatalog, str]
) -> None:
    for product, price in offers:
        session.add(Offer(product=product, pharmacy=pharmacy, price=Decimal(price)))


def test_single_order_unknown_and_threshold(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    product = add_product(session, "Sedivitax")
    unknown = Pharmacy(
        name="Farmacia del Corso", free_shipping_threshold=Decimal("25.84")
    )
    known = Pharmacy(name="Farmacia Beta", base_shipping_cost=Decimal("4"))
    add_offers(session, unknown, (product, "12.92"))
    add_offers(session, known, (product, "14"))

    verified, pending = optimize_basket(session, limit="1")
    assert verified.is_verified and verified.total_cost == Decimal("18")
    assert not pending.is_verified and pending.total_cost == Decimal("12.92")
    assert pending.maximum_savings == Decimal("5.08")
    assert pending.orders[0].shipping_cost is None

    cli = CliRunner().invoke(
        app, ["basket", "optimize", "--limit", "1"], env={"COLUMNS": "180"}
    )
    assert cli.exit_code == 0, cli.exception
    for output in (cli.stdout, optimization.format_solution_text([verified, pending])):
        assert output.index("Migliore soluzione verificabile") < output.index(
            "Da verificare"
        )
        assert "Limite inferiore: € 12.92" in output
        assert "Risparmio massimo teorico: € 5.08" in output
        assert "Sconosciuta" in output

    gui = MagicMock()
    monkeypatch.setattr(optimization, "ui", gui)
    optimization.display_results(gui.column(), [verified, pending], {})
    assert gui.expansion.call_args.args[0].startswith("Da verificare")
    (row,) = gui.table.call_args.kwargs["rows"]
    assert row["shipping"] == "Sconosciuta"
    assert row["total_fmt"].startswith("Limite inferiore: € 12.92")
    optimization.save_results([verified, pending])
    assert (
        "Risparmio massimo teorico: € 5.08" in gui.download.call_args.args[0].decode()
    )

    item = session.exec(select(BasketItem)).one()
    item.quantity = 2
    session.flush()
    free, _ = optimize_basket(session)
    assert free.orders[0].shipping_cost == Decimal(0)
    assert free.total_cost == Decimal("25.84")


def test_omit_pending_option_that_cannot_beat_verified_total(session: Session) -> None:
    product = add_product(session, "Sedivitax")
    add_offers(session, Pharmacy(name="Unknown"), (product, "12.92"))
    add_offers(
        session,
        Pharmacy(name="Free", base_shipping_cost=Decimal(0)),
        (product, "12.92"),
    )
    (verified,) = optimize_basket(session)
    assert verified.is_verified


def test_two_orders_keep_verified_assignment_and_cheaper_bound(
    session: Session,
) -> None:
    first, second, third = [add_product(session, name) for name in ("A", "B", "C")]
    threshold = Pharmacy(name="Threshold", free_shipping_threshold=Decimal("12"))
    free = Pharmacy(name="Free", base_shipping_cost=Decimal(0))
    add_offers(session, threshold, (first, "5"), (second, "7"))
    add_offers(session, free, (first, "4"), (third, "1"))

    verified, pending = optimize_basket(session, max_orders=2, limit="0,1")
    assert verified.is_verified and verified.total_cost == Decimal("13")
    assert not pending.is_verified and pending.total_cost == Decimal("12")
    assert pending.maximum_savings == Decimal(1)
    assert pending.order_count == verified.order_count == 2
    assert [
        order.pharmacy.name for order in pending.orders if order.shipping_cost is None
    ] == ["Threshold"]


def test_two_orders_no_price_only_pruning_or_false_winner(session: Session) -> None:
    first = add_product(session, "Sedivitax")
    second = add_product(session, "Other")
    add_offers(session, Pharmacy(name="Farmacia del Corso"), (first, "12.92"))
    for index in range(5):
        shop = Pharmacy(name=f"Missing {index}")
        add_offers(session, shop, (first, "14"))
    best = Pharmacy(name="Known", free_shipping_threshold=Decimal("15.06"))
    add_offers(session, best, (first, "15.06"))
    second_shop = Pharmacy(name="Other pharmacy", base_shipping_cost=Decimal("2.94"))
    add_offers(session, second_shop, (second, "40"))

    verified, pending = optimize_basket(session, max_orders=2, limit="1")
    assert verified.is_verified and verified.total_cost == Decimal("58.00")
    assert pending.total_cost == Decimal("55.86")
    assert pending.maximum_savings == Decimal("2.14")
    assert pending.orders[0].pharmacy.name == "Farmacia del Corso"

    best.free_shipping_threshold = None
    session.flush()
    (pending,) = optimize_basket(session, max_orders=2, limit="1")
    assert pending.total_cost == Decimal("55.86")
    assert pending.maximum_savings is None
    output = optimization.format_solution_text([pending])
    assert "Nessuna soluzione completa con spedizioni verificabili" in output
    assert (
        "Farmacia del Corso\n  Items Cost: € 12.92\n  Shipping: Sconosciuta" in output
    )
