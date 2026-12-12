"""Refresh live prices for reachable reviewed storefronts without re-dating unverified rows.

Uses the same bounded Fetcher (robots.txt, identifying User-Agent, crawl pacing,
stop on 401/403/429, no cookies/proxies/bypass). Only updates price, derived
unit prices, availability, and observation timestamp when live product-local
evidence confirms the exact variant ID and storefront currency.
"""

import argparse
import html as html_lib
import json
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from .collect import atomic_json
from .fetch import USER_AGENT, Fetcher, FetchError
from .models import LB_KG, Snapshot

ROOT = Path(__file__).resolve().parents[1]
PRICE_CHANGE_LIMIT = Decimal("0.50")

SOURCES = {
    "york-us": ("https://yorkbarbell.com", "woo_store", "USD"),
    "wright-us": ("https://wrightequipment.com", "woo_store", "USD"),
    "maniak-es": ("https://maniakfitness.com", "maniak", "EUR"),
    "ruster-es": ("https://rusterfitness.com", "ruster", "EUR"),
    "kingsbox-eu": ("https://kingsbox.com", "kingsbox", "EUR"),
    "sveltus-eu": ("https://shop.sveltus.com", "sveltus", "EUR"),
}


def _strip_query(url: str) -> str:
    return urlsplit(url)._replace(query="", fragment="").geturl()


def _base_price_update(offer, price: Decimal, available, observed_at: datetime):
    if price <= 0 or not price.is_finite():
        raise ValueError("nonpositive or nonfinite price")
    if abs(price / offer.price - 1) > PRICE_CHANGE_LIMIT:
        raise ValueError(f"price change >50% ({offer.price} -> {price}); review required")
    updates = {"price": price, "available": available, "observed_at": observed_at}
    if offer.total_weight_kg is not None:
        updates["price_per_kg"] = (price / offer.total_weight_kg).quantize(Decimal("0.000001"))
        updates["price_per_lb"] = (price / offer.total_weight_kg * LB_KG).quantize(
            Decimal("0.000001")
        )
    return offer.model_copy(update=updates)


def parse_woo_items(payload_text: str, currency: str) -> dict[str, tuple[Decimal, bool | None]]:
    items = json.loads(payload_text, parse_float=Decimal)
    if not isinstance(items, list):
        raise ValueError("Woo Store API response must be a list")
    out: dict[str, tuple[Decimal, bool | None]] = {}
    for item in items:
        if item.get("type") not in ("simple", "variation"):
            continue
        prices = item.get("prices") or {}
        if prices.get("currency_code") != currency or prices.get("price_range"):
            continue
        raw = prices.get("price")
        minor = prices.get("currency_minor_unit")
        if raw in (None, "") or minor is None:
            continue
        try:
            price = Decimal(str(raw)) / (Decimal(10) ** int(minor))
        except (InvalidOperation, ValueError):
            continue
        if price <= 0:
            continue
        avail = item.get("is_in_stock")
        out[str(item["id"])] = (price, avail if isinstance(avail, bool) else None)
    return out


class _ManiakTableParser(HTMLParser):
    """Extract (variant_id -> EUR price) pairs from Maniak comparison tables."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self._in_table = False
        self._headers = []
        self._in_header = False
        self._header_vid = None
        self._in_tr = False
        self._tr_cells = []
        self._in_cell = False
        self._cell_depth = 0
        self._cell_text = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        cls = (attr.get("class") or "").split()
        if tag == "table" and not self._in_table:
            self._in_table = True
            self._headers = []
            self._precio_rows = []
            return
        if not self._in_table:
            return
        if "c-comparison__item-header" in cls:
            self._in_header = True
            self._header_vid = None
        if self._in_header and tag == "a" and attr.get("href") and self._header_vid is None:
            vid = parse_qs(urlsplit(attr["href"]).query).get("s", [None])[0]
            if vid:
                self._header_vid = vid
        if tag == "tr":
            self._in_tr = True
            self._tr_cells = []
        elif self._in_tr and tag in ("td", "th"):
            if not self._in_cell:
                self._in_cell = True
                self._cell_depth = 1
                self._cell_text = []
            else:
                self._cell_depth += 1

    def handle_endtag(self, tag):
        if not self._in_table:
            return
        if tag == "table":
            self.tables.append((self._headers, self._precio_rows))
            self._in_table = False
            self._in_header = False
            self._in_tr = False
            self._in_cell = False
            return
        if self._in_cell and tag in ("td", "th"):
            self._cell_depth -= 1
            if self._cell_depth == 0:
                self._tr_cells.append(" ".join("".join(self._cell_text).split()))
                self._in_cell = False
            if self._in_header and tag in ("td", "th") and self._cell_depth == 0:
                self._headers.append(self._header_vid)
                self._in_header = False
        elif tag == "tr" and self._in_tr:
            if self._tr_cells and self._tr_cells[0] == "Precio":
                self._precio_rows.append(self._tr_cells[1:])
            self._in_tr = False

    def handle_data(self, data):
        if self._in_cell:
            self._cell_text.append(data)


def parse_maniak_html(page_html: str) -> dict[str, tuple[Decimal, None]]:
    parser = _ManiakTableParser()
    parser.feed(page_html)
    seen: dict[str, set[Decimal]] = {}
    for headers, precio_rows in parser.tables:
        if not headers or not precio_rows:
            continue
        for cells in precio_rows:
            if len(headers) != len(cells):
                continue
            for vid, cell in zip(headers, cells, strict=True):
                if not vid:
                    continue
                values = re.findall(r"(\d[\d.]*,\d{2})\s*€", cell)
                if not values:
                    continue
                price = Decimal(values[-1].replace(".", "").replace(",", "."))
                seen.setdefault(vid, set()).add(price)
    return {vid: (next(iter(vals)), None) for vid, vals in seen.items() if len(vals) == 1}


def parse_ruster_html(page_html: str) -> dict[str, tuple[Decimal, bool | None]]:
    if "€" not in page_html and "EUR" not in page_html:
        raise ValueError("EUR currency marker not found on Ruster page")
    match = re.search(r'data-product_variations="([^"]+)"', page_html)
    if not match:
        return {}
    variations = json.loads(html_lib.unescape(match.group(1)), parse_float=Decimal)
    out: dict[str, tuple[Decimal, bool | None]] = {}
    for v in variations:
        vid = str(v["variation_id"])
        raw = v.get("display_price")
        if raw in (None, ""):
            continue
        price = Decimal(str(raw))
        if price <= 0:
            continue
        avail = v.get("is_in_stock")
        out[vid] = (price, avail if isinstance(avail, bool) else None)
    return out


def parse_kingsbox_html(page_html: str) -> dict[str, tuple[Decimal, None]]:
    marker = "window.__INITIAL_STATE__="
    start = page_html.find(marker)
    if start == -1:
        raise ValueError("KingsBox __INITIAL_STATE__ not found")
    decoder = json.JSONDecoder(parse_float=Decimal)
    state, _ = decoder.raw_decode(page_html, start + len(marker))
    if state.get("appStore", {}).get("currency", {}).get("code") != "EUR":
        raise ValueError("KingsBox currency is not EUR")
    product = state.get("productsStore", {}).get("product") or {}
    variants = product.get("variationsChildren") or ([product] if product.get("id") else [])
    out: dict[str, tuple[Decimal, None]] = {}
    for v in variants:
        if v.get("minBuyQuantity", 1) not in (None, 1):
            continue
        raw = (v.get("price") or {}).get("priceDiscounted")
        if raw in (None, ""):
            continue
        price = Decimal(str(raw))
        if price <= 0:
            continue
        out[str(v["id"])] = (price, None)
    return out


def parse_sveltus_html(page_html: str) -> dict[str, tuple[Decimal, bool | None]]:
    if "€" not in page_html and "EUR" not in page_html:
        raise ValueError("EUR currency marker not found on Sveltus page")
    match = re.search(r'data-product="([^"]+)"', page_html)
    if not match:
        return {}
    data = json.loads(html_lib.unescape(match.group(1)), parse_float=Decimal)
    pid = data.get("id")
    aid = data.get("id_product_attribute")
    raw = data.get("price_amount")
    if pid is None or aid is None or raw in (None, ""):
        return {}
    price = Decimal(str(raw))
    if price <= 0:
        return {}
    avail = {"available": True, "unavailable": False}.get(data.get("availability"))
    return {f"{pid}:{aid}": (price, avail)}


def _observed(fetcher: Fetcher, fallback: datetime) -> datetime:
    if fetcher.documents and fetcher.documents[-1].get("observed_at"):
        return datetime.fromisoformat(fetcher.documents[-1]["observed_at"])
    return fallback


def refresh_source(source, client: httpx.Client, *, now: datetime | None = None):
    if source.id not in SOURCES:
        return source, {"updated": 0, "retained": len(source.offers), "issues": []}
    origin, mode, currency = SOURCES[source.id]
    at = now or datetime.now(timezone.utc)
    budget = 65 if mode == "sveltus" else 40
    max_seconds = 240 if mode == "sveltus" else 150
    fetcher = Fetcher(client, origin, budget=budget, max_seconds=max_seconds)

    found: dict[str, tuple[Decimal, bool | None, datetime]] = {}
    issues: list[str] = []

    try:
        if mode == "woo_store":
            vids = [o.variant_id for o in source.offers]
            for i in range(0, len(vids), 100):
                chunk = ",".join(vids[i : i + 100])
                for suffix in ("", "&type=variation"):
                    url = (
                        f"{origin}/wp-json/wc/store/v1/products"
                        f"?per_page=100{suffix}&include={chunk}"
                    )
                    body = fetcher.get(url)
                    obs = _observed(fetcher, at)
                    for vid, (price, avail) in parse_woo_items(body, currency).items():
                        found[vid] = (price, avail, obs)
        elif mode == "sveltus":
            seen_urls = list(dict.fromkeys(o.source_url for o in source.offers))
            for url in seen_urls:
                try:
                    body = fetcher.get(url)
                except FetchError as exc:
                    if "HTTP 404" in str(exc):
                        issues.append(f"{source.id}: 404 on {url}")
                        continue
                    raise
                obs = _observed(fetcher, at)
                for vid, (price, avail) in parse_sveltus_html(body).items():
                    found[vid] = (price, avail, obs)
        else:
            parser_fn = {
                "maniak": parse_maniak_html,
                "ruster": parse_ruster_html,
                "kingsbox": parse_kingsbox_html,
            }[mode]
            pages = list(dict.fromkeys(_strip_query(o.source_url) for o in source.offers))
            for url in pages:
                try:
                    body = fetcher.get(url)
                except FetchError as exc:
                    if "HTTP 404" in str(exc):
                        issues.append(f"{source.id}: 404 on {url}")
                        continue
                    raise
                obs = _observed(fetcher, at)
                for vid, (price, avail) in parser_fn(body).items():
                    found[vid] = (price, avail, obs)
    except Exception as exc:
        issues.append(f"{source.id}: stopped early: {type(exc).__name__}: {str(exc)[:200]}")

    updated_offers = []
    updated_count = 0
    retained_count = 0
    for offer in source.offers:
        live = found.get(offer.variant_id)
        if live is None:
            updated_offers.append(offer)
            retained_count += 1
            continue
        price, avail, obs = live
        try:
            updated_offers.append(_base_price_update(offer, price, avail, obs))
            updated_count += 1
        except ValueError as exc:
            issues.append(f"{offer.id}: retained previous ({exc})")
            updated_offers.append(offer)
            retained_count += 1

    if updated_count == 0:
        return source, {"updated": 0, "retained": retained_count, "issues": issues}

    last_success = max(o.observed_at for o in updated_offers)
    new_source = source.model_copy(
        update={
            "attempted_at": at,
            "last_success_at": last_success,
            "reviewed_at": at,
            "offers": updated_offers,
            "documents": fetcher.documents,
            "issues": issues[:200],
        }
    )
    return new_source, {"updated": updated_count, "retained": retained_count, "issues": issues}


def merge_into_published(published: Snapshot, reviewed: Snapshot) -> Snapshot:
    reviewed_by_id = {s.id: s for s in reviewed.sources}
    sources = [reviewed_by_id.get(s.id, s) for s in published.sources]
    existing = {s.id for s in sources}
    for s in reviewed.sources:
        if s.id not in existing:
            sources.append(s)
    return Snapshot(generated_at=datetime.now(timezone.utc), sources=sources)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviewed", type=Path, default=ROOT / "reviewed/latest.json")
    parser.add_argument("--published", type=Path, default=ROOT / "data/latest.json")
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args(argv)

    reviewed = Snapshot.model_validate_json(args.reviewed.read_text())
    selected = set(args.only) if args.only else set(SOURCES)
    unknown = selected - set(SOURCES)
    if unknown:
        parser.error(f"unsupported sources: {', '.join(sorted(unknown))}")

    new_sources = []
    total_updated = 0
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20.0) as client:
        for source in reviewed.sources:
            if source.id not in selected:
                new_sources.append(source)
                continue
            refreshed, stats = refresh_source(source, client)
            new_sources.append(refreshed)
            total_updated += stats["updated"]
            print(
                f"{source.id}: updated={stats['updated']}/{len(source.offers)}, "
                f"retained={stats['retained']}, issues={len(stats['issues'])}",
                file=sys.stderr,
            )
            for issue in stats["issues"][:5]:
                print(f"  ! {issue}", file=sys.stderr)

    updated_reviewed = Snapshot(generated_at=datetime.now(timezone.utc), sources=new_sources)
    atomic_json(args.reviewed, updated_reviewed.model_dump(mode="json"))
    if args.publish:
        published = Snapshot.model_validate_json(args.published.read_text())
        merged = merge_into_published(published, updated_reviewed)
        atomic_json(args.published, merged.model_dump(mode="json"))
    print(f"Refreshed {total_updated} reviewed offers.", file=sys.stderr)
    return 0 if total_updated > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
