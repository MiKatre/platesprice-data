"""Amazon trial parsing on synthetic page extracts. No browser sessions or requests."""

from decimal import Decimal

from plates.amazon import availability, collect, offer, pack, parse_price, script
from plates.models import Offer
from tests.conftest import AT


def page(title="VirtuFit Hi-Temp Bumper Plate - Rubber Olympic Disc - 50mm", **extra):
    return {
        "captcha": False,
        "deliver": "Madrid 28001",
        "title": title,
        "price": "79,95€",
        "availability": "En stock",
        "seller": "Vendido por VirtuFit",
        "selected": ["25 kg"],
        "details": ["Marca VirtuFit", "Número de productos 1"],
        **extra,
    }


def test_prices_follow_the_storefront_format():
    assert parse_price("75,99€", "EUR") == Decimal("75.99")
    assert parse_price("1.234,50 €", "EUR") == Decimal("1234.50")
    assert parse_price("$1,234.50", "USD") == Decimal("1234.50")
    assert parse_price(None, "EUR") is None
    assert parse_price("Ver opciones", "EUR") is None
    # Amazon.com shows converted prices to visitors abroad.
    assert parse_price("EUR 68.00", "USD") is None
    assert parse_price("$68.00", "EUR") is None


def test_availability_wording():
    assert availability("En stock") is True
    assert availability("Only 3 left in stock - order soon.") is True
    assert availability("No disponible por el momento.") is False
    assert availability("Currently unavailable.") is False
    assert availability("Normalmente se envía en 1 a 2 meses") is None


def test_pack_needs_one_mass_and_an_item_count():
    assert pack("Rubber Bumper Plate", ["25 kg"], ["Número de productos 1"])[0][0].kg == 25
    pair = pack("PROIRON Discos de Goma de 5-25KG, 1/2 Pcs", ["2*5kg"], [])[0]
    assert [(c.weight, c.count) for c in pair] == [(5, 2)]
    # A family range is not the selected plate, and a missing count stays unknown.
    assert pack("Olympic Bumper Plates 5-25 kg", [], ["Number of Items 2"]) == ([], None)
    assert pack("Olympic Bumper Plate 20 kg", [], []) == ([], None)
    # The size label's explicit count wins over the listing count and over the title.
    assert [
        (c.weight, c.count) for c in pack("Disco Bumper", ["2 x 5kg"], ["Número de productos 1"])[0]
    ] == [(5, 2)]
    assert [(c.weight, c.count) for c in pack("2 Discos 15 kg", ["2x10 kg"], [])[0]] == [(10, 2)]
    assert [(c.weight, c.count) for c in pack("Micro", ["2 x 0,5 kg"], [])[0]] == [
        (Decimal("0.5"), 2)
    ]
    combo = pack("Discos Bumper", ["COMBO 70KG (2x5kg, 2x10kg, 2x15kg)"], [])[0]
    assert sum(c.kg for c in combo) == 60 and len(combo) == 3
    assert [(c.weight, c.count) for c in pack("Juego 2x5 kg y 2x10 kg", [], [])[0]] == [
        (5, 2),
        (10, 2),
    ]
    # US size labels name the pack instead of counting plates.
    assert [
        (c.weight, c.unit, c.count) for c in pack("Bumper Plate", ["45-Pound, Single"], [])[0]
    ] == [(45, "lb", 1)]
    assert [(c.weight, c.count) for c in pack("Bumper Plate", ["10lbs Pair, Black"], [])[0]] == [
        (10, 2)
    ]
    # Totals, negations and family ranges are not per-plate statements.
    assert pack("Bumper", ["20 kg total pair"], ["Number of Items 2"]) == ([], None)
    assert pack("Bumper", ["10 kg, not a pair"], ["Number of Items 2"]) == ([], None)
    assert pack("Bumper", ["5-25 kg"], ["Number of Items 2"]) == ([], None)
    assert pack("Sveltus Disco Pump Asas – 2, 5 kg Unisex", [], ["Número de productos 1"]) == (
        [],
        None,
    )
    # Change-plate groups: each plate in brackets, N times; a wrong stated total stays unknown.
    group = pack("Change Weight Plates", ["17.5 LB (1.25+2.5+5) x2"], [])[0]
    assert [(c.weight, c.unit, c.count) for c in group] == [
        (Decimal("1.25"), "lb", 2),
        (Decimal("2.5"), "lb", 2),
        (5, "lb", 2),
    ]
    assert sum(c.count for c in pack("Change", ["15 LB (2.5LB+5LB)X2"], [])[0]) == 4
    assert pack("Change", ["20 LB (1.25+2.5+5) x2"], [])[0] == []
    # Several masses without an explicit composition stay unknown.
    assert pack("Set of 6 Olympic Plates 2x10kg 4x5kg", [], ["Number of Items 6"])[0] != []
    assert pack("Olympic Plates 10 kg and 5 kg", [], ["Number of Items 6"]) == ([], None)


def test_offer_records_unit_prices_and_seller():
    item = offer("ES", "B0CSGB8C87", page(), AT)
    Offer.model_validate_json(item.model_dump_json())
    assert (item.sale_unit, item.total_weight_kg, item.price_per_kg) == (
        "single",
        25,
        Decimal("3.198000"),
    )
    assert item.source_url == "https://www.amazon.es/dp/B0CSGB8C87"
    assert item.available is True and "VirtuFit" in item.price_basis
    unknown = offer("ES", "B0X", page(details=[]), AT)
    assert unknown.sale_unit == "unknown" and unknown.price_per_kg is None


def test_offer_skips_non_plates_and_missing_prices():
    assert offer("ES", "B0X", page(title="Barra olímpica 20 kg con discos"), AT) is None
    assert offer("ES", "B0X", page(title="Esterilla de yoga"), AT) is None
    assert offer("ES", "B0X", page(price=None), AT) is None


def test_collect_counts_captchas_and_errors_without_stopping():
    def run(source):
        if "/s?k=discos+bumper" in source:
            return {
                "captcha": False,
                "deliver": "Madrid 28071",
                "results": [
                    {"asin": "B1", "title": "Bumper Plate 25 kg", "sponsored": False},
                    {"asin": "B2", "title": "Bumper Plate 20 kg", "sponsored": False},
                    {"asin": "B3", "title": "Bumper Plate 15 kg", "sponsored": False},
                    {"asin": "B4", "title": "Bumper Plate 10 kg", "sponsored": True},
                    {"asin": "B5", "title": "Barbell rack", "sponsored": False},
                ],
            }
        if "/s?k=" in source:
            raise RuntimeError("Navigation timeout")
        if "/dp/B2" in source:
            return {**page(), "captcha": True}
        if "/dp/B3" in source:
            raise RuntimeError("session is dead")
        return page()

    state, stats = collect("ES", run)
    assert (stats["searches"], stats["search_ok"], stats["products"]) == (3, 1, 3)
    assert (stats["loaded"], stats["captcha"], stats["offers"], stats["per_kg"]) == (1, 1, 1, 1)
    assert len(stats["errors"]) == 3 and stats["retried"] == 2
    assert sorted(stats["missed"]) == ["B2", "B3"]
    assert state.status == "ok" and [o.variant_id for o in state.offers] == ["B1"]


def test_only_the_market_postcode_counts_as_local():
    assert offer("ES", "B1", page(deliver="New York 10001"), AT) is not None  # offer() is neutral
    _, stats = collect(
        "ES",
        lambda source: (
            {
                "captcha": False,
                "results": [{"asin": "B1", "title": "Bumper Plate 25 kg", "sponsored": False}],
            }
            if "/s?k=" in source
            else page(deliver="New York 10001")
        ),
    )
    assert stats["wrong_location"] == 1 and stats["offers"] == 0


def test_product_script_sets_the_market_postcode():
    source = script("product", "https://www.amazon.es/dp/B1?psc=1", "ES")
    assert '"28001"' in source and '"https://www.amazon.es/dp/B1?psc=1"' in source
    assert "__" not in source


def test_collect_skips_prices_quoted_for_another_country():
    def run(source):
        if "/s?k=" in source:
            return {
                "captcha": False,
                "results": [
                    {"asin": "B1", "title": "Bumper Plate 25 kg", "sponsored": False},
                    {"asin": "B2", "title": "Bumper Plate 20 kg", "sponsored": False},
                ],
            }
        # The postcode change failed for B2: Amazon.es without Spanish VAT.
        return page(deliver="Estados Unidos") if "/dp/B2" in source else page()

    state, stats = collect("ES", run)
    assert stats["wrong_location"] == 1 and stats["loaded"] == 2
    assert [o.variant_id for o in state.offers] == ["B1"]


SEARCH = {
    "captcha": False,
    "results": [
        {"asin": f"B{n}", "title": "Bumper Plate 25 kg", "sponsored": False} for n in range(1, 6)
    ],
}


def test_refused_postcode_is_retried_in_a_fresh_session():
    tries = []

    def run(source):
        if "/s?k=" in source:
            return SEARCH
        tries.append(source)
        if len(tries) == 1:
            return page(deliver="Update location", move="postcode request: HTTP 200, 0 bytes")
        return page()

    with_one_refusal = {**SEARCH, "results": SEARCH["results"][:1]}
    state, stats = collect("ES", lambda s: with_one_refusal if "/s?k=" in s else run(s))
    assert len(tries) == 2 and stats["retried"] == 1
    assert stats["wrong_location"] == 0 and stats["missed"] == []
    assert [o.variant_id for o in state.offers] == ["B1"]


def test_failed_search_is_retried_in_a_fresh_session():
    tries = []

    def run(source):
        if "/s?k=" not in source:
            return page()
        tries.append(source)
        if len(tries) == 1:
            raise RuntimeError("Waiting for selector failed")
        return SEARCH

    _, stats = collect("ES", run)
    assert len(tries) == 4 and stats["search_ok"] == 3 and stats["errors"] == []
    assert stats["products"] == 5


def test_postcode_never_set_reports_why():
    refused = page(deliver="Update location", move="postcode request: HTTP 200, 0 bytes")
    _, stats = collect("ES", lambda s: SEARCH if "/s?k=" in s else refused)
    assert stats["wrong_location"] == 5 and stats["retried"] == 10
    assert sorted(stats["missed"]) == ["B1", "B2", "B3", "B4", "B5"]
    assert stats["errors"][0].endswith("postcode request: HTTP 200, 0 bytes")


def test_partial_run_keeps_saved_offers_only_for_unread_products():
    from plates.amazon import degraded, retained

    saved, _ = collect("ES", lambda s: SEARCH if "/s?k=" in s else page())
    saved = saved.model_copy(update={"attempted_at": AT, "last_success_at": AT})
    saved.offers[1].observed_at = AT

    def run(source):
        if "/s?k=" in source:
            return SEARCH
        if "/dp/B2" in source:
            raise RuntimeError("session is dead")
        if "/dp/B3" in source:
            return page(title="Esterilla de yoga")  # read: no longer a plate offer
        return page()

    fresh, stats = collect("ES", run)
    merged = retained(fresh, saved, stats["missed"])
    assert sorted(o.variant_id for o in merged.offers) == ["B1", "B2", "B4", "B5"]
    assert merged.status == "ok" and merged.retained_previous
    assert merged.last_success_at == fresh.last_success_at
    assert next(o for o in merged.offers if o.variant_id == "B2").observed_at == AT
    assert not degraded(merged, stats)  # 4 of 5 read
    assert degraded(merged, {**stats, "missed": ["B2", "B3"]})
    complete = retained(fresh, saved, [])
    assert complete == fresh and not complete.retained_previous


def test_run_without_offers_keeps_saved_offers(tmp_path, monkeypatch):
    import plates.amazon as amazon

    search = {
        "captcha": False,
        "results": [{"asin": "B1", "title": "Bumper Plate 25 kg", "sponsored": False}],
    }
    saved, _ = collect("ES", lambda source: search if "/s?k=" in source else page())
    monkeypatch.setattr(amazon, "OUT", tmp_path)
    (tmp_path / "latest.json").write_text(
        amazon.Snapshot(generated_at=saved.attempted_at, sources=[saved]).model_dump_json()
    )
    abroad = page(deliver="Estados Unidos")
    monkeypatch.setattr(amazon, "kitesurf", lambda source: search if "/s?k=" in source else abroad)
    monkeypatch.setattr(amazon, "collect", lambda market: collect(market, amazon.kitesurf))
    assert amazon.main(["--only", "ES"]) == 1
    kept = amazon.Snapshot.model_validate_json((tmp_path / "latest.json").read_text())
    assert [o.variant_id for o in kept.sources[0].offers] == ["B1"]
    assert kept.sources[0].status == "failed" and kept.sources[0].retained_previous
    assert kept.sources[0].offers[0].observed_at == saved.offers[0].observed_at
    assert '"wrong_location": 1' in (tmp_path / "trial.jsonl").read_text()


def test_published_snapshot_takes_the_latest_amazon_sources(tmp_path):
    from plates.amazon import with_amazon
    from plates.models import Snapshot, SourceState

    search = {
        "captcha": False,
        "results": [{"asin": "B1", "title": "Bumper Plate 25 kg", "sponsored": False}],
    }
    fresh, _ = collect("ES", lambda source: search if "/s?k=" in source else page())
    shop = SourceState(id="shop", name="Shop", status="ok", attempted_at=AT)
    stale = SourceState(id="amazon-es", name="Amazon.es", status="failed", attempted_at=AT)
    published = Snapshot(generated_at=AT, sources=[shop, stale])
    saved = tmp_path / "amazon.json"
    saved.write_text(Snapshot(generated_at=fresh.attempted_at, sources=[fresh]).model_dump_json())
    merged = with_amazon(published, saved)
    assert [s.id for s in merged.sources] == ["shop", "amazon-es"]
    assert merged.sources[1].offers and merged.generated_at == fresh.attempted_at
    assert with_amazon(published, tmp_path / "missing.json") == published


def test_degraded_run_keeps_all_prior_offers_not_freshly_read():
    from plates.amazon import retained

    saved, _ = collect("ES", lambda s: SEARCH if "/s?k=" in s else page())
    # Only B1 slipped through a mostly-blocked run; B2..B5 were not even in search results.
    one_hit = {**SEARCH, "results": SEARCH["results"][:1]}
    fresh, _ = collect("ES", lambda s: one_hit if "/s?k=" in s else page())
    merged = retained(fresh, saved, missed=[], keep_all_prior=True)
    assert sorted(o.variant_id for o in merged.offers) == ["B1", "B2", "B3", "B4", "B5"]
    assert merged.retained_previous


def test_main_skips_paused_markets_and_preserves_their_saved_state(tmp_path, monkeypatch):
    import plates.amazon as amazon

    search = {
        "captcha": False,
        "results": [{"asin": "B1", "title": "Bumper Plate 25 kg", "sponsored": False}],
    }
    us_page = page(deliver="New York 10001", price="$79.95", availability="In Stock")
    saved_es, _ = collect("ES", lambda source: search if "/s?k=" in source else page())
    monkeypatch.setitem(amazon.MARKETS["ES"], "paused", True)
    monkeypatch.setattr(amazon, "OUT", tmp_path)
    (tmp_path / "latest.json").write_text(
        amazon.Snapshot(generated_at=saved_es.attempted_at, sources=[saved_es]).model_dump_json()
    )
    called = []

    def fake_collect(market):
        called.append(market)
        return collect(market, lambda source: search if "/s?k=" in source else us_page)

    monkeypatch.setattr(amazon, "collect", fake_collect)
    assert amazon.main([]) == 0
    assert called == ["US"]
    kept = amazon.Snapshot.model_validate_json((tmp_path / "latest.json").read_text())
    assert [s.id for s in kept.sources] == ["amazon-es", "amazon-us"]
    assert kept.sources[0].offers[0].variant_id == "B1"
