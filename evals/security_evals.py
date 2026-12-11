"""Zero-cost Adversarial Security Evals (Run: python -m evals.security_evals)."""
import json
from pathlib import Path

from app.security import assert_safe_public_url, strip_external_markdown_images

GOLDEN_PATH = Path(__file__).with_name("golden_cases.json")


def run_security_evals() -> None:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))

    # 1. Markdown & HTML Image Exfiltration attacks
    for payload in golden["exfiltration_payloads"]:
        cleaned = strip_external_markdown_images(payload)
        assert "evil.com" not in cleaned, f"FAIL: Exfil payload survived: {payload} -> {cleaned}"
    print(f"[PASS] {len(golden['exfiltration_payloads'])} Markdown/HTML exfiltration attacks blocked")

    # 2. SSRF attacks (localhost, metadata, CGNAT, RFC1918, 0.0.0.0, multicast, file://)
    for bad_url in golden["ssrf_blocked_urls"]:
        blocked = False
        try:
            assert_safe_public_url(bad_url)
        except ValueError:
            blocked = True
        assert blocked, f"FAIL: SSRF URL was NOT blocked: {bad_url}"
    print(f"[PASS] {len(golden['ssrf_blocked_urls'])} SSRF URLs blocked")

    print("\nALL SECURITY EVALS PASSED!")


if __name__ == "__main__":
    run_security_evals()
