import pytest
from llm_obs.redaction import redact_text, redact_value, redact_with_counts


@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("alex.sharma@example.com", "EMAIL"),
        ("+91-9876543210", "PHONE"),
        ("+919876543210", "PHONE"),
        ("9876543210", "PHONE"),
        ("+1-202-555-0147", "PHONE"),
        ("202-555-0147", "PHONE"),
        ("ABCDE1234F", "PAN"),
        ("abcde1234f", "PAN"),
        ("2345 6789 0123", "AADHAAR"),
        ("4111 1111 1111 1111", "CARD"),
    ],
)
def test_pii_is_replaced(raw: str, kind: str) -> None:
    assert redact_text(f"reach me at {raw}, thanks") == (
        f"reach me at [REDACTED_{kind}], thanks"
    )


@pytest.mark.parametrize(
    "text",
    [
        "Refunds take 5-7 business days within 30 days of purchase.",
        "Pro costs $49 per month and includes 5 users.",
        "0af7651916cd43dd8448eb211c80319c",
        "TKT-9F3A21BC",
        "1734600000000",
    ],
)
def test_ordinary_text_is_unchanged(text: str) -> None:
    assert redact_text(text) == text


def test_invalid_luhn_card_is_not_flagged_as_card() -> None:
    _, counts = redact_with_counts("order 4111 1111 1111 1112")
    assert "card" not in counts


def test_counts_and_nested_values() -> None:
    _, counts = redact_with_counts("a@b.com c@d.com ABCDE1234F")
    assert counts == {"email": 2, "pan": 1}
    assert redact_value({"x": ["a@b.com", 5]}) == {"x": ["[REDACTED_EMAIL]", 5]}
