import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from plates.models import Component, Offer
from plates.refresh_reviewed import (
    _base_price_update,
    parse_kingsbox_html,
    parse_maniak_html,
    parse_ruster_html,
    parse_sveltus_html,
    parse_woo_items,
)


def _sample_offer(price="100.00"):
    total = Decimal("20")
    p = Decimal(price)
    return Offer(
        id="test:1",
        variant_id="1",
        source_id="test",
        market="ES",
        currency="EUR",
        title="Test Bumper",
        variant_title="20 kg",
        source_url="https://example.com/p/1",
        plate_type="bumper",
        sale_unit="single",
        components=[Component(weight=Decimal("20"), unit="kg", count=1)],
        total_weight_kg=total,
        price=p,
        price_per_kg=(p / total).quantize(Decimal("0.000001")),
        price_per_lb=(p / total * Decimal("0.45359237")).quantize(Decimal("0.000001")),
        available=True,
        tax_basis="unknown",
        observed_at=datetime(2026, 10, 14, tzinfo=timezone.utc),
        pack_evidence="x1",
    )


def test_parse_woo_items_respects_currency_and_minor_units():
    payload = json.dumps(
        [
            {
                "id": 4085,
                "type": "simple",
                "is_in_stock": True,
                "prices": {"currency_code": "USD", "currency_minor_unit": 2, "price": "2999"},
            },
            {
                "id": 9999,
                "type": "simple",
                "is_in_stock": True,
                "prices": {"currency_code": "GBP", "currency_minor_unit": 2, "price": "2999"},
            },
            {
                "id": 8888,
                "type": "variable",
                "is_in_stock": True,
                "prices": {
                    "currency_code": "USD",
                    "currency_minor_unit": 2,
                    "price": "1999",
                    "price_range": {"min_amount": "1999", "max_amount": "4999"},
                },
            },
        ]
    )
    assert parse_woo_items(payload, "USD") == {"4085": (Decimal("29.99"), True)}


def test_parse_maniak_html_extracts_final_sale_price():
    html = """
    <table>
      <tr>
        <th class="c-comparison__item-header"><a href="/p?s=1189">5kg</a></th>
        <th class="c-comparison__item-header"><a href="/p?s=1190">10kg</a></th>
      </tr>
      <tr>
        <td>Precio</td>
        <td><s>34,00 €</s> 29,83 €</td>
        <td>54,60 €</td>
      </tr>
    </table>
    """
    assert parse_maniak_html(html) == {
        "1189": (Decimal("29.83"), None),
        "1190": (Decimal("54.60"), None),
    }


def test_parse_ruster_html_and_currency_guard():
    variations = [{"variation_id": 31555, "display_price": 63.9, "is_in_stock": False}]
    encoded = json.dumps(variations).replace('"', "&quot;")
    html = f'<p>63,90 €</p><form data-product_variations="{encoded}"></form>'
    assert parse_ruster_html(html) == {"31555": (Decimal("63.9"), False)}
    with pytest.raises(ValueError, match="EUR"):
        parse_ruster_html(f'<form data-product_variations="{encoded}"></form>')


def test_parse_kingsbox_html_checks_eur_and_min_qty():
    state = {
        "appStore": {"currency": {"code": "EUR"}},
        "productsStore": {
            "product": {
                "id": 1,
                "variationsChildren": [
                    {"id": 43940, "price": {"priceDiscounted": 64.67}, "minBuyQuantity": 1},
                    {"id": 43941, "price": {"priceDiscounted": 10.0}, "minBuyQuantity": 2},
                ],
            }
        },
    }
    html = f"<script>window.__INITIAL_STATE__={json.dumps(state)};</script>"
    assert parse_kingsbox_html(html) == {"43940": (Decimal("64.67"), None)}


def test_parse_sveltus_html():
    dp = {
        "id": 1443,
        "id_product_attribute": 695,
        "price_amount": 29.99,
        "availability": "available",
    }
    encoded = json.dumps(dp).replace('"', "&quot;")
    html = f'<span>€29.99</span><div data-product="{encoded}"></div>'
    assert parse_sveltus_html(html) == {"1443:695": (Decimal("29.99"), True)}


def test_base_price_update_recomputes_units_and_guards_large_jumps():
    offer = _sample_offer("100.00")
    now = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
    updated = _base_price_update(offer, Decimal("110.00"), False, now)
    assert updated.price == Decimal("110.00")
    assert updated.price_per_kg == Decimal("5.500000")
    assert updated.available is False
    assert updated.observed_at == now
    with pytest.raises(ValueError, match=">50%"):
        _base_price_update(offer, Decimal("200.00"), True, now)
