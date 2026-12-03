from decimal import Decimal, InvalidOperation
from typing import Optional
from rich.console import Console
from rich.panel import Panel
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import joinedload
from sqlmodel import Session, delete, select

from pharmabot.models import BasketItem, Offer, Pharmacy, ProductCatalog
from pharmabot.services.scraping import get_scraper_provider
from pharmabot.shop_links import web_url

console = Console()


def _shipping_amount(value: object, maximum: Decimal) -> Decimal | None:
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount <= maximum:
            if amount == amount.quantize(Decimal("0.01")):
                return amount
    except InvalidOperation:
        pass
    return None


def _merge_shipping(
    pharmacy: Pharmacy,
    cost: Decimal | None,
    threshold: Decimal | None,
    strict: bool,
    conflict: bool,
) -> None:
    costs = {
        value for value in (pharmacy.base_shipping_cost, cost) if value is not None
    }
    stored_threshold = pharmacy.free_shipping_threshold
    stored_strict = pharmacy.free_shipping_strict
    conflicting_threshold = (
        stored_threshold is not None
        and threshold is not None
        and (
            stored_threshold != threshold
            or (stored_strict is not None and stored_strict != strict)
        )
    )
    if threshold is None:
        threshold, policy_strict = stored_threshold, stored_strict
    else:
        policy_strict = strict
    # Retain conflicts across products and incremental runs. Missing observations
    # cannot resolve a disagreement, and mixing conflicting terms can underprice orders.
    pharmacy.shipping_conflict |= (
        conflict
        or len(costs) > 1
        or conflicting_threshold
        or (
            Decimal(0) in costs
            and threshold is not None
            and (threshold > 0 or policy_strict)
        )
    )
    if pharmacy.shipping_conflict:
        pharmacy.base_shipping_cost = None
        pharmacy.free_shipping_threshold = None
        pharmacy.free_shipping_strict = False
    else:
        pharmacy.base_shipping_cost = next(iter(costs), None)
        pharmacy.free_shipping_threshold = threshold
        pharmacy.free_shipping_strict = policy_strict


def scrape_product(query: str, provider_name: str = "prezzifarmaco") -> list[dict]:
    """Execute scraping for a single query using the specified scraper provider.

    Returns a list of offer dictionaries.
    """
    provider = get_scraper_provider(provider_name)
    offers = provider.scrape(query)
    return [offer.to_dict() for offer in offers]


def scrape_basket(
    session: Session,
    provider_name: str = "prezzifarmaco",
    incremental: bool = True,
) -> list[Offer]:
    """Scrape product offers for all items in the basket.

    - Fetches BasketItems from DB.
    - If empty, prints a message and returns.
    - If incremental: filters out products that already have offers in the DB.
    - For each item, determines query = product.minsan if product.minsan else product.name.
    - Calls provider .scrape(query).
    - For each offer:
      Find or create Pharmacy(name=..., base_shipping_cost=..., free_shipping_threshold=...).
      Create Offer(price=..., pharmacy=pharmacy, product=product).
      Commit to session.
    - Return the list of created offers.
    """
    console.print(Panel("Starting Basket Scraping...", style="bold magenta"))

    basket_items = session.exec(select(BasketItem)).all()
    if not basket_items:
        console.print("[red]Basket is empty. Nothing to scrape.[/]")
        return []

    created_offers: list[Offer] = []
    provider = get_scraper_provider(provider_name)

    existing_offer_product_ids: set[int] = set()
    if incremental:
        existing_offer_product_ids = set(session.exec(select(Offer.product_id)).all())

    batches = []
    for item in basket_items:
        product = session.get(ProductCatalog, item.product_id)
        if not product:
            console.print(f"[red]Product for basket item {item.id} not found.[/]")
            continue

        if incremental and product.id in existing_offer_product_ids:
            console.print(
                f"[yellow]Skipping {product.name} (already has offers in DB).[/]"
            )
            continue

        query = product.minsan if product.minsan else product.name
        console.print(
            f"\n[bold cyan]Scraping product: {product.name} (Query: {query})[/]"
        )

        try:
            scraped_offers = provider.scrape(query)
        except Exception as e:
            console.print(f"[bold red]Error scraping {product.name}:[/bold red] {e}")
            continue

        if not scraped_offers:
            console.print(f"[yellow]No offers found for {product.name}[/]")
            continue

        console.print(
            f"[green]Found {len(scraped_offers)} offers for {product.name}. Saving to DB...[/]"
        )

        batches.append((product, scraped_offers))

    # Replace historical policies only after a complete refresh. On partial
    # refreshes some retained offers may still rely on the previous evidence.
    full_snapshot = not incremental and len(batches) == len(basket_items)
    refreshed_policies: set[str] = set()
    for product, scraped_offers in batches:
        if not incremental and product.id is not None:
            session.exec(delete(Offer).where(Offer.product_id == product.id))

        for scraped in scraped_offers:
            if isinstance(scraped, dict):
                pharm_name = scraped["pharmacy"]
                raw_price = scraped["price"]
                raw_shipping = scraped.get("shipping_price")
                raw_threshold = scraped.get("free_shipping_over")
                strict = bool(scraped.get("free_shipping_strict", False))
                conflict = bool(scraped.get("shipping_conflict", False))
                website_url = web_url(scraped.get("website_url"))
                profile_url = web_url(scraped.get("profile_url"))
            else:
                pharm_name = scraped.pharmacy_name
                raw_price = scraped.price
                raw_shipping = scraped.shipping_price
                raw_threshold = scraped.free_shipping_over
                strict = scraped.free_shipping_strict
                conflict = scraped.shipping_conflict
                website_url = web_url(scraped.website_url)
                profile_url = web_url(scraped.profile_url)

            price = Decimal(str(raw_price))
            shipping_cost = _shipping_amount(raw_shipping, Decimal("999.99"))
            threshold = _shipping_amount(raw_threshold, Decimal("9999.99"))

            # Acquire SQLite's write lock before reading the policy to merge.
            session.execute(
                insert(Pharmacy)
                .values(name=pharm_name)
                .on_conflict_do_nothing(index_elements=["name"])
            )
            pharmacy = session.exec(
                select(Pharmacy)
                .where(Pharmacy.name == pharm_name)
                .execution_options(populate_existing=True)
            ).one()
            if profile_url and pharmacy.profile_url != profile_url:
                if pharmacy.profile_url is not None:
                    pharmacy.website_url = None
                pharmacy.profile_url = profile_url
            if website_url:
                pharmacy.website_url = website_url
            has_evidence = (
                shipping_cost is not None or threshold is not None or conflict
            )
            if full_snapshot and has_evidence and pharm_name not in refreshed_policies:
                pharmacy.base_shipping_cost = None
                pharmacy.free_shipping_threshold = None
                pharmacy.free_shipping_strict = None
                pharmacy.shipping_conflict = False
                refreshed_policies.add(pharm_name)
            _merge_shipping(pharmacy, shipping_cost, threshold, strict, conflict)

            offer = Offer(
                price=price,
                pharmacy=pharmacy,
                product=product,
            )
            session.add(offer)
            created_offers.append(offer)

    if batches:
        session.commit()

    console.print(Panel("Basket Scraping Complete!", style="bold green"))
    return created_offers


def clear_database(session: Session) -> None:
    """Delete all Offer and Pharmacy records from the database."""
    console.print("[yellow]Clearing all offers and pharmacies...[/]")
    session.exec(delete(Offer))
    session.exec(delete(Pharmacy))
    session.commit()
    console.print("[green]✔ Database cleared.[/]")


def list_offers(
    session: Session,
    product_id: Optional[int] = None,
    pharmacy_id: Optional[int] = None,
) -> list[Offer]:
    """Query Offer table with optional filtering by product or pharmacy."""
    statement = (
        select(Offer)
        .join(ProductCatalog)
        .join(Pharmacy)
        .options(joinedload(Offer.product), joinedload(Offer.pharmacy))
    )

    if product_id is not None:
        statement = statement.where(Offer.product_id == product_id)
    if pharmacy_id is not None:
        statement = statement.where(Offer.pharmacy_id == pharmacy_id)

    statement = statement.order_by(ProductCatalog.name, Offer.price)
    results = session.exec(statement).all()
    return list(results)


def list_pharmacies(
    session: Session,
    name_filter: Optional[str] = None,
) -> list[Pharmacy]:
    """Query Pharmacy table with optional name filtering (case-insensitive)."""
    statement = select(Pharmacy)
    if name_filter:
        statement = statement.where(Pharmacy.name.ilike(f"%{name_filter}%"))
    statement = statement.order_by(Pharmacy.name)
    results = session.exec(statement).all()
    return list(results)
