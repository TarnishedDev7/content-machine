"""Brands running lots of Meta ads, to pitch: `main.py leads scrape`, `leads fetch`, `leads import`.

An Apify actor (Automly's) searches Meta's Ad Library, one search per keyword, for active ads in one
country. Every ad carries its advertiser's Page, the Page's total of active ads in that country and
its Instagram. Advertisers with enough active ads that look like online stores become rows in
leads/meta_ads.csv. Each brand's homepage is read once (store platform, email and SMS tools, social
links) and remembered in leads/_sites.json.

Ad links are never opened: many go through click trackers, and opening one could count as a click
the advertiser pays for. Only a brand's own homepage is read.

Your columns in the CSV (status, notes, and any you add) are never overwritten, and no row is ever
removed.
"""

import csv
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from src.core.config import MetaAdsConfig, Settings

CSV_NAME = "meta_ads.csv"
SITES_NAME = "_sites.json"
SCRAPES_FOLDER = "_scrapes"
COLUMNS = [
    "brand", "active_ads", "instagram", "ig_followers", "tiktok", "x", "facebook", "website", "store",
    "email_tools", "category", "page_likes", "page_created", "country", "found_by", "ad_library",
    "first_seen", "last_seen", "status", "notes", "page_id",
]
YOURS = frozenset({"status", "notes"})  # you fill these in; never overwritten
NONE_SEEN = "none seen"  # the homepage was read and no email or SMS tool showed in it

# Not a brand's own site: click trackers, link pages, app stores, social networks and marketplaces.
NOT_A_SITE = frozenset({
    "doubleclick.net", "googleadservices.com", "google.com", "g.co", "facebook.com", "fb.com", "fb.me",
    "instagram.com", "messenger.com", "m.me", "whatsapp.com", "wa.me", "threads.net", "bit.ly",
    "tinyurl.com", "linktr.ee", "linkin.bio", "beacons.ai", "onelink.me", "app.link", "apple.com",
    "play.google.com", "youtube.com", "youtu.be", "tiktok.com", "amazon.com", "amzn.to", "walmart.com",
    "target.com", "ebay.com", "etsy.com",
    # link and affiliate redirects
    "urlgeni.us", "geni.us", "markable.ai", "skimresources.com", "shareasale.com", "linksynergy.com",
    "awin1.com", "sjv.io", "pxf.io", "rstyle.me", "shopstyle.it", "liketoknow.it", "ltk.app", "howl.me",
    "anrdoezrs.net", "jdoqocy.com", "tkqlhce.com", "dpbolvw.net", "kqzyfj.com", "lnk.to", "amzlink.to",
    "ampd.to", "click2cart.com", "smart.link", "hyperurl.co", "joylink.io",
})
# A brand's landing-page subdomain (get.brand.com): its homepage is the main domain's.
_FUNNEL_PREFIXES = frozenset({
    "get", "try", "go", "buy", "shop", "store", "offer", "offers", "lp", "landing", "pages", "promo",
    "join", "learn", "info", "fb", "ig", "in", "us", "en", "checkout", "order", "secure", "link", "links",
})
_MARKETPLACE = re.compile(r"(^|\.)amazon\.[a-z.]+$")
SHOP_BUTTONS = frozenset({"SHOP_NOW", "BUY_NOW", "ORDER_NOW"})
# Page categories of brands that sell products (Facebook's own labels, e.g. "Vitamins/supplements").
_SHOP_CATEGORY = re.compile(r"supplement|vitamin|cloth|apparel|shopping|retail|store|shop|cosmetic|beauty|jewel|fashion|footwear|shoe", re.IGNORECASE)
_NOT_A_NAME = frozenset({"www", "shop", "store", "get", "try", "buy", "us", "uk", "au", "eu"})
_PRODUCT_PATH = re.compile(r"/(products?|collections|shop)(/|$|\?)", re.IGNORECASE)

PLATFORMS: dict[str, tuple[str, ...]] = {  # store platform -> what its pages contain
    "shopify": ("cdn.shopify.com", "shopify.theme", "myshopify.com", "shopifysvc.com", "shopifycdn"),
    "woocommerce": ("woocommerce",),
    "bigcommerce": ("bigcommerce.com",),
    "magento": ("mage/cookies", "magento"),
    "salesforce": ("demandware",),
}
EMAIL_TOOLS: dict[str, tuple[str, ...]] = {  # email and SMS tools -> what their scripts load from
    "Klaviyo": ("klaviyo.com", "klaviyo.js"),
    "Omnisend": ("omnisend.com", "omnisrc.com"),
    "Mailchimp": ("list-manage.com", "chimpstatic.com"),
    "Attentive": ("attn.tv", "attentivemobile.com"),
    "Postscript": ("postscript.io",),
    "Privy": ("privy.com",),
    "Sendlane": ("sendlane.com",),
    "Drip": ("getdrip.com",),
    "Yotpo SMS": ("smsbump.com",),
    "Listrak": ("listrak.com", "listrakbi.com"),
    "Bluecore": ("bluecore.com", "bluecore.app"),
    "Emarsys": ("emarsys.net", "scarabresearch.com"),
    "Braze": ("braze.com", "appboycdn.com"),
    "Iterable": ("js.iterable.com", "api.iterable.com", "links.iterable.com"),
    "Customer.io": ("customer.io", "customerioforms"),
    "Sailthru": ("sailthru.com",),
    "Cordial": ("cordial.io", "cordial.com/track"),
    "Ometria": ("ometria.com",),
    "Dotdigital": ("dotdigital.com", "dmtrk.com", "dmtrk.net"),
    "ActiveCampaign": ("activecampaign.com", "trackcmp.net"),
    "HubSpot": ("hs-scripts.com", "hsforms.net", "hs-analytics.net"),
    "Bloomreach": ("exponea.com", "bloomreach.co"),
    "Wunderkind": ("bounceexchange.com", "bouncex.net", "wknd.ai"),
    "Justuno": ("justuno.com",),
    "Recart": ("recart.com",),
    "Emotive": ("emotiveapp.co", "emotive.io"),
    "Voyage SMS": ("voyagesms.com",),
}
_GTM_ID = re.compile(r"\bGTM-[A-Z0-9]{4,10}\b")
GTM_URL = "https://www.googletagmanager.com/gtm.js?id="
SITE_CHECKS = 3  # 2: email tools are looked for in Google Tag Manager containers too; 3: more tools
_HREF = re.compile(r"""href\s*=\s*["']([^"'<>\s]+)["']""", re.IGNORECASE)
_STORE_WORDS = re.compile(r"add[ -]to[ -](cart|bag)|/cart\b", re.IGNORECASE)
_SOCIAL_SKIP = {  # paths that are posts, share buttons or menus, not an account
    "instagram": {"p", "reel", "reels", "explore", "stories", "accounts", "tv", "direct", "share"},
    "facebook": {"sharer", "sharer.php", "share", "share.php", "dialog", "plugins", "tr", "login", "watch", "hashtag"},
    "x": {"intent", "share", "home", "hashtag", "search", "i"},
}
_MAX_PAGE_BYTES = 3_000_000
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

Fetcher = Callable[[str, float], tuple[str, bytes, str]]  # url, timeout -> (final url, body, charset)


# --------------------------------------------------------------------------- the Apify run


def scrape_input(keywords: list[str], country: str, max_ads: int) -> dict[str, Any]:
    """The actor's input: active ads for each keyword, with page totals and Instagram."""
    return {
        "searchTerms": keywords,
        "country": country,
        "activeStatus": "active",
        "maxAds": max_ads,
        "outputFormat": "clean",
        "includePageTransparency": True,
        "includeAdvertiserDetails": True,
    }


def most_cost(config: MetaAdsConfig, keywords: int, max_ads: int) -> float:
    """The most a run can cost: every ad found, plus the start fee."""
    return config.start_fee + keywords * max_ads * config.price_per_1000 / 1000


def scrapes_folder(settings: Settings) -> Path:
    return settings.paths.leads / SCRAPES_FOLDER


def scrape_files(settings: Settings) -> list[Path]:
    """Every saved Ad Library scrape, oldest first."""
    folder = scrapes_folder(settings)
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir() if path.is_file() and path.suffix.lower() == ".json")


def read_scrape(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """A saved scrape's ads and the rest of what was saved with them (input, run id, date)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)], {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"{path.name} has no list of ads ('items')")
    return [item for item in items if isinstance(item, dict)], {k: v for k, v in data.items() if k != "items"}


# --------------------------------------------------------------------------- advertisers


@dataclass
class Advertiser:
    """One Facebook Page running ads, from every ad of it seen."""

    page_id: str
    name: str = ""
    page_url: str = ""
    category: str = ""
    page_likes: int | None = None
    page_created: str = ""
    active_ads: int | None = None  # its active ads in `country`, as the Ad Library counts them
    country: str = ""
    instagram: str = ""  # username
    ig_followers: int | None = None
    domains: Counter[str] = field(default_factory=Counter)
    keywords: set[str] = field(default_factory=set)
    shop_ads: int = 0  # ads with a shop button or a link to a product or collection
    ads_seen: int = 0
    first_seen: str = ""
    last_seen: str = ""

    @property
    def website(self) -> str:
        """Its most common ad domain that is a real site ("" when every link is a tracker)."""
        return self.domains.most_common(1)[0][0] if self.domains else ""

    @property
    def via(self) -> bool:
        """A page running ads for a site that isn't its own (a creator, a publisher, a founder's
        page): neither its name nor its Instagram matches the site."""
        stem = _squash(_stem(self.website))
        if len(stem) < 3:
            return False
        own = (_squash(self.name), _squash(self.instagram))
        return not any(len(name) >= 3 and (name in stem or stem in name) for name in own)

    @property
    def sells(self) -> bool:
        """Its ads or its Page say it sells products (a shop button, a product link, a shop category)."""
        return self.shop_ads > 0 or bool(_SHOP_CATEGORY.search(self.category))

    def names(self) -> list[str]:
        """What the brand's own social accounts are likely called."""
        return [_stem(self.website)] + ([] if self.via else [self.name, self.instagram])

    def ad_library(self) -> str:
        country = self.country or "ALL"
        return (
            "https://www.facebook.com/ads/library/?active_status=active&ad_type=all"
            f"&country={country}&view_all_page_id={self.page_id}"
        )


def _stem(domain: str) -> str:
    """A domain's name part: "dosedaily" for dosedaily.co."""
    return "".join(part for part in domain.split(".")[:-1] if part not in _NOT_A_NAME)


def _squash(text: str) -> str:
    """Letters and digits only, accents dropped: "Nomad Vélo" -> "nomadvelo"."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", plain.lower())


def _first(item: dict[str, Any], *keys: str) -> Any:
    """The first of `keys` that `item` has a value for; a dotted key reads into nested objects."""
    for key in keys:
        value: Any = item
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value not in (None, ""):
            return value
    return None


def _number(value: Any) -> int | None:
    try:
        return int(value) if value is not None and str(value).strip() != "" else None
    except (TypeError, ValueError):
        return None


def site_domain(value: str | None) -> str:
    """A link's domain without "www.", or "" when it isn't a brand's own site."""
    if not value:
        return ""
    text = value.strip().lower()
    host = urllib.parse.urlsplit(text if "//" in text else "//" + text).hostname or ""
    host = host.removeprefix("www.").rstrip(".")
    if "." not in host or _MARKETPLACE.search(host):
        return ""
    if any(host == blocked or host.endswith("." + blocked) for blocked in NOT_A_SITE):
        return ""
    labels = host.split(".")
    if len(labels) >= 3 and labels[0] in _FUNNEL_PREFIXES:
        host = ".".join(labels[1:])
    return host


def _country_of(item: dict[str, Any], meta: dict[str, Any]) -> str:
    url = str(item.get("searchUrl") or "")
    country = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("country", [""])[0]
    if not country:
        country = str((meta.get("input") or {}).get("country") or "")
    return country.upper()


def collect(scrapes: Iterable[tuple[list[dict[str, Any]], dict[str, Any]]]) -> dict[str, Advertiser]:
    """Advertisers by page id, from scrapes oldest first (newer numbers win)."""
    found: dict[str, Advertiser] = {}
    for items, meta in scrapes:
        saved_day = str(meta.get("saved") or "")[:10]
        for item in items:
            page_id = str(_first(item, "pageId", "page_id", "snapshot.page_id") or "").strip()
            if not page_id:
                continue
            ad = found.setdefault(page_id, Advertiser(page_id))
            ad.ads_seen += 1
            ad.name = str(_first(item, "pageName", "page_name", "snapshot.page_name") or ad.name)
            ad.page_url = str(_first(item, "pageUrl", "page_profile_url", "snapshot.page_profile_uri") or ad.page_url)
            ad.category = str(_first(item, "pageCategory") or ad.category)
            ad.page_likes = _number(_first(item, "pageLikes", "page_like_count", "snapshot.page_like_count")) or ad.page_likes
            ad.page_created = str(_first(item, "pageCreatedDate") or ad.page_created)
            count = _number(_first(item, "pageActiveAdsCount", "pageTransparency.totalActiveAds"))
            if count is not None:
                ad.active_ads = count
                ad.country = _country_of(item, meta) or ad.country
            username = _first(item, "pageInstagramUsername", "advertiserDetails.instagramUsername")
            if username:
                ad.instagram = str(username).strip().lstrip("@")
                ad.ig_followers = _number(_first(item, "pageInstagramFollowers", "advertiserDetails.instagramFollowers"))
            link = str(_first(item, "linkUrl", "link_url", "snapshot.link_url") or "")
            domain = site_domain(_first(item, "linkDomain") or link)
            if domain:
                ad.domains[domain] += 1
            button = str(_first(item, "ctaType", "cta_type", "snapshot.cta_type") or "").upper()
            if button in SHOP_BUTTONS or _PRODUCT_PATH.search(urllib.parse.urlsplit(link).path or ""):
                ad.shop_ads += 1
            keyword = _first(item, "searchTerm")
            if keyword:
                ad.keywords.add(str(keyword).strip().lower())
            day = str(_first(item, "scrapedAt") or saved_day)[:10]
            if day:
                ad.first_seen = min(ad.first_seen or day, day)
                ad.last_seen = max(ad.last_seen, day)
    return found


# --------------------------------------------------------------------------- homepages


@dataclass
class Site:
    """What a brand's homepage showed, the day it was read."""

    checked: str
    ok: bool
    url: str = ""
    platform: str = ""  # shopify, woocommerce... ("" when none showed)
    store: bool = False  # a platform, or "add to cart" on the page
    email_tools: list[str] = field(default_factory=list)
    socials: dict[str, str] = field(default_factory=dict)  # instagram, tiktok, x, facebook, youtube -> link
    error: str = ""
    checks: int = 1  # which checks it went through (SITE_CHECKS); older reads may need another look


def _account(network: str, path: str) -> str | None:
    """The account part of a social link's path, or None for posts and share buttons."""
    parts = [part for part in path.split("/") if part]
    if not parts:
        return None
    first = parts[0]
    if network == "tiktok":
        return first if first.startswith("@") and len(first) > 1 else None
    if network == "youtube":
        if first.startswith("@"):
            return first
        return "/".join(parts[:2]) if first in {"c", "channel", "user"} and len(parts) > 1 else None
    if first.lower() in _SOCIAL_SKIP.get(network, set()) or first.endswith(".php"):
        return None
    return first


def social_links(html: str, base: str = "", names: Iterable[str] = ()) -> dict[str, str]:
    """The brand's own accounts linked from a page, one per network: the one named like the brand,
    else the last one (the footer's). Pages also link creators' accounts, in reviews and UGC."""
    hosts = {
        "instagram.com": "instagram", "tiktok.com": "tiktok", "x.com": "x", "twitter.com": "x",
        "facebook.com": "facebook", "youtube.com": "youtube",
    }
    keys = [key for key in (_squash(name) for name in names) if len(key) >= 4]
    options: dict[str, list[tuple[str, str]]] = {}
    for href in _HREF.findall(html):
        url = urllib.parse.urljoin(base, href.replace("&amp;", "&"))
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
        network = hosts.get(host)
        account = _account(network, parts.path) if network else None
        if network and account:
            link = f"https://{'x.com' if network == 'x' else host}/{account}"
            options.setdefault(network, []).append((_squash(account), link))
    found: dict[str, str] = {}
    for network, links in options.items():
        named = [link for account, link in links if len(account) >= 3 and any(account in key or key in account for key in keys)]
        found[network] = named[0] if named else links[-1][1]
    return found


def parse_site(html: str, url: str = "", names: Iterable[str] = ()) -> dict[str, Any]:
    """Store platform, email and SMS tools and social links, from a homepage's HTML."""
    lower = html.lower()
    platform = next((name for name, marks in PLATFORMS.items() if any(mark in lower for mark in marks)), "")
    tools = [name for name, marks in EMAIL_TOOLS.items() if any(mark in lower for mark in marks)]
    return {
        "platform": platform,
        "store": bool(platform) or bool(_STORE_WORDS.search(html)),
        "email_tools": tools,
        "socials": social_links(html, url, names),
    }


def _fetch(url: str, timeout: float) -> tuple[str, bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "text/html,*/*;q=0.8"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (https only)
        return response.geturl(), response.read(_MAX_PAGE_BYTES), response.headers.get_content_charset() or "utf-8"


def _wait_for(exc: urllib.error.HTTPError, attempt: int) -> float:
    """Seconds to wait after "too many requests": the site's Retry-After, else 5, 15, 45."""
    try:
        asked = float((exc.headers or {}).get("Retry-After") or 0)
    except (TypeError, ValueError):
        asked = 0
    return min(asked or 5 * 3**attempt, 60)


def read_site(
    domain: str,
    today: str,
    fetch: Fetcher | None = None,
    names: Iterable[str] = (),
    timeout: float = 20,
    sleep: Callable[[float], None] = time.sleep,
    retries: int = 3,
) -> Site:
    """Read `domain`'s homepage once (the homepage only: never an ad's link). `names`: what the
    brand's accounts are likely called, to tell them from creators' accounts on the page. "Too many
    requests" (Shopify limits by IP across all its stores) waits and tries again."""
    for attempt in range(retries + 1):
        try:
            final, body, charset = (fetch or _fetch)(f"https://{domain}/", timeout)
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt < retries:
                sleep(_wait_for(exc, attempt))
                continue
            return Site(today, ok=False, error=f"the site answered {exc.code}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return Site(today, ok=False, error=str(getattr(exc, "reason", exc))[:120])
    html = _text(body, charset)
    found = parse_site(html, final, names)
    if not found["email_tools"]:
        found["email_tools"] = _tag_manager_tools(html, fetch or _fetch, timeout)
    return Site(today, ok=True, url=final, checks=SITE_CHECKS, **found)


def _text(body: bytes, charset: str) -> str:
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _tag_manager_tools(html: str, fetch: Fetcher, timeout: float) -> list[str]:
    """Email and SMS tools loaded through the page's Google Tag Manager containers (public files),
    which the homepage itself doesn't show."""
    tools: list[str] = []
    for container in list(dict.fromkeys(_GTM_ID.findall(html)))[:3]:
        try:
            _, body, charset = fetch(GTM_URL + container, timeout)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            continue
        lower = _text(body, charset).lower()
        tools += [name for name, marks in EMAIL_TOOLS.items() if name not in tools and any(mark in lower for mark in marks)]
    return tools


def load_sites(settings: Settings) -> dict[str, Site]:
    path = settings.paths.leads / SITES_NAME
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {domain: Site(**value) for domain, value in data.items() if isinstance(value, dict)}


def save_sites(settings: Settings, sites: dict[str, Site]) -> None:
    path = settings.paths.leads / SITES_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {domain: asdict(sites[domain]) for domain in sorted(sites)}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def stale(site: Site | None, today: date, refresh_days: int) -> bool:
    if site is None or not site.ok:
        return True  # never read, or it failed: try again
    if site.checks < SITE_CHECKS and not site.email_tools:
        return True  # read before the tag manager check, and no tool showed: look again
    try:
        return (today - date.fromisoformat(site.checked)).days >= refresh_days
    except ValueError:
        return True


def read_sites(
    domains: list[str], today: date, fetch: Fetcher | None = None, names: dict[str, list[str]] | None = None, workers: int = 3
) -> dict[str, Site]:
    """Read several homepages at once."""
    if not domains:
        return {}
    names = names or {}
    with ThreadPoolExecutor(max_workers=min(workers, len(domains))) as pool:
        results = pool.map(lambda domain: read_site(domain, today.isoformat(), fetch, names.get(domain, ())), domains)
        return dict(zip(domains, results))


# --------------------------------------------------------------------------- the CSV


@dataclass
class LeadsReport:
    advertisers: int = 0
    no_count: int = 0  # the scrape had no page totals for them
    below: int = 0
    too_big: int = 0
    not_stores: int = 0
    same_brand: int = 0  # pages running ads for a brand with its own page here (or another such page)
    kept: list[dict[str, str]] = field(default_factory=list)  # rows of this import, most active ads first
    added: int = 0
    updated: int = 0
    sites_read: int = 0
    sites_failed: int = 0
    csv_path: Path | None = None


def lead_row(ad: Advertiser, site: Site | None) -> dict[str, str]:
    """The CSV row. A page running another brand's ads gets that brand's site and accounts."""
    socials = site.socials if site and site.ok else {}
    own_instagram = ad.instagram and not ad.via
    instagram = f"https://instagram.com/{ad.instagram}" if own_instagram else socials.get("instagram", "")
    sells = ad.sells or bool(site and site.ok and site.store)
    store = (site.platform if site and site.ok else "") or ("store" if sells else "")
    tools = (", ".join(site.email_tools) or NONE_SEEN) if site and site.ok else ""
    return {
        "brand": f"{ad.website} (ads via {ad.name})" if ad.via else ad.name,
        "active_ads": "" if ad.active_ads is None else str(ad.active_ads),
        "instagram": instagram,
        "ig_followers": "" if ad.ig_followers is None or not own_instagram else str(ad.ig_followers),
        "tiktok": socials.get("tiktok", ""),
        "x": socials.get("x", ""),
        "facebook": socials.get("facebook", "") if ad.via else ad.page_url or socials.get("facebook", ""),
        "website": f"https://{ad.website}" if ad.website else "",
        "store": store,
        "email_tools": tools,
        "category": ad.category,
        "page_likes": "" if ad.page_likes is None else str(ad.page_likes),
        "page_created": ad.page_created,
        "country": ad.country,
        "found_by": "; ".join(sorted(ad.keywords)),
        "ad_library": ad.ad_library(),
        "first_seen": ad.first_seen,
        "last_seen": ad.last_seen,
        "status": "new",
        "notes": "",
        "page_id": ad.page_id,
    }


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not path.is_file():
        return list(COLUMNS), []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = list(reader.fieldnames or [])
        rows = [{key: value or "" for key, value in row.items() if key is not None} for row in reader]
    return header + [column for column in COLUMNS if column not in header], rows


def merge_rows(header: list[str], rows: list[dict[str, str]], new: list[dict[str, str]]) -> tuple[list[dict[str, str]], int, int]:
    """Fold this import's rows into the file's: your columns and first_seen stay, an empty new value
    never blanks a known one, and every row stays."""
    by_page = {row.get("page_id", ""): row for row in rows if row.get("page_id")}
    added = updated = 0
    for lead in new:
        row = by_page.get(lead["page_id"])
        if row is None:
            rows.append({column: lead.get(column, "") for column in header})
            by_page[lead["page_id"]] = rows[-1]
            added += 1
            continue
        for column, value in lead.items():
            if column in YOURS or (column == "first_seen" and row.get(column)) or value == "":
                continue
            row[column] = value
        updated += 1
    return rows, added, updated


def pitch_order(row: dict[str, str]) -> tuple[int, int]:
    """Brands with no email tool seen first, then the ones whose homepage couldn't be read, then the
    rest; the most active ads first in each."""
    tools = row.get("email_tools", "")
    group = 0 if tools == NONE_SEEN else 1 if not tools else 2
    try:
        ads = int(row.get("active_ads") or 0)
    except ValueError:
        ads = 0
    return group, -ads


def write_csv(path: Path, header: list[str], rows: list[dict[str, str]]) -> None:
    """Write through a temporary file, so a failed write never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


def import_leads(
    settings: Settings,
    paths: list[Path],
    min_ads: int | None = None,
    read_homepages: bool | None = None,
    dry_run: bool = False,
    today: date | None = None,
    fetch: Fetcher | None = None,
) -> LeadsReport:
    """Advertisers from saved scrapes -> leads/meta_ads.csv (the ones with enough active ads that
    look like stores)."""
    config = settings.meta_ads
    today = today or date.today()
    minimum = config.min_active_ads if min_ads is None else min_ads
    read_homepages = config.read_sites if read_homepages is None else read_homepages
    advertisers = collect(read_scrape(path) for path in paths)
    report = LeadsReport(advertisers=len(advertisers), csv_path=settings.paths.leads / CSV_NAME)

    candidates: list[Advertiser] = []
    brand_sites: set[str] = set()  # sites whose own page runs enough ads, kept or too big
    giant_sites: set[str] = set()  # sites whose own page was cut as too big: their other pages go too
    for ad in advertisers.values():
        if ad.active_ads is None:
            report.no_count += 1
        elif ad.active_ads < minimum:
            report.below += 1
        elif config.max_instagram_followers and not ad.via and (ad.ig_followers or 0) > config.max_instagram_followers:
            report.too_big += 1
            brand_sites.add(ad.website)
            giant_sites.add(ad.website)
        else:
            candidates.append(ad)
            if not ad.via:
                brand_sites.add(ad.website)

    sites = load_sites(settings)
    if read_homepages and not dry_run:
        due = sorted({ad.website for ad in candidates if ad.website and stale(sites.get(ad.website), today, config.site_refresh_days)})
        names: dict[str, list[str]] = {}
        for ad in candidates:
            names.setdefault(ad.website, []).extend(ad.names())
        fresh = read_sites(due, today, fetch, names)
        report.sites_read = sum(site.ok for site in fresh.values())
        report.sites_failed = len(fresh) - report.sites_read
        sites.update(fresh)
        if fresh:
            save_sites(settings, sites)

    via_sites: set[str] = set()
    own_sites: set[str] = set()
    for ad in sorted(candidates, key=lambda a: (-(a.active_ads or 0), a.name.lower())):
        site = sites.get(ad.website) if ad.website else None
        looks_like_store = ad.sells or bool(site and site.ok and site.store)
        if ad.website and ad.website in giant_sites:
            report.too_big += 1  # another page of a brand cut as too big
        elif config.stores_only and not looks_like_store:
            report.not_stores += 1
        elif ad.website and (ad.website in own_sites or ad.via and (ad.website in brand_sites or ad.website in via_sites)):
            report.same_brand += 1  # the brand already has a row: one row per brand
        else:
            (via_sites if ad.via else own_sites).add(ad.website)
            report.kept.append(lead_row(ad, site))

    report.kept.sort(key=pitch_order)
    header, rows = read_csv(report.csv_path)
    rows, report.added, report.updated = merge_rows(header, rows, report.kept)
    rows.sort(key=pitch_order)
    if not dry_run and report.kept:
        write_csv(report.csv_path, header, rows)
    return report
