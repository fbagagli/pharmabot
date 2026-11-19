# AGENTS.md

## Project Overview
Pharmabot is a Python CLI and native GUI application to compare Italian pharmaceutical/medication prices across online pharmacies. It supports searching products by MINSAN code or product name, managing product catalogs and shopping baskets, scraping pricing and shipping details (via PrezziFarmaco), and optimizing orders to minimize total basket cost (item prices + shipping thresholds).

- **Runtime / Environment**: Python >=3.10, <3.14 (Python 3.12 recommended), managed with `uv`.
- **Frameworks**: Typer (CLI), NiceGUI (native GTK/WebKit GUI), SQLModel / SQLAlchemy (SQLite ORM), HTTPX + BeautifulSoup4 (scraping), Pydantic (data validation).

## Repository Map
```
├── gui_launcher.py          # Entrypoint for standalone/frozen native GUI execution
├── pyproject.toml           # Project metadata, dependencies, script definitions, pytest config
├── src/pharmabot/
│   ├── main.py              # Root Typer CLI application entrypoint
│   ├── database.py          # SQLite engine, session generator (`get_session`), schema creation
│   ├── models.py            # SQLModel entities (ProductCatalog, Pharmacy, BasketItem, Offer)
│   ├── basket.py, catalog.py, scraper.py # Typer CLI sub-commands
│   ├── services/
│   │   ├── basket.py        # Basket business logic
│   │   ├── catalog.py       # Catalog operations (CRUD on products)
│   │   ├── price_optimizer.py # Combinatorial order & shipping cost optimization
│   │   ├── scraper.py       # Orchestration for scraping single items or baskets
│   │   └── scraping/        # Modular provider architecture (BaseScraperProvider, registry)
│   │       └── providers/prezzifarmaco.py # PrezziFarmaco scraping provider
│   └── gui/
│       ├── app.py           # NiceGUI setup, tab navigation, native runner
│       └── pages/           # UI tabs (home, catalog, basket, scraper, optimization)
└── tests/                   # Pytest suite (unit and @pytest.mark.e2e tests)
```

## Essential Commands

### Environment & Dependencies
```bash
uv sync                      # Install dependencies into .venv
```

### Running the Application
```bash
uv run pharmabot --help      # Run CLI help
uv run pharmabot init-db     # Initialize SQLite database schema
uv run pharmabot gui         # Launch native GUI via CLI
uv run pharmabot-gui         # Alternative direct GUI entrypoint
```

### Testing
```bash
uv run pytest -m "not e2e"   # Run fast unit tests (excludes live network tests)
uv run pytest -m "e2e"       # Run end-to-end tests requiring internet connection
uv run pytest tests/test_catalog.py # Run a single test file
```

### Code Quality & Formatting
```bash
uv run ruff check .          # Lint codebase
uv run ruff check . --fix    # Automatically fix fixable lint issues
uv run ruff format .         # Format code according to project style
```

## Architecture & Code Conventions

- **Type Hints**: Fully typed Python with strict type annotations is required on all function arguments and return values.
- **Naming Conventions**: All code identifiers, comments, and commit messages must be in English.
- **Currency & Precision**: Use `Decimal` for all prices, shipping rates, and financial thresholds in models and services. Do not use floating-point types for monetary calculations.
- **Database Sessions**:
  - Always obtain DB sessions via the `get_session()` context manager (`from pharmabot.database import get_session`).
  - Unit tests automatically override `get_session` using an in-memory SQLite fixture in `conftest.py`. Never hardcode raw engine connections in business logic.
- **Scraping Architecture**:
  - All web scraping logic must subclass `BaseScraperProvider` (`src/pharmabot/services/scraping/base.py`) and be registered in `src/pharmabot/services/scraping/registry.py`.
  - Providers should return structured `ScrapedOffer` objects.
  - Handle rate limits, network anomalies, and anti-scraping blocks gracefully using `tenacity` retries and raising `ScraperBlockedError`.

## Guardrails & Boundaries

- **Never perform network requests in unit tests**: All network calls in tests outside `@pytest.mark.e2e` must be mocked (`httpx`, `BeautifulSoup`).
- **Never commit database files or secrets**: `pharmabot.db`, virtual environments, and `.env` files are git-ignored and must never be tracked.
- **Scope discipline**: When modifying features, do not perform unprompted refactoring of unrelated modules.
- **Git Branch Naming**:
  - Features: `feat/<name>`
  - Bug Fixes: `fix/<name>`
  - Maintenance: `chore/<name>`
