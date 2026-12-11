"""Production SSRF & Markdown/HTML Image Exfiltration Guards (imported directly by evals!)."""
import ipaddress
import re
import socket
from urllib.parse import urlparse

_MD_IMAGE_RE = re.compile(
    r"!\[([^\]]*)\]\(\s*<?(?:https?:)?//[^)>\s]+>?(?:\s+[^)]*)?\)", re.IGNORECASE
)
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def strip_external_markdown_images(text: str) -> str:
    """Strips Markdown images (including // and <https://...> bypasses) and HTML <img> tags."""
    cleaned = _MD_IMAGE_RE.sub("[blocked external image]", text)
    return _HTML_IMG_RE.sub("[blocked external image]", cleaned)


def assert_safe_public_url(url: str) -> list[str]:
    """
    Validates HTTP/HTTPS scheme and rejects localhost, loopback, RFC1918 private,
    link-local (169.254.169.254), CGNAT (100.64.0.0/10), 0.0.0.0, and multicast IPs.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Unsafe URL scheme or missing hostname.")

    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain"):
        raise ValueError(f"Blocked loopback hostname: {host}")

    # 1. Check literal IP addresses first (keep validation OUTSIDE except ValueError!)
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not literal_ip.is_global or literal_ip.is_multicast:
            raise ValueError(f"Blocked non-public IP: {literal_ip}")
        return [str(literal_ip)]

    # 2. Resolve DNS for domain hostnames and verify EVERY returned IP is genuinely global
    resolved_ips: list[str] = []
    for info in socket.getaddrinfo(host, None):
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise ValueError(f"Blocked non-public resolved IP: {ip}")
        resolved_ips.append(str(ip))

    if not resolved_ips:
        raise ValueError("Hostname did not resolve to any IP.")
    return resolved_ips


def is_safe_public_url(url: str) -> bool:
    try:
        assert_safe_public_url(url)
        return True
    except (ValueError, OSError):
        return False
