"""Leads from Meta's Ad Library: reading ads, picking brands, reading homepages, the CSV and the CLI."""

import csv
import json
import urllib.error
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from src.cli import app
from src.core.config import ConfigError, Settings, load_settings
from src.scraping.meta_ads import (
    CSV_NAME,
    NONE_SEEN,
    SITE_CHECKS,
    collect,
    import_leads,
    load_sites,
    most_cost,
    parse_site,
    read_site,
    scrape_input,
    scrapes_folder,
    site_domain,
    social_links,
)
from src.scraping.x_import import save_scrape

TODAY = date(2026, 12, 14)
runner = CliRunner()


def ad(page_id: str, name: str, active: int | None = 80, domain: str = "brand.com", **extra: Any) -> dict[str, Any]:
    """An ad as Automly's actor returns it in the clean format, with both extras."""
    data: dict[str, Any] = {
        "adArchiveId": f"ad-{page_id}-{len(extra)}",
        "pageId": page_id,
        "pageName": name,
        "pageUrl": f"https://www.facebook.com/{page_id}/",
        "pageCategory": "Health & wellness website",
        "pageLikes": 1200,
        "pageCreatedDate": "2021-03-01",
        "pageActiveAdsCount": active,
        "pageInstagramUsername": name.lower().replace(" ", ""),
        "pageInstagramFollowers": 5000,
        "linkUrl": f"https://{domain}/products/thing?utm=1",
        "linkDomain": domain,
        "ctaType": "SHOP_NOW",
        "searchTerm": "supplement",
        "searchUrl": "https://www.facebook.com/ads/library/?active_status=active&country=US&q=supplement",
        "scrapedAt": "2026-12-14T07:01:00Z",
    }
    data.update(extra)
    return data


def save(settings: Settings, items: list[dict[str, Any]], label: str = "test") -> Path:
    meta = {"actor": settings.meta_ads.actor, "input": scrape_input(["supplement"], "US", 200), "run_id": "r1"}
    return save_scrape(settings, items, meta, label, folder=scrapes_folder(settings))


def page(html: str, url: str = "https://brand.com/") -> Any:
    def fetch(asked: str, timeout: float) -> tuple[str, bytes, str]:
        return url, html.encode("utf-8"), "utf-8"

    return fetch


SHOPIFY_HOME = """<html><head><script src="https://cdn.shopify.com/s/files/theme.js"></script>
<script src="https://static.klaviyo.com/onsite/js/klaviyo.js"></script></head><body>
<a href="https://www.instagram.com/p/C123/">a post</a>
<a href="https://instagram.com/somecreator">a creator</a>
<a href="https://www.facebook.com/sharer/sharer.php?u=x">share</a>
<footer><a href="https://www.instagram.com/brandco/">Instagram</a>
<a href="https://www.tiktok.com/@brandco">TikTok</a><a href="https://twitter.com/intent/tweet?x">tweet</a>
<a href="https://twitter.com/brandco">X</a></footer></body></html>"""


# --------------------------------------------------------------------------- settings and the run


def test_settings_have_defaults_and_check_the_country(project_dir: Path, settings: Settings) -> None:
    config = settings.meta_ads
    assert config.actor == "automly/facebook-ad-library-scraper"
    assert config.min_active_ads == 51 and config.country == "US" and config.keywords
    assert settings.paths.leads == project_dir / "leads"

    text = (project_dir / "config.yaml").read_text(encoding="utf-8").replace("  country: US ", "  country: USA ")
    (project_dir / "config.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="two-letter country"):
        load_settings(project_dir / "config.yaml")


def test_input_asks_for_active_ads_with_page_totals_and_instagram(settings: Settings) -> None:
    run_input = scrape_input(["gut health", "collagen"], "AU", 150)
    assert run_input["searchTerms"] == ["gut health", "collagen"] and run_input["country"] == "AU"
    assert run_input["activeStatus"] == "active" and run_input["maxAds"] == 150
    assert run_input["includePageTransparency"] and run_input["includeAdvertiserDetails"]
    assert run_input["outputFormat"] == "clean"
    assert most_cost(settings.meta_ads, 2, 500) == pytest.approx(0.05 + 1000 * 0.90 / 1000)


# --------------------------------------------------------------------------- advertisers


def test_site_domain_skips_trackers_and_marketplaces() -> None:
    assert site_domain("https://www.Brand.com/products/x") == "brand.com"
    assert site_domain("shop.brand.co") == "brand.co"
    for link in ("https://ad.doubleclick.net/ddm/clk/1", "https://fb.com/x", "https://l.facebook.com/l.php", "https://www.amazon.com.au/dp/1", "https://linktr.ee/brand", ""):
        assert site_domain(link) == ""


def test_collect_groups_ads_by_page_and_keeps_the_newest_numbers() -> None:
    old = [ad("1", "Brand Co", active=60), ad("1", "Brand Co", active=60, linkUrl="https://ad.doubleclick.net/x", linkDomain="ad.doubleclick.net", ctaType="LEARN_MORE")]
    new = [ad("1", "Brand Co", active=75, searchTerm="Collagen", scrapedAt="2026-12-20T01:00:00Z"), ad("2", "Other", active=None, pageInstagramUsername=None)]
    found = collect([(old, {}), (new, {})])
    brand = found["1"]
    assert brand.active_ads == 75 and brand.country == "US" and brand.ads_seen == 3
    assert brand.website == "brand.com" and brand.domains["brand.com"] == 2  # the tracker link isn't a site
    assert brand.shop_ads == 2 and brand.keywords == {"supplement", "collagen"}
    assert (brand.first_seen, brand.last_seen) == ("2026-12-14", "2026-12-20")
    assert brand.instagram == "brandco" and brand.ig_followers == 5000
    assert found["2"].active_ads is None and found["2"].instagram == ""
    assert "view_all_page_id=1" in brand.ad_library() and "country=US" in brand.ad_library()


# --------------------------------------------------------------------------- homepages


def test_social_links_prefer_the_brands_own_accounts() -> None:
    links = social_links(SHOPIFY_HOME, "https://brand.com/", names=["brandco"])
    assert links == {
        "instagram": "https://instagram.com/brandco",
        "tiktok": "https://tiktok.com/@brandco",
        "x": "https://x.com/brandco",
    }
    # With no name to go by, the last link (the footer's) wins over a creator's in the page body.
    assert social_links(SHOPIFY_HOME)["instagram"] == "https://instagram.com/brandco"


def test_parse_site_finds_the_platform_and_email_tools() -> None:
    found = parse_site(SHOPIFY_HOME)
    assert found["platform"] == "shopify" and found["store"] and found["email_tools"] == ["Klaviyo"]
    plain = parse_site("<html><button>Add to Cart</button><script src='//a.omnisrc.com/x.js'></script></html>")
    assert plain["platform"] == "" and plain["store"] and plain["email_tools"] == ["Omnisend"]
    assert parse_site("<html><p>We build apps</p></html>")["store"] is False


def test_read_site_reports_failures_instead_of_raising() -> None:
    def refuse(url: str, timeout: float) -> tuple[str, bytes, str]:
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)  # type: ignore[arg-type]

    def unreachable(url: str, timeout: float) -> tuple[str, bytes, str]:
        raise urllib.error.URLError("no such host")

    assert read_site("brand.com", "2026-12-14", refuse).error == "the site answered 403"
    failed = read_site("brand.com", "2026-12-14", unreachable)
    assert failed.ok is False and "no such host" in failed.error
    asked: list[str] = []

    def record(url: str, timeout: float) -> tuple[str, bytes, str]:
        asked.append(url)
        return url, b"<html></html>", "utf-8"

    read_site("brand.com", "2026-12-14", record)
    assert asked == ["https://brand.com/"]  # the homepage only, never an ad's link


# --------------------------------------------------------------------------- the CSV


def _rows(settings: Settings) -> list[dict[str, str]]:
    with (settings.paths.leads / CSV_NAME).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def test_import_keeps_big_advertisers_that_sell(settings: Settings) -> None:
    items = [
        ad("1", "Brand Co", active=120),
        ad("2", "Small Co", active=50, domain="small.com"),
        ad("3", "Agency Co", active=90, domain="agency.com", ctaType="LEARN_MORE", linkUrl="https://agency.com/book", pageCategory="Marketing agency"),
        ad("4", "Dr Creator", active=300, domain="brand.com", pageCategory="Digital creator"),
        ad("5", "Phil", active=200, domain="pills.com", pageCategory="Digital creator", ctaType="LEARN_MORE", linkUrl="https://pills.com/"),
        ad("6", "No Count", active=None, domain="nocount.com"),
    ]
    path = save(settings, items)
    sites = {"brand.com": SHOPIFY_HOME, "agency.com": "<html>apps</html>", "pills.com": "<html>Add to bag</html>"}

    def fetch(url: str, timeout: float) -> tuple[str, bytes, str]:
        domain = url.split("/")[2]
        return url, sites.get(domain, "<html></html>").encode(), "utf-8"

    report = import_leads(settings, [path], today=TODAY, fetch=fetch)
    assert (report.advertisers, report.below, report.no_count, report.not_stores, report.same_brand) == (6, 1, 1, 1, 1)
    assert report.added == 2 and report.sites_read == 3

    rows = _rows(settings)
    assert [row["brand"] for row in rows] == ["pills.com (ads via Phil)", "Brand Co"]  # most active ads first
    creator, brand = rows
    assert creator["instagram"] == "" and creator["ig_followers"] == "" and creator["store"] == "store"
    assert brand["store"] == "shopify" and brand["email_tools"] == "Klaviyo" and brand["status"] == "new"
    assert brand["instagram"] == "https://instagram.com/brandco" and brand["tiktok"] == "https://tiktok.com/@brandco"
    assert brand["active_ads"] == "120" and brand["country"] == "US" and brand["found_by"] == "supplement"
    assert load_sites(settings)["brand.com"].email_tools == ["Klaviyo"]


def test_reimport_never_touches_your_columns_or_rows(settings: Settings) -> None:
    path = save(settings, [ad("1", "Brand Co", active=120), ad("2", "Gone Co", active=70, domain="gone.com")])
    import_leads(settings, [path], read_homepages=False, today=TODAY)
    csv_path = settings.paths.leads / CSV_NAME
    rows = _rows(settings)
    for row in rows:
        row["status"], row["notes"] = "DM sent", "Loved their quiz"
        row["my_column"] = "mine"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[*rows[0].keys()])
        writer.writeheader()
        writer.writerows(rows)

    later = save(settings, [ad("1", "Brand Co", active=150, pageInstagramUsername=None, scrapedAt="2026-12-21T00:00:00Z")], "later")
    report = import_leads(settings, [later], read_homepages=False, today=TODAY)
    assert (report.added, report.updated) == (0, 1)
    rows = {row["page_id"]: row for row in _rows(settings)}
    assert set(rows) == {"1", "2"}  # Gone Co stays, though this scrape didn't see it
    brand = rows["1"]
    assert brand["active_ads"] == "150" and brand["last_seen"] == "2026-12-21" and brand["first_seen"] == "2026-12-14"
    assert brand["status"] == "DM sent" and brand["notes"] == "Loved their quiz" and brand["my_column"] == "mine"
    assert brand["instagram"] == "https://instagram.com/brandco"  # a missing value never blanks a known one


def test_dry_run_and_the_follower_cap(settings: Settings) -> None:
    path = save(settings, [ad("1", "Giant", active=500, domain="giant.com", pageInstagramFollowers=2_000_000), ad("2", "Brand Co", active=80)])
    settings.meta_ads.max_instagram_followers = 500_000
    report = import_leads(settings, [path], read_homepages=False, dry_run=True, today=TODAY)
    assert report.too_big == 1 and report.added == 1
    assert not (settings.paths.leads / CSV_NAME).exists()


# --------------------------------------------------------------------------- the CLI


def _run(project_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config", str(project_dir / "config.yaml"), *args], env={"COLUMNS": "200"})


def test_scrape_dry_run_shows_the_cost_and_the_input(project_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    dry = _run(project_dir, "leads", "scrape", "collagen", "--country", "au", "--max", "100", "--dry-run")
    assert dry.exit_code == 0, dry.output
    assert "active ads in AU" in dry.output and "Up to 100 ads: at most about $0.14" in dry.output
    assert '"searchTerms": [\n    "collagen"\n  ]' in dry.output and "Dry run" in dry.output
    bad = _run(project_dir, "leads", "scrape", "--country", "USA", "--dry-run")
    assert bad.exit_code == 2
    no_token = _run(project_dir, "leads", "scrape", "collagen")
    assert no_token.exit_code == 1 and "No Apify token" in no_token.output


class FakeClient:
    """The Apify calls the leads commands make."""

    started: list[tuple[str, dict[str, Any], float | None]] = []

    def __init__(self, token: str) -> None:
        assert token == "tok"

    def start(self, actor: str, run_input: dict[str, Any], max_charge_usd: float | None = None) -> dict[str, Any]:
        FakeClient.started.append((actor, run_input, max_charge_usd))
        return {"id": "RUN1234567890"}

    def wait(self, run_id: str, max_seconds: float = 1800, on_wait: Any = None) -> dict[str, Any]:
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> dict[str, Any]:
        return {"id": run_id, "status": "SUCCEEDED", "defaultDatasetId": "ds", "usageTotalUsd": 0.06}

    def items(self, dataset_id: str) -> list[dict[str, Any]]:
        return [ad("1", "Brand Co", active=120), ad("2", "Small Co", active=10, domain="small.com")]

    def run_input(self, run: dict[str, Any]) -> dict[str, Any]:
        return scrape_input(["supplement"], "US", 200)


def test_scrape_saves_the_run_and_adds_the_brands(project_dir: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.cli.ApifyClient", FakeClient)
    monkeypatch.setenv("APIFY_TOKEN", "tok")
    FakeClient.started = []
    result = _run(project_dir, "leads", "scrape", "supplement", "--max", "50", "--no-sites")
    assert result.exit_code == 0, result.output
    actor, run_input, cap = FakeClient.started[0]
    assert actor == "automly/facebook-ad-library-scraper" and run_input["maxAds"] == 50
    assert cap == pytest.approx((0.05 + 50 * 0.90 / 1000) * 1.25 + 0.01)
    assert "2 ad(s) saved to leads/_scrapes/" in result.output and "Added 1 new brand(s)" in result.output
    saved = json.loads(next(scrapes_folder(settings).glob("*.json")).read_text(encoding="utf-8"))
    assert saved["run_id"] == "RUN1234567890" and saved["input"]["searchTerms"] == ["supplement"]
    assert [row["brand"] for row in _rows(settings)] == ["Brand Co"]


def test_fetch_and_import(project_dir: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.cli.ApifyClient", FakeClient)
    monkeypatch.setenv("APIFY_TOKEN", "tok")
    empty = _run(project_dir, "leads", "import")
    assert empty.exit_code == 1 and "Run `main.py leads scrape` first" in empty.output
    fetched = _run(project_dir, "leads", "fetch", "https://console.apify.com/view/runs/RUN1234567890", "--no-sites")
    assert fetched.exit_code == 0, fetched.output
    saved = json.loads(next(scrapes_folder(settings).glob("*.json")).read_text(encoding="utf-8"))
    assert saved["origin"] == "console"
    again = _run(project_dir, "leads", "import", "--no-sites", "--min-ads", "5")
    assert again.exit_code == 0, again.output
    assert "Added 1 new brand(s)" in again.output and "updated 1" in again.output
    assert {row["brand"] for row in _rows(settings)} == {"Brand Co", "Small Co"}
    assert NONE_SEEN not in (settings.paths.leads / CSV_NAME).read_text(encoding="utf-8-sig")  # no homepages read


# --------------------------------------------------------------------------- fixes from the first full run


def test_funnel_subdomains_and_link_services() -> None:
    assert site_domain("https://get.frenchiehealthco.com/offer") == "frenchiehealthco.com"
    assert site_domain("in.blissy.co") == "blissy.co"
    assert site_domain("shop.brand.com.au") == "brand.com.au"
    assert site_domain("get.co") == "get.co"  # two labels: nothing to strip
    for link in ("https://urlgeni.us/amzn/x", "https://amzn.markable.ai/x", "https://go.skimresources.com/x"):
        assert site_domain(link) == ""


def test_a_page_running_ads_for_a_site_that_isnt_its_own() -> None:
    found = collect([(
        [
            ad("1", "Metabolae", domain="metabolae.com", pageCategory="Digital creator"),
            ad("2", "Phil", domain="pills.com", pageCategory="Digital creator", pageInstagramUsername="philrx"),
            ad("3", "Popdust", domain="vuoriclothing.com", pageCategory="News & media website"),
            ad("4", "Nomad Vélo", domain="nomadvelo.cc", pageInstagramUsername=None),
            ad("5", "AG One", domain="drinkag1.com", pageInstagramUsername="drinkag1"),
        ],
        {},
    )])
    assert [found[key].via for key in "12345"] == [False, True, True, False, False]


def test_too_many_requests_waits_and_tries_again() -> None:
    calls: list[str] = []
    waits: list[float] = []

    def busy_then_fine(url: str, timeout: float) -> tuple[str, bytes, str]:
        calls.append(url)
        if len(calls) < 3:
            headers = {"Retry-After": "2"} if len(calls) == 1 else {}
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", headers, None)  # type: ignore[arg-type]
        return url, SHOPIFY_HOME.encode(), "utf-8"

    site = read_site("brand.com", "2026-12-14", busy_then_fine, sleep=waits.append)
    assert site.ok and site.platform == "shopify" and waits == [2.0, 15]

    def always_busy(url: str, timeout: float) -> tuple[str, bytes, str]:
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)  # type: ignore[arg-type]

    waits.clear()
    gave_up = read_site("brand.com", "2026-12-14", always_busy, sleep=waits.append)
    assert gave_up.error == "the site answered 429" and waits == [5, 15, 45]


def test_email_tools_loaded_by_google_tag_manager_count() -> None:
    home = '<html><script>(function(w,d,s,l,i){})(window,document,"script","dataLayer","GTM-AB12CD");</script></html>'
    asked: list[str] = []

    def fetch(url: str, timeout: float) -> tuple[str, bytes, str]:
        asked.append(url)
        if "googletagmanager" in url:
            return url, b'var data={"vtp_html":"<script src=\\"https://static.klaviyo.com/onsite/js/klaviyo.js\\">"}', "utf-8"
        return url, home.encode(), "utf-8"

    site = read_site("brand.com", "2026-12-14", fetch)
    assert site.email_tools == ["Klaviyo"] and site.checks == SITE_CHECKS
    assert asked == ["https://brand.com/", "https://www.googletagmanager.com/gtm.js?id=GTM-AB12CD"]

    asked.clear()

    def shows_klaviyo(url: str, timeout: float) -> tuple[str, bytes, str]:
        asked.append(url)
        return url, (SHOPIFY_HOME + "GTM-ZZ9999").encode(), "utf-8"

    shown = read_site("brand.com", "2026-12-14", shows_klaviyo)
    assert shown.email_tools == ["Klaviyo"] and asked == ["https://brand.com/"]  # seen on the page: no container read


def test_no_email_tool_seen_comes_first(settings: Settings) -> None:
    path = save(settings, [ad("1", "Brand Co", active=900), ad("2", "Unread", active=500, domain="unread.com"), ad("3", "No Email", active=60, domain="noemail.com"), ad("4", "No Email Big", active=300, domain="noemailbig.com")])

    def fetch(url: str, timeout: float) -> tuple[str, bytes, str]:
        if "unread.com" in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)  # type: ignore[arg-type]
        return url, (SHOPIFY_HOME if "brand.com" in url else "<html>Add to cart</html>").encode(), "utf-8"

    report = import_leads(settings, [path], today=TODAY, fetch=fetch)
    order = ["No Email Big", "No Email", "Unread", "Brand Co"]
    assert [row["brand"] for row in report.kept] == order
    assert [row["brand"] for row in _rows(settings)] == order


def test_pages_for_the_same_brand_collapse_into_one_row(settings: Settings) -> None:
    settings.meta_ads.max_instagram_followers = 500_000
    items = [
        ad("1", "Vuori", active=900, domain="vuoriclothing.com", pageInstagramFollowers=1_200_000),
        ad("2", "Popdust", active=220, domain="vuoriclothing.com", pageCategory="News & media website"),
        ad("3", "Truvani", active=1400, domain="truvani.com"),
        ad("4", "Melanie Duncan", active=600, domain="truvani.com", pageCategory="Company"),
        ad("5", "Deal Blog", active=300, domain="rituallabs.com", pageCategory="Personal blog"),
        ad("6", "Another Blog", active=200, domain="rituallabs.com", pageCategory="Personal blog"),
        ad("7", "Big Creator", active=150, domain="smallbrand.com", pageInstagramUsername="bigcreator", pageInstagramFollowers=2_000_000),
    ]
    report = import_leads(settings, [save(settings, items)], read_homepages=False, today=TODAY)
    assert report.too_big == 2 and report.same_brand == 2  # Vuori and Popdust (its site); Melanie Duncan, Another Blog
    brands = [row["brand"] for row in report.kept]
    assert brands == ["Truvani", "rituallabs.com (ads via Deal Blog)", "smallbrand.com (ads via Big Creator)"]
    creator_row = report.kept[-1]
    assert creator_row["ig_followers"] == "" and creator_row["instagram"] == ""  # the creator's, not the brand's


def test_one_row_per_brand_and_a_giants_other_pages_go_too(settings: Settings) -> None:
    settings.meta_ads.max_instagram_followers = 500_000
    items = [
        ad("1", "Halara", active=3500, domain="halara.com", pageInstagramFollowers=2_800_000),
        ad("2", "Halara Dress", active=456, domain="halara.com", pageInstagramFollowers=200_000),
        ad("3", "Comfy Co", active=300, domain="comfyco.com"),
        ad("4", "Comfy Co Kids", active=120, domain="comfyco.com"),
    ]
    report = import_leads(settings, [save(settings, items)], read_homepages=False, today=TODAY)
    assert report.too_big == 2 and report.same_brand == 1
    assert [row["brand"] for row in report.kept] == ["Comfy Co"]


def test_more_email_tools_count() -> None:
    for marks, tool in (("//js.iterable.com/x.js", "Iterable"), ("//js.hs-scripts.com/1.js", "HubSpot"), ("//cdn.recart.com/x", "Recart")):
        assert parse_site(f"<script src='{marks}'></script>")["email_tools"] == [tool]
