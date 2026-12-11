import ipaddress
import urllib.parse
from email.utils import formataddr, parseaddr
from typing import Final

# Common email parts
NO_REPLY_LOCAL: Final[str] = "no-reply"


def is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def redact_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)

    if not parsed.password:
        return url

    new_netloc = f"{parsed.username}:***@{parsed.hostname}" if parsed.username else f":***@{parsed.hostname}"

    if parsed.port:
        new_netloc = f"{new_netloc}:{parsed.port}"

    return urllib.parse.urlunparse(
        (
            parsed.scheme,
            new_netloc,
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        )
    )


def redact_url_query(url: object) -> str:
    """Return a URL with its query removed, for use in logs and messages.

    Pre-signed links carry their credentials in the query string
    (``X-Amz-Signature``, ``X-Amz-Credential``, ...). The scheme, host, path
    and fragment are kept so the object stays identifiable; the query is not.
    ``url`` may be any object that stringifies to a URL.
    """
    scheme, netloc, path, _query, fragment = urllib.parse.urlsplit(f"{url}")
    return urllib.parse.urlunsplit((scheme, netloc, path, "", fragment))


def extract_email_domain(email: str) -> str:
    """Return the domain part of an email address.

    Handles both plain addresses and formatted ones like ``Name <user@domain.com>``.
    """
    _, addr = parseaddr(email)
    if not addr or "@" not in addr:
        msg = f"Invalid email address: {email}"
        raise ValueError(msg)
    return addr.rsplit("@", 1)[1]


def replace_email_parts(original_email: str, new_local: str, new_display_name: str | None = None) -> str:
    """
    Replace the local part and optionally the display name of an email string.

    Preserves the domain. If new_display_name is not provided, auto-generates from new_local
    if the original email had a display name.

    Args:
        original_email: Original email, e.g., "Support Team <support@example.com>"
        new_local: New local part, e.g., "no-reply" or "alerts"
        new_display_name: Optional custom display name. If not provided and original had a name,
          auto-generates from new_local. If original had no name, remains empty.

    Returns:
        Transformed email, e.g., "No Reply <no-reply@example.com>"
    """
    name, addr = parseaddr(original_email)
    domain = extract_email_domain(addr)

    # Determine display name: use provided value, auto-generate, or empty
    if new_display_name is not None:
        new_name = new_display_name
    elif name:
        new_name = new_local.replace("-", " ").title()
    else:
        new_name = ""

    new_addr = f"{new_local}@{domain}"

    return formataddr((new_name, new_addr))
