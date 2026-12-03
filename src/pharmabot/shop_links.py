from urllib.parse import urlsplit

from rich.text import Text


def web_url(value: object) -> str | None:
    """Accept absolute web links with a host and without embedded credentials."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None:
            return value
    except ValueError:
        pass
    return None


def shop_url(website_url: object, profile_url: object) -> str | None:
    return web_url(website_url) or web_url(profile_url)


def linked_shop(name: str, website_url: object, profile_url: object) -> Text:
    url = shop_url(website_url, profile_url)
    return Text(name, style=f"link {url}" if url else "")
