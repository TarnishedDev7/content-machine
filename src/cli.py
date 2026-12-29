"""Command line for the local tools. Claude Code runs these too.

Commands stay thin: they call src.core functions and only handle display.
"""

import json
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from src import __version__
from src.analytics.importer import (
    ImportPlan,
    apply_import,
    plan_import,
    posts_folder,
    sorting_path,
    write_unsorted_report,
)
from src.analytics.stats import RATE_METRICS, STAT_METRICS, breakdown, load_posts, medians, rates, top_posts
from src.analytics.x_export import ExportError
from src.core.config import ConfigError, Settings, load_settings
from src.core.files import iter_files
from src.core.schemas import Ownership
from src.core.workspace import Check, DoctorReport, SourceInventory, Status, init_workspace, run_doctor
from src.evaluation.checks import DraftCheck, Level, check_drafts, collect_drafts, x_length
from src.ingestion.outline import estimate_tokens, outline
from src.ingestion.pdf_images import image_pages, images_folder, pages_to_look_at, save_images
from src.ingestion.readers import PAGE_LINE, ReadError, is_readable, readable_text
from src.knowledge.wiki import Severity, write_catalog
from src.knowledge.wiki import lint as lint_knowledge
from src.retrieval.index import (
    GROUPS,
    Hit,
    UnknownCollection,
    duplicates_of,
    index_stats,
    key_terms,
    refresh,
)
from src.retrieval.index import search as search_index
from src.scraping.apify import TERMINAL, TOKEN_NAME, ApifyClient, ApifyError, load_token, run_id_from
from src.scraping.meta_ads import CSV_NAME, import_leads, most_cost, scrape_input
from src.scraping.meta_ads import scrape_files as meta_ads_scrapes
from src.scraping.meta_ads import scrapes_folder as meta_ads_folder
from src.scraping.x_import import (
    FREE_PLAN_CAPS,
    KINDS,
    RANK_NAMES,
    Account,
    XImportPlan,
    apply_x_import,
    plan_scrape,
    plan_x_import,
    resolve_accounts,
    save_scrape,
    scrape_files,
    watchlist,
)
from src.scraping.x_posts import ScrapeError
from src.scraping.x_study import apply_labels, write_digest
from src.utils.logging import setup_logging

# soft_wrap: never break long lines, so file paths and line numbers stay copyable.
console = Console(highlight=False, soft_wrap=True)

app = typer.Typer(
    help=(
        "Content Machine: local tools for your X personal brand. "
        "Claude Code does the thinking; these commands do the mechanical work."
    ),
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
)

performance_app = typer.Typer(
    help="Your numbers on X: import X analytics exports into your posts.",
    no_args_is_help=True,
)
app.add_typer(performance_app, name="performance")

x_app = typer.Typer(
    help="Other accounts on X: scrape competitors' and creators' posts with Apify and file them.",
    no_args_is_help=True,
)
app.add_typer(x_app, name="x")

leads_app = typer.Typer(
    help="Brands to pitch: find stores running lots of Meta ads (Apify) and list them in leads/meta_ads.csv.",
    no_args_is_help=True,
)
app.add_typer(leads_app, name="leads")
_MIN_ADS_HELP = "Keep advertisers with at least this many active ads. Default: meta_ads.min_active_ads (51)."

_ICONS = {
    Status.OK: ("✓", "green"),
    Status.INFO: ("•", "cyan"),
    Status.WARN: ("!", "yellow"),
    Status.FAIL: ("✗", "red"),
}


def _show_version(value: bool) -> None:
    if value:
        console.print(f"Content Machine {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Use a different config file.", show_default=False),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Show debug logs.")] = False,
    version: Annotated[
        bool,
        typer.Option("--version", callback=_show_version, is_eager=True, help="Show the version and exit."),
    ] = False,
) -> None:
    try:
        settings = load_settings(config)
    except ConfigError as exc:
        console.print(Text("Configuration problem", style="bold red"))
        console.print(Text(str(exc)))
        raise typer.Exit(code=2) from exc
    setup_logging("DEBUG" if verbose else settings.logging.level, settings.logging.file)
    ctx.obj = settings


@app.command()
def init(ctx: typer.Context) -> None:
    """Create any missing folders and the analytics CSV. Safe to re-run: it never overwrites files."""
    settings: Settings = ctx.obj
    report = init_workspace(settings)
    if not report.changed:
        console.print("[green]✓[/green] Everything is already in place.")
        return
    for folder in report.created_dirs:
        console.print(f"  [green]+[/green] {escape(settings.relative(folder))}/")
    for file in report.created_files:
        console.print(f"  [green]+[/green] {escape(settings.relative(file))}")
    console.print(
        f"\nCreated {len(report.created_dirs)} folder(s) and {len(report.created_files)} file(s)."
    )


@app.command()
def doctor(ctx: typer.Context) -> None:
    """Check the setup: Python, CLAUDE.md, folders, brand files, library, analytics and content."""
    settings: Settings = ctx.obj
    report = run_doctor(settings)
    console.rule(f"[bold]{escape(settings.project.name)}[/bold] · doctor")
    _print_checks(report.checks)
    _print_sources(settings, report.sources)
    _print_summary(report)
    if report.count(Status.FAIL):
        raise typer.Exit(code=1)


@app.command()
def check(
    ctx: typer.Context,
    paths: Annotated[
        list[Path] | None,
        typer.Argument(help="Draft files or folders. Default: content/drafts.", show_default=False),
    ] = None,
) -> None:
    """Check drafts: banned phrases, length, skimmability, hashtags, open [SLOT?] markers and tags."""
    settings: Settings = ctx.obj
    files, missing = collect_drafts(paths or [settings.paths.content / "drafts"])
    for path in missing:
        console.print(Text(f"✗ not found: {path}", style="red"))
    if not files:
        console.print("No drafts to check.")
        raise typer.Exit(code=1 if missing else 0)

    batch = check_drafts(files, settings)
    for draft in batch.drafts:
        _print_draft_check(settings, draft)
    for issue in batch.issues:
        console.print(Text(f"! batch: {issue.message}", style="yellow"))

    errors, warnings = batch.count(Level.ERROR), batch.count(Level.WARNING)
    console.print(f"\n{len(batch.drafts)} draft(s): {errors} error(s), {warnings} warning(s)")
    if errors or missing:
        raise typer.Exit(code=1)


@app.command()
def index(
    ctx: typer.Context,
    rebuild: Annotated[bool, typer.Option("--rebuild", help="Start from scratch instead of updating.")] = False,
) -> None:
    """Update the search index and the knowledge catalog. Searches update the index themselves."""
    settings: Settings = ctx.obj
    report = refresh(settings, rebuild=rebuild)
    _, catalog_changed = write_catalog(settings)
    if report.changed:
        console.print(
            f"[green]✓[/green] Index updated: {len(report.added)} new, {len(report.updated)} changed, "
            f"{len(report.removed)} removed, {report.unchanged} unchanged."
        )
    else:
        console.print("[green]✓[/green] Index already up to date.")
    console.print(f"  {report.files} files, {report.chunks} searchable pieces")
    console.print(f"  knowledge/catalog.md {'rebuilt' if catalog_changed else 'already current'}")
    for path, problem in index_stats(settings).problems:
        console.print(Text(f"  ! {path}: {problem}", style="yellow"))


@app.command()
def search(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help='Plain words; put "exact phrases" in quotes.')],
    within: Annotated[
        list[str] | None,
        typer.Option(
            "--in",
            help="Only these collections, groups or topics (repeatable): knowledge, library, brain, research, "
            "content, a source name such as competitors, or a topic folder such as mogul or sms.",
            show_default=False,
        ),
    ] = None,
    voice: Annotated[bool, typer.Option("--voice", help="Only your own words (voice examples).")] = False,
    raw: Annotated[bool, typer.Option("--raw", help="Include the full text of PDFs and other originals.")] = False,
    limit: Annotated[int | None, typer.Option("-k", "--limit", min=1, max=50, help="How many results.")] = None,
    full: Annotated[bool, typer.Option("--full", help="Show each result's whole text, not a snippet.")] = False,
) -> None:
    """Search everything the machine knows, and show the exact lines to read."""
    settings: Settings = ctx.obj
    report = refresh(settings)
    if report.touched(settings.relative(settings.paths.knowledge) + "/"):
        write_catalog(settings)
    try:
        result = search_index(
            settings, query, within=within or (), voice_only=voice, include_raw=raw, limit=limit, refresh_first=False
        )
    except UnknownCollection as exc:
        console.print(Text(f"✗ {exc}", style="red"))
        raise typer.Exit(code=2) from exc
    if not result.terms:
        console.print("Nothing to search for: use a few meaningful words.")
        raise typer.Exit(code=1)

    groups = [group for group in GROUPS if any(c.group == group for c in result.searched)]
    scope = ", ".join([*result.topics, *groups]) + ("" if raw else "; originals left out (--raw adds them)")
    shown = f"{len(result.hits)} of {result.total}" if result.total > len(result.hits) else str(len(result.hits))
    console.print(Text(f'{shown} match(es) for "{query}" in {scope}', style="bold"))
    if not result.hits:
        console.print("Try other words, --raw for originals nobody has summarized yet, or a wider --in.")
        return
    for number, hit in enumerate(result.hits, start=1):
        _print_hit(number, hit, full)


def _print_hit(number: int, hit: Hit, full: bool) -> None:
    lines = f"{hit.line_start}-{hit.line_end}" if hit.line_end > hit.line_start else str(hit.line_start)
    label = f"{hit.collection} ({hit.label}{', raw' if hit.kind == 'raw' else ''})"
    if hit.read_path == hit.path:
        console.print(Text.assemble(f"\n{number}. ", (f"{hit.path}:{lines}", "bold"), f" · {label}"))
    else:
        page = f", page {hit.page}" if hit.page else ""
        console.print(Text.assemble(f"\n{number}. ", (f"{hit.path}{page}", "bold"), f" · {label}"))
        console.print(Text(f"   read: {hit.read_path}:{lines}", style="dim"))
    console.print(Text(f"   {hit.heading}", style="cyan"))
    text = hit.body if full else hit.snippet
    if full and len(text) > 1500:
        text = text[:1500].rstrip() + " …"
    if text:
        indented = "\n".join(f"   {line}" for line in text.splitlines()) if full else f"   {text}"
        console.print(Text(indented))


@app.command()
def extract(
    ctx: typer.Context,
    path: Annotated[Path, typer.Argument(help="A PDF, Word file, transcript or text file.")],
    part_words: Annotated[int, typer.Option("--part-words", min=200, help="Words per part of the outline.")] = 1500,
    images: Annotated[
        bool, typer.Option("--images", help="Also save a PDF's pictures (slides, charts, example emails) to look at.")
    ] = False,
) -> None:
    """Turn a file into text once, and show an outline so it can be read one part at a time."""
    settings: Settings = ctx.obj
    if not path.is_absolute() and not path.exists():
        path = settings.root / path
    path = path.resolve()
    if not path.is_file():
        console.print(Text(f"✗ not found: {path}", style="red"))
        raise typer.Exit(code=1)
    if not is_readable(path):
        console.print(Text(f"✗ no text to extract from {path.suffix} files: look at it directly instead", style="red"))
        raise typer.Exit(code=1)

    refresh(settings)  # so duplicates and the closest knowledge entries are current
    try:
        text, read_path = readable_text(settings, path)
    except ReadError as exc:
        console.print(Text(f"✗ {settings.relative(path)}: {exc}", style="red"))
        raise typer.Exit(code=1) from exc

    lines = text.split("\n")
    parts = outline(text, part_words)
    words = sum(part.words for part in parts)
    pages = [int(m.group(1)) for line in lines if (m := PAGE_LINE.match(line.strip()))]
    size = f"{len(pages)} pages · " if pages else ""
    console.print(Text(settings.relative(path), style="bold"))
    console.print(f"  text: {escape(settings.relative(read_path))} ({len(lines)} lines)")
    console.print(f"  {size}{words:,} words · about {estimate_tokens(words):,} tokens to read in full")
    if path.suffix.lower() not in (".md", ".markdown"):
        note = path.with_suffix(".md")
        status = "exists" if note.is_file() else "none yet"
        console.print(f"  note: {escape(settings.relative(note))} ({status})")
    for duplicate in duplicates_of(settings, path):
        console.print(Text(f"  ! same text as {duplicate}", style="yellow"))
    is_pdf = path.suffix.lower() == ".pdf"
    if is_pdf and not images:
        picture_pages = pages_to_look_at(_page_words(lines), image_pages(path))
        if picture_pages:
            console.print(
                Text(
                    f"  ! little text but pictures on page(s) {_page_ranges(picture_pages)}: "
                    "add --images to save the pictures and look at them",
                    style="yellow",
                )
            )
    if words == 0:
        console.print(Text("  ! no text found: its content is in pictures", style="yellow"))
    else:
        console.print(Text(f"\n{len(parts)} part(s); read one at a time (Read with offset/limit):", style="bold"))
        for part in parts:
            where = f"lines {part.line_start}-{part.line_end}" + (f" · {part.pages}" if part.pages else "")
            heading = f" · {part.heading}" if part.heading else ""
            console.print(Text(f"  {part.number}. {where} · {part.words:,} words{heading}"))
            console.print(Text(f'     starts: "{part.opening}"', style="dim"))
            console.print(Text(f"     {_closest_entry(settings, lines[part.line_start - 1 : part.line_end])}", style="dim"))
    if is_pdf and images:
        _print_pdf_images(settings, path)


def _page_words(lines: list[str]) -> dict[int, int]:
    """Words on each page of a converted PDF (pages start with a "[page N]" line)."""
    words: dict[int, int] = {}
    page = 0
    for line in lines:
        match = PAGE_LINE.match(line.strip())
        if match:
            page = int(match.group(1))
            words.setdefault(page, 0)
        elif page:
            words[page] += len(line.split())
    return words


def _page_ranges(pages: list[int]) -> str:
    """[2, 3, 5, 6, 7] → "2-3, 5-7"."""
    ranges: list[str] = []
    start = previous = None
    for page in sorted(pages):
        if start is None:
            start = previous = page
        elif page == previous + 1:
            previous = page
        else:
            ranges.append(f"{start}-{previous}" if previous != start else str(start))
            start = previous = page
    if start is not None:
        ranges.append(f"{start}-{previous}" if previous != start else str(start))
    return ", ".join(ranges)


def _print_pdf_images(settings: Settings, path: Path) -> None:
    folder = images_folder(settings, path)
    for old in folder.glob("p*-*.*") if folder.is_dir() else []:  # a fresh set each time
        old.unlink()
    result = save_images(path, folder)
    if result.saved:
        console.print(Text(f"\nPictures saved: {len(result.saved)}; look at the ones you need with Read:", style="bold"))
        for image in result.saved:
            console.print(f"  p{image.page}: {escape(settings.relative(image.path))} ({image.width}x{image.height})")
    else:
        console.print(Text("\nNo pictures to save.", style="bold"))
    left_out = []
    if result.backgrounds:
        left_out.append(f"{result.backgrounds} background(s) repeated on most pages")
    if result.icons:
        left_out.append(f"{result.icons} icon(s) under 120 pixels")
    if result.invisible:
        left_out.append(f"{result.invisible} hidden by a fully transparent mask")
    if left_out:
        console.print(Text(f"  left out: {', '.join(left_out)}", style="dim"))
    for page, reason in result.skipped:
        console.print(Text(f"  ! p{page}: skipped, {reason}", style="yellow"))


def _closest_entry(settings: Settings, lines: list[str]) -> str:
    """The knowledge entry most like this part, as a hint of what's already known."""
    terms = key_terms("\n".join(lines))
    if not terms:
        return "knowledge: nothing to compare"
    result = search_index(settings, " ".join(terms), within=["knowledge"], limit=1, refresh_first=False)
    if not result.hits:
        return "knowledge: nothing close yet"
    hit = result.hits[0]
    found = f"{hit.heading} {hit.body}".lower()
    shared = sum(1 for term in terms if term[:5] in found)
    if shared < 3:
        return "knowledge: nothing close yet"
    return f"knowledge: closest is {hit.path}:{hit.line_start} ({hit.heading}; {shared} of {len(terms)} key words)"


@app.command()
def lint(
    ctx: typer.Context,
    show_all: Annotated[bool, typer.Option("--all", help="List every item instead of the first 10 of each kind.")] = False,
) -> None:
    """Check the knowledge base: missing sources, broken links, duplicate entries, resources not read yet."""
    settings: Settings = ctx.obj
    issues = lint_knowledge(settings)
    styles = {Severity.ERROR: ("✗", "red"), Severity.WARNING: ("!", "yellow"), Severity.INFO: ("•", "cyan")}
    for severity in Severity:
        found = [issue for issue in issues if issue.severity is severity]
        limit = None if show_all or severity is not Severity.INFO else 10
        for issue in found[:limit]:
            icon, style = styles[severity]
            console.print(Text.assemble((f"{icon} ", style), (issue.where, "bold"), f": {issue.message}"))
        if limit is not None and len(found) > limit:
            console.print(Text(f"  ... and {len(found) - limit} more (--all lists them)", style="dim"))

    errors = sum(1 for issue in issues if issue.severity is Severity.ERROR)
    warnings = sum(1 for issue in issues if issue.severity is Severity.WARNING)
    unread = sum(1 for issue in issues if issue.severity is Severity.INFO and "not read yet" in issue.message)
    summary = f"{errors} error(s), {warnings} warning(s), {unread} resource(s) not read yet"
    console.print(f"\n{'[red]✗' if errors else '[green]✓'} {summary}[/]")
    if errors:
        raise typer.Exit(code=1)


@performance_app.command("import")
def performance_import(
    ctx: typer.Context,
    exports: Annotated[
        list[Path] | None,
        typer.Argument(help="X analytics export(s). Default: every .csv in analytics/imports/.", show_default=False),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would change; write only the list of rows to sort.")
    ] = False,
    details: Annotated[bool, typer.Option("--details", help="List every post that gets new numbers.")] = False,
) -> None:
    """Import X exports: numbers for your filed posts, files for new ones, tiers by the new median."""
    settings: Settings = ctx.obj
    paths = exports or [
        path for path in iter_files(settings.paths.analytics_imports, recursive=False) if path.suffix.lower() == ".csv"
    ]
    missing = [path for path in paths if not path.is_file()]
    for path in missing:
        console.print(Text(f"✗ not found: {path}", style="red"))
    if not paths or missing:
        if not paths:
            console.print(f"No exports in {settings.relative(settings.paths.analytics_imports)}/. Drop X's CSV there.")
        raise typer.Exit(code=1)
    try:
        plan = plan_import(settings, paths)
    except ExportError as exc:
        console.print(Text(f"✗ {exc}", style="red"))
        raise typer.Exit(code=1) from exc

    _print_import_plan(settings, plan, details)
    report = write_unsorted_report(settings, plan)
    if report is not None:
        console.print(
            f"\n{len(plan.unsorted)} row(s) to sort: {escape(settings.relative(report))}. Add them to "
            f"{escape(settings.relative(sorting_path(settings)))} and run this again."
        )
    if plan.errors:
        for error in plan.errors:
            console.print(Text(f"✗ {error}", style="red"))
        console.print("\n[red]✗[/red] Nothing written: fix the sorting file first.")
        raise typer.Exit(code=1)
    if dry_run:
        console.print("\nDry run: nothing else written.")
        return
    result = apply_import(settings, plan)
    console.print(
        f"\n[green]✓[/green] {result.updated} post(s) updated, {result.created} filed, {result.moved} moved, "
        f"{len(result.references)} file(s) with references updated"
        + (", post_performance.csv updated." if result.csv_written else ".")
    )


def _print_import_plan(settings: Settings, plan: ImportPlan, details: bool) -> None:
    parts = sum(len(group.parts) for group in plan.groups) - len(plan.groups)
    console.print(
        f"Read {len(plan.exports)} export(s): {plan.rows_read} rows, {len(plan.groups)} after joining "
        f"{parts} thread part(s) into {plan.threads} thread(s)."
    )
    console.print(
        f"Your filed posts found in the export: {len(plan.matches)}, {len(plan.updated)} with new numbers."
    )
    if details:
        for match in plan.updated:
            changed = ", ".join(
                f"{key} {old if old is not None else '-'} → {new}" if key not in ("url",) else "link added"
                for key, (old, new) in match.changes.items()
            )
            console.print(Text(f"  {match.post.path.name}: {changed}", style="dim"))
    tiers = Counter(new.path.parent.name for new in plan.new_posts)
    spread = ", ".join(f"{count} {folder}" for folder, count in sorted(tiers.items()))
    console.print(f"New posts to file: {len(plan.new_posts)}" + (f" ({spread})" if spread else ""))
    if plan.left_out:
        kinds = ", ".join(f"{count} {kind}" for kind, count in sorted(plan.left_out.items()))
        console.print(f"Left out as sorted: {kinds}")
    console.print(f"Not sorted yet: {len(plan.unsorted)}")
    if plan.median is not None:
        console.print(
            f"Median: {plan.median:g} views over {plan.with_numbers} posts. "
            f"Top: {2 * plan.median:g}+ views. Under: below {plan.median / 2:g}."
        )
    for source, target in plan.moves:
        console.print(f"  move {source.parent.name} → {target.parent.name}: {source.name}")
    for warning in plan.warnings:
        console.print(Text(f"! {warning}", style="yellow"))


_KIND_HELP = "competitor or creator: where to file accounts that have no folder and aren't in config.yaml."
_TOP_HELP = "Tag each account's N most popular posts top<N> (every post is filed); 0 tags none. Default: top_posts."


@x_app.command("scrape")
def x_scrape(
    ctx: typer.Context,
    handles: Annotated[
        list[str] | None,
        typer.Argument(help="X handles. Default: the accounts in config.yaml (x_scraper).", show_default=False),
    ] = None,
    kind: Annotated[str | None, typer.Option("--as", help=_KIND_HELP, show_default=False)] = None,
    max_posts: Annotated[
        int | None,
        typer.Option("--max", min=20, help="Posts to fetch per account. Default: first_max, then update_max.", show_default=False),
    ] = None,
    top: Annotated[int | None, typer.Option("--top", min=0, help=_TOP_HELP, show_default=False)] = None,
    since: Annotated[
        str | None,
        typer.Option("--since", help="Only posts from this day on (YYYY-MM-DD). Default: since the newest filed.", show_default=False),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option("--until", help="Only posts before this day (YYYY-MM-DD), to fill months a long search skipped.", show_default=False),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the searches and the most it could cost; run nothing.")] = False,
    in_console: Annotated[
        bool,
        typer.Option("--console", help="Don't run: write the input to paste into the Apify console, then use `x fetch`."),
    ] = False,
) -> None:
    """Scrape X posts with Apify (your token in .env), save them, file them and tag each account's top posts."""
    settings: Settings = ctx.obj
    accounts = _x_accounts(settings, handles, kind)
    days: dict[str, date | None] = {}
    for flag, value in (("--since", since), ("--until", until)):
        try:
            days[flag] = date.fromisoformat(value) if value else None
        except ValueError as exc:
            console.print(Text(f"✗ {flag} takes a day as YYYY-MM-DD, not {value!r}", style="red"))
            raise typer.Exit(code=2) from exc

    config = settings.x_scraper
    plan = plan_scrape(settings, accounts, max_posts, days["--since"], days["--until"])
    keep = config.top_posts if top is None else top
    console.print(f"Actor: {config.actor}")
    for run in plan.runs:
        for account, query in zip(run.accounts, run.queries):
            console.print(Text(f"  @{account.handle} → {settings.relative(account.folder)}/  ·  {query}  ·  up to {run.max_items}"))
    cost = plan.cost(config.price_per_1000)
    console.print(f"Up to {plan.max_posts} posts: at most about ${cost:.2f} (${config.price_per_1000:g} per 1,000).")
    console.print(
        "Files every post"
        + (f" and tags each account's top {keep} by {RANK_NAMES[config.rank_by]} top{keep}." if keep else ".")
    )
    if dry_run:
        console.print("Dry run: nothing scraped.")
        return
    if in_console:
        _console_inputs(settings, plan.runs)
        return

    token = load_token(settings.root)
    if not token:
        console.print(
            Text(
                f"✗ No Apify token. Copy it from console.apify.com → Settings → API & Integrations, then add a line "
                f"to the .env file in the project folder:\n    {TOKEN_NAME}=apify_api_...\n"
                ".env is in .gitignore, so it never gets committed.",
                style="red",
            )
        )
        raise typer.Exit(code=1)

    client = ApifyClient(token)
    saved: list[Path] = []
    for run in plan.runs:
        names = ", ".join(f"@{account.handle}" for account in run.accounts)
        console.print(f"Scraping {names}...")
        try:
            finished, items = client.run(
                config.actor,
                run.input(config.actor),
                on_wait=lambda r: console.print(Text(f"  still {r.get('status', '').lower()}...", style="dim")),
                # a guard, not a budget: the run stops at its post limit long before this
                max_charge_usd=run.max_posts * config.price_per_1000 / 1000 * 1.25 + 0.01,
            )
        except ApifyError as exc:
            console.print(Text(f"✗ {exc}", style="red"))
            if saved:
                console.print("Earlier runs were saved; filing them.")
                break
            raise typer.Exit(code=1) from exc
        label = run.accounts[0].handle if len(run.accounts) == 1 else f"{len(run.accounts)} accounts"
        meta = {"actor": config.actor, "input": run.input(config.actor), "run_id": finished.get("id"), "usage_usd": finished.get("usageTotalUsd")}
        path = save_scrape(settings, items, meta, label)
        saved.append(path)
        spent = finished.get("usageTotalUsd")
        console.print(
            f"  {len(items)} item(s) saved to {escape(settings.relative(path))}" + (f" (Apify's bill so far: ${spent:.4f})" if isinstance(spent, (int, float)) else "")
        )
        if not items:
            message = finished.get("statusMessage") or "no message"
            console.print(Text(f"! No posts came back. Apify's message: {message}", style="yellow"))
        cap = FREE_PLAN_CAPS.get(config.actor)
        if cap is not None and len(items) == cap and run.max_items > cap:
            console.print(
                Text(
                    f"! Only {cap} posts: on Apify's free plan this actor stops every run at {cap}, in the console too. "
                    f"Use the default actor (x_scraper.actor in config.yaml) or a paid Apify plan.",
                    style="yellow",
                )
            )
            break
    if saved:
        _x_import(settings, scrape_files(settings), kind, dry_run=False, details=False, top=top)


def _console_inputs(settings: Settings, runs: list) -> None:
    """Write each run's input as JSON to paste into the actor's Input tab (JSON view)."""
    folder = settings.paths.x_scrapes / "console"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("input_*.json"):
        old.unlink()  # generated: replaced every time
    actor = settings.x_scraper.actor
    # The console only takes the actor's id in its links, so send the owner to the Store page, whose button opens it.
    console.print(f"\nOpen https://apify.com/{actor} and press \"Try for free\" (or \"Start\"): it opens the actor in your Apify console.")
    for number, run in enumerate(runs, start=1):
        path = folder / f"input_{number:02d}.json"
        path.write_text(json.dumps(run.input(actor), indent=2) + "\n", encoding="utf-8")
        names = ", ".join(f"@{account.handle}" for account in run.accounts)
        console.print(f"Run {number} ({names}): paste {escape(settings.relative(path))} into Input → JSON, then Start.")
    console.print("When a run finishes, copy its link from the browser and run: main.py x fetch <link> [<link> ...]")


@x_app.command("fetch")
def x_fetch(
    ctx: typer.Context,
    runs: Annotated[list[str], typer.Argument(help="Apify run links (or run ids) from the console.")],
    kind: Annotated[str | None, typer.Option("--as", help=_KIND_HELP, show_default=False)] = None,
    top: Annotated[int | None, typer.Option("--top", min=0, help=_TOP_HELP, show_default=False)] = None,
) -> None:
    """Fetch finished Apify runs (started in the console), save them, and file the posts."""
    settings: Settings = ctx.obj
    token = load_token(settings.root)
    if not token:
        console.print(Text(f"✗ No Apify token: put {TOKEN_NAME}=apify_api_... in .env.", style="red"))
        raise typer.Exit(code=1)
    client = ApifyClient(token)
    saved: list[Path] = []
    for text in runs:
        run_id = run_id_from(text)
        if run_id is None:
            console.print(Text(f"✗ not a run link or id: {text}", style="red"))
            raise typer.Exit(code=2)
        try:
            run = client.get_run(run_id)
            if run.get("status") != "SUCCEEDED":
                console.print(Text(f"✗ run {run_id} is {run.get('status')}: {run.get('statusMessage') or ''}", style="red"))
                continue
            items = client.items(run["defaultDatasetId"])
        except ApifyError as exc:
            console.print(Text(f"✗ {exc}", style="red"))
            raise typer.Exit(code=1) from exc
        meta = {
            "actor": settings.x_scraper.actor,
            "input": client.run_input(run),
            "run_id": run_id,
            "origin": "console",
            "usage_usd": run.get("usageTotalUsd"),
        }
        path = save_scrape(settings, items, meta, f"run {run_id}")
        saved.append(path)
        console.print(f"Run {run_id}: {len(items)} item(s) saved to {escape(settings.relative(path))}")
    if not saved:
        raise typer.Exit(code=1)
    _x_import(settings, scrape_files(settings), kind, dry_run=False, details=False, top=top)


@x_app.command("import")
def x_import(
    ctx: typer.Context,
    files: Annotated[
        list[Path] | None,
        typer.Argument(help="Scrape files (.json, .jsonl, .csv). Default: everything in research/_scrapes/.", show_default=False),
    ] = None,
    kind: Annotated[str | None, typer.Option("--as", help=_KIND_HELP, show_default=False)] = None,
    top: Annotated[int | None, typer.Option("--top", min=0, help=_TOP_HELP, show_default=False)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would change; write nothing.")] = False,
    details: Annotated[bool, typer.Option("--details", help="List every file added or updated.")] = False,
) -> None:
    """File scraped X posts: new ones get a file, filed ones new numbers, each account's top N a tag."""
    settings: Settings = ctx.obj
    if kind is not None and kind not in KINDS:
        console.print(Text(f"✗ --as is competitor or creator, not {kind!r}", style="red"))
        raise typer.Exit(code=2)
    paths = files or scrape_files(settings)
    missing = [path for path in paths if not path.is_file()]
    for path in missing:
        console.print(Text(f"✗ not found: {path}", style="red"))
    if not paths or missing:
        if not paths:
            console.print(f"No scrapes in {settings.relative(settings.paths.x_scrapes)}/. Run `main.py x scrape` first.")
        raise typer.Exit(code=1)
    _x_import(settings, paths, kind, dry_run, details, top)


@x_app.command("digest")
def x_digest(
    ctx: typer.Context,
    handles: Annotated[
        list[str] | None,
        typer.Argument(help="X handles. Default: the accounts in config.yaml (x_scraper).", show_default=False),
    ] = None,
    top_only: Annotated[bool, typer.Option("--top-only", help="Only the posts tagged top<N> (the virality study).")] = False,
    per_part: Annotated[int, typer.Option("--per-part", min=10, help="Posts per digest file.")] = 250,
    min_chars: Annotated[int, typer.Option("--min-chars", min=0, help="Leave out posts shorter than this.")] = 0,
) -> None:
    """Write each account's posts, most viewed first, into a few files to read (research/_scrapes/digests/)."""
    settings: Settings = ctx.obj
    accounts = _x_accounts(settings, handles, None)
    total = 0
    for account in accounts:
        digest = write_digest(settings, account, top_only, per_part, min_chars)
        total += digest.tokens
        extra = ", ".join(
            part
            for part in (
                f"{digest.repeats} repeat(s) shown once" if digest.repeats else "",
                f"{digest.too_short} under {min_chars} characters left out" if digest.too_short else "",
            )
            if part
        )
        console.print(
            Text(
                f"@{account.handle}: {digest.shown} of {digest.posts} posts in {len(digest.parts)} part(s), "
                f"about {digest.tokens:,} tokens" + (f" ({extra})" if extra else "")
            )
        )
        for path in digest.parts:
            console.print(Text(f"  {settings.relative(path)}", style="dim"))
    console.print(f"About {total:,} tokens to read everything.")


@x_app.command("label")
def x_label(
    ctx: typer.Context,
    csv_file: Annotated[Path, typer.Argument(help="A CSV: file, then any of frame, pillar, post_type, hook_type, tone, topic, tags.")],
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Check the CSV; write nothing.")] = False,
) -> None:
    """Write labels from a CSV into competitors' and creators' post files (front matter only)."""
    settings: Settings = ctx.obj
    if not csv_file.is_file():
        console.print(Text(f"✗ not found: {csv_file}", style="red"))
        raise typer.Exit(code=1)
    result = apply_labels(settings, csv_file, dry_run)
    for problem in result.problems:
        console.print(Text(f"✗ {problem}", style="red"))
    if result.problems:
        console.print(f"\n[red]✗[/red] Nothing written: fix {len(result.problems)} row(s) first.")
        raise typer.Exit(code=1)
    verb = "would change" if dry_run else "labeled"
    console.print(f"[green]✓[/green] {len(result.changed)} file(s) {verb}, {result.unchanged} already had these labels.")


def _x_accounts(settings: Settings, handles: list[str] | None, kind: str | None) -> list[Account]:
    if kind is not None and kind not in KINDS:
        console.print(Text(f"✗ --as is competitor or creator, not {kind!r}", style="red"))
        raise typer.Exit(code=2)
    if not handles:
        accounts = watchlist(settings)
        if not accounts:
            console.print("No accounts to scrape: add handles to x_scraper in config.yaml, or name them here.")
            raise typer.Exit(code=1)
        return accounts
    accounts, unknown = resolve_accounts(settings, handles, kind)
    if unknown:
        console.print(
            Text(
                f"✗ Not in config.yaml and no folder yet: {', '.join('@' + h for h in unknown)}. "
                "Add --as competitor or --as creator, or list them in config.yaml (x_scraper).",
                style="red",
            )
        )
        raise typer.Exit(code=2)
    return accounts


def _x_import(
    settings: Settings, paths: list[Path], kind: str | None, dry_run: bool, details: bool, top: int | None = None
) -> None:
    try:
        plan = plan_x_import(settings, paths, kind=kind, top=top)
    except ScrapeError as exc:
        console.print(Text(f"✗ {exc}", style="red"))
        raise typer.Exit(code=1) from exc
    _print_x_plan(settings, plan, details)
    if dry_run:
        console.print("\nDry run: nothing written.")
        return
    result = apply_x_import(plan)
    console.print(f"\n[green]✓[/green] {result.created} post(s) filed, {result.updated} updated.")
    if result.created or result.updated:
        folders = sorted({settings.relative(account.folder) for account in plan.accounts.values()})
        console.print(
            "Next: label and learn from the standouts (feed skill, 4e), e.g. "
            + escape(f"main.py stats {folders[0]} --top 10")
        )


def _print_x_plan(settings: Settings, plan: XImportPlan, details: bool) -> None:
    console.print(
        f"\nRead {len(plan.files)} file(s): {plan.posts_read} post(s)"
        + (f", {plan.not_posts} item(s) that weren't posts" if plan.not_posts else "")
        + "."
    )
    if plan.left_out:
        console.print("Left out: " + ", ".join(f"{count} {kind}" for kind, count in sorted(plan.left_out.items())))
    measure = RANK_NAMES[plan.rank_by]
    if plan.top:
        console.print(f"Tagging each account's top {plan.top} by {measure} top{plan.top}.")
    for key, account in sorted(plan.accounts.items()):
        new, updated = plan.counts(account)
        followers = plan.followers.get(key)
        tagged = plan.tagged.get(key, 0)
        cutoff = plan.cutoffs.get(key)
        scraped, median = plan.pools.get(key, (0, None))
        console.print(
            Text(
                f"@{account.handle} → {settings.relative(account.folder)}/: {new} new, {updated} updated"
                + (f", {tagged} tagged top{plan.top}" if plan.top else "")
                + (f" ({cutoff:,}+ {measure})" if cutoff is not None else "")
                + (f" · median of all {scraped:,} scraped: {median:,g} views" if median is not None else "")
                + (f" · {followers:,} followers" if followers is not None else "")
            )
        )
    if plan.unchanged:
        console.print(f"Already filed with the same numbers: {plan.unchanged}")
    if plan.not_listed:
        listed = ", ".join(f"@{handle} ({count})" for handle, count in sorted(plan.not_listed.items()))
        console.print(Text(f"! Nowhere to file (add --as competitor or --as creator): {listed}", style="yellow"))
    if details:
        for new in plan.new_files:
            console.print(Text(f"  + {settings.relative(new.path)}", style="dim"))
        for update in plan.updates:
            changed = ", ".join(
                "link added" if key == "url" else f"{key} {old if old is not None else '-'} → {value}"
                for key, (old, value) in update.changes.items()
            )
            console.print(Text(f"  ~ {settings.relative(update.post.path)} (matched by {update.by}): {changed}", style="dim"))
    for warning in plan.warnings:
        console.print(Text(f"! {warning}", style="yellow"))


@leads_app.command("scrape")
def leads_scrape(
    ctx: typer.Context,
    keywords: Annotated[
        list[str] | None,
        typer.Argument(help="Words to search the Ad Library for. Default: meta_ads.keywords in config.yaml.", show_default=False),
    ] = None,
    country: Annotated[str | None, typer.Option("--country", help="Two letters (US, AU, GB) or ALL. Default: meta_ads.country.", show_default=False)] = None,
    max_ads: Annotated[int | None, typer.Option("--max", min=1, max=10000, help="Ads per keyword. Default: max_ads_per_keyword.", show_default=False)] = None,
    min_ads: Annotated[int | None, typer.Option("--min-ads", min=1, help=_MIN_ADS_HELP, show_default=False)] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the searches, the most it could cost and the input; run nothing.")] = False,
    no_sites: Annotated[bool, typer.Option("--no-sites", help="Don't read the brands' homepages.")] = False,
) -> None:
    """Find brands running lots of Meta ads (Apify, your token in .env) and add them to leads/meta_ads.csv."""
    settings: Settings = ctx.obj
    config = settings.meta_ads
    words = [" ".join(word.split()) for word in (keywords or config.keywords) if word.strip()]
    if not words:
        console.print(Text("✗ No keywords: give some, or list them in config.yaml (meta_ads.keywords).", style="red"))
        raise typer.Exit(code=2)
    place = (country or config.country).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}|ALL", place):
        console.print(Text(f"✗ --country takes two letters (US, AU, GB) or ALL, not {country!r}", style="red"))
        raise typer.Exit(code=2)
    per_keyword = max_ads or config.max_ads_per_keyword
    run_input = scrape_input(words, place, per_keyword)
    cost = most_cost(config, len(words), per_keyword)
    minimum = min_ads or config.min_active_ads
    console.print(f"Actor: {config.actor}  ·  active ads in {place}  ·  up to {per_keyword} per keyword")
    console.print("Keywords: " + ", ".join(words))
    console.print(
        f"Up to {len(words) * per_keyword} ads: at most about ${cost:.2f} "
        f"(${config.price_per_1000:g} per 1,000 ads with page totals and Instagram, plus ${config.start_fee:g} a run)."
    )
    console.print(f"Keeps advertisers with {minimum}+ active ads in {place}" + (" that look like online stores." if config.stores_only else "."))
    if dry_run:
        console.print(f"\nThe input, for the Apify console (https://apify.com/{config.actor}, Input → JSON):")
        console.print(Text(json.dumps(run_input, indent=2)))
        console.print("Dry run: nothing scraped.")
        return

    client = _apify_client(settings)
    try:
        started = client.start(config.actor, run_input, max_charge_usd=cost * 1.25 + 0.01)
    except ApifyError as exc:
        console.print(Text(f"✗ {exc}", style="red"))
        raise typer.Exit(code=1) from exc
    run_id = started["id"]
    console.print(f"Scraping... (run {run_id}; if this window closes, `main.py leads fetch {run_id}` picks it up)")
    try:
        finished = client.wait(
            run_id,
            max_seconds=3600,
            on_wait=lambda r: console.print(Text(f"  still {r.get('status', '').lower()}...", style="dim")),
        )
    except ApifyError as exc:
        console.print(Text(f"✗ {exc}\nWhen it finishes: main.py leads fetch {run_id}", style="red"))
        raise typer.Exit(code=1) from exc
    _save_leads_run(settings, client, finished, run_input, origin="api")
    _leads_import(settings, meta_ads_scrapes(settings), min_ads, not no_sites, dry_run=False)


@leads_app.command("fetch")
def leads_fetch(
    ctx: typer.Context,
    runs: Annotated[list[str], typer.Argument(help="Apify run links (or run ids), e.g. from the console.")],
    min_ads: Annotated[int | None, typer.Option("--min-ads", min=1, help=_MIN_ADS_HELP, show_default=False)] = None,
    no_sites: Annotated[bool, typer.Option("--no-sites", help="Don't read the brands' homepages.")] = False,
) -> None:
    """Fetch finished Ad Library runs (started in the console, or a scrape whose window closed) and add the brands."""
    settings: Settings = ctx.obj
    client = _apify_client(settings)
    saved = 0
    for text in runs:
        run_id = run_id_from(text)
        if run_id is None:
            console.print(Text(f"✗ not a run link or id: {text}", style="red"))
            raise typer.Exit(code=2)
        try:
            run = client.get_run(run_id)
        except ApifyError as exc:
            console.print(Text(f"✗ {exc}", style="red"))
            raise typer.Exit(code=1) from exc
        if run.get("status") not in TERMINAL:
            console.print(Text(f"! run {run_id} is still {str(run.get('status')).lower()}: fetch it when it's done.", style="yellow"))
            continue
        saved += _save_leads_run(settings, client, run, client.run_input(run), origin="console")
    if not saved:
        raise typer.Exit(code=1)
    _leads_import(settings, meta_ads_scrapes(settings), min_ads, not no_sites, dry_run=False)


@leads_app.command("import")
def leads_import(
    ctx: typer.Context,
    files: Annotated[
        list[Path] | None,
        typer.Argument(help="Saved scrapes (.json). Default: everything in leads/_scrapes/.", show_default=False),
    ] = None,
    min_ads: Annotated[int | None, typer.Option("--min-ads", min=1, help=_MIN_ADS_HELP, show_default=False)] = None,
    no_sites: Annotated[bool, typer.Option("--no-sites", help="Don't read the brands' homepages.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would change; write nothing and read no sites.")] = False,
) -> None:
    """Add the brands from saved Ad Library scrapes to leads/meta_ads.csv again (e.g. after changing the settings)."""
    settings: Settings = ctx.obj
    paths = files or meta_ads_scrapes(settings)
    missing = [path for path in paths if not path.is_file()]
    for path in missing:
        console.print(Text(f"✗ not found: {path}", style="red"))
    if not paths or missing:
        if not paths:
            console.print(f"No scrapes in {settings.relative(meta_ads_folder(settings))}/. Run `main.py leads scrape` first.")
        raise typer.Exit(code=1)
    _leads_import(settings, paths, min_ads, not no_sites, dry_run)


def _apify_client(settings: Settings) -> ApifyClient:
    token = load_token(settings.root)
    if not token:
        console.print(
            Text(
                f"✗ No Apify token. Copy it from console.apify.com → Settings → API & Integrations, then add a line "
                f"to the .env file in the project folder:\n    {TOKEN_NAME}=apify_api_...",
                style="red",
            )
        )
        raise typer.Exit(code=1)
    return ApifyClient(token)


def _save_leads_run(settings: Settings, client: ApifyClient, run: dict, run_input: dict | None, origin: str) -> int:
    """Save a finished run's ads (paid for, even when the run stopped early). 1 if saved, else 0."""
    run_id = run.get("id", "")
    status = run.get("status")
    try:
        items = client.items(run["defaultDatasetId"]) if run.get("defaultDatasetId") else []
    except ApifyError as exc:
        console.print(Text(f"✗ run {run_id}: {exc}", style="red"))
        return 0
    if status != "SUCCEEDED":
        console.print(Text(f"! run {run_id} ended {status}: {run.get('statusMessage') or 'no message'}. Keeping the {len(items)} ad(s) it found.", style="yellow"))
    if not items:
        return 0
    meta = {"actor": settings.meta_ads.actor, "input": run_input, "run_id": run_id, "origin": origin, "status": status, "usage_usd": run.get("usageTotalUsd")}
    words = (run_input or {}).get("searchTerms") or []
    label = words[0] if len(words) == 1 else f"{len(words)} keywords" if words else f"run {run_id}"
    path = save_scrape(settings, items, meta, label, folder=meta_ads_folder(settings))
    spent = run.get("usageTotalUsd")
    console.print(
        f"{len(items)} ad(s) saved to {escape(settings.relative(path))}"
        + (f" (Apify's bill so far: ${spent:.4f})" if isinstance(spent, (int, float)) else "")
    )
    return 1


def _leads_import(settings: Settings, paths: list[Path], min_ads: int | None, read_homepages: bool, dry_run: bool) -> None:
    try:
        report = import_leads(settings, paths, min_ads, read_homepages, dry_run)
    except (ValueError, json.JSONDecodeError) as exc:
        console.print(Text(f"✗ couldn't read a scrape: {exc}", style="red"))
        raise typer.Exit(code=1) from exc
    except PermissionError as exc:
        console.print(Text(f"✗ couldn't write {settings.relative(settings.paths.leads / CSV_NAME)}: close it in Excel, then run `main.py leads import`.", style="red"))
        raise typer.Exit(code=1) from exc
    minimum = min_ads or settings.meta_ads.min_active_ads
    console.print(f"\n{report.advertisers} advertiser(s) in {len(paths)} scrape(s):")
    console.print(f"  {len(report.kept)} kept: {minimum}+ active ads" + (" and an online store" if settings.meta_ads.stores_only else ""))
    console.print(f"  {report.below} under {minimum} active ads")
    if report.too_big:
        console.print(f"  {report.too_big} over {settings.meta_ads.max_instagram_followers:,} Instagram followers (max_instagram_followers)")
    if report.not_stores:
        console.print(f"  {report.not_stores} with no sign of an online store")
    if report.same_brand:
        console.print(f"  {report.same_brand} page(s) running ads for a brand that has its own row (or was cut as too big)")
    if report.no_count:
        console.print(f"  {report.no_count} without a count of active ads (the scrape had no page totals)")
    if report.sites_read or report.sites_failed:
        console.print(f"Homepages read: {report.sites_read}" + (f" ({report.sites_failed} couldn't be read; tried again next time)" if report.sites_failed else ""))
    target = settings.relative(report.csv_path) if report.csv_path else "leads/meta_ads.csv"
    verb = "Would add" if dry_run else "Added"
    console.print(f"{verb} {report.added} new brand(s) to {target}, updated {report.updated}. Your status and notes columns are never touched.")
    if report.kept:
        table = Table(show_header=True, header_style="bold")
        for column in ("brand", "active ads", "instagram", "followers", "store", "email/SMS tools"):
            table.add_column(column)
        for row in report.kept[:15]:
            handle = row["instagram"].rsplit("/", 1)[-1] if row["instagram"] else ""
            followers = f"{int(row['ig_followers']):,}" if row["ig_followers"] else ""
            table.add_row(escape(row["brand"]), row["active_ads"], escape(handle), followers, row["store"], escape(row["email_tools"]))
        console.print(table)
        if len(report.kept) > 15:
            console.print(f"...and {len(report.kept) - 15} more in {target}.")


@app.command()
def stats(
    ctx: typer.Context,
    folder: Annotated[
        Path | None,
        typer.Argument(help="A folder of post files. Default: your posts (brain/my_content).", show_default=False),
    ] = None,
    by: Annotated[
        str | None,
        typer.Option(
            "--by",
            help="Group by a front matter key (frame, funnel, pillar, post_type, hook_type, format, tone, origin, tags) "
            "or by hour, weekday, month or year.",
        ),
    ] = None,
    top: Annotated[int, typer.Option("--top", help="List the N posts with the most of --metric.")] = 0,
    metric: Annotated[str, typer.Option("--metric", help="For --top: " + ", ".join(STAT_METRICS) + ".")] = "impressions",
) -> None:
    """Usual numbers from stored posts: medians, tier lines, groups and standouts."""
    settings: Settings = ctx.obj
    if metric not in STAT_METRICS:
        console.print(Text(f"✗ unknown metric {metric!r}; use one of: {', '.join(STAT_METRICS)}", style="red"))
        raise typer.Exit(code=2)
    base = folder or posts_folder(settings)
    posts = load_posts(base)
    if not posts:
        console.print(f"No posts with numbers in {escape(settings.relative(base))}.")
        raise typer.Exit(code=1)
    usual = medians(posts)
    console.print(f"{escape(settings.relative(base))}: {len(posts)} post(s) with numbers")
    console.print("Median: " + " · ".join(f"{_number(value)} {name.replace('_', ' ')}" for name, value in usual.items()))
    console.print(
        "Per 1,000 views: " + " · ".join(f"{_rate(value)} {name.replace('_', ' ')}" for name, value in rates(posts).items())
    )
    views = usual["impressions"] or 0
    console.print(f"Tier lines: top = {2 * views:g}+ views (2x the median), under = below {views / 2:g} (half)")

    if by:
        table = Table(show_edge=False, pad_edge=False)
        table.add_column(by)
        table.add_column("posts", justify="right")
        table.add_column("views", justify="right")
        table.add_column("likes", justify="right")
        for name in RATE_METRICS:
            table.add_column(f"{name.replace('_', ' ')}/1k", justify="right")
        for group in breakdown(posts, by, settings.project.tz):
            table.add_row(
                escape(group.value),
                str(len(group.posts)),
                _number(group.medians["impressions"]),
                _number(group.medians["likes"]),
                *(_rate(group.rates[m]) for m in RATE_METRICS),
            )
        note = " (a post with several tags counts in each)" if by == "tags" else ""
        console.print(f"\nBy {by}{note}: median views and likes, then totals per 1,000 views:")
        console.print(table)
    if top:
        table = Table(show_edge=False, pad_edge=False)
        for name in ("post", metric, *(m for m in ("impressions", "bookmarks", "new_follows") if m != metric)):
            table.add_column(name.replace("_", " "), justify="left" if name == "post" else "right")
        for post in top_posts(posts, metric, top):
            others = (m for m in ("impressions", "bookmarks", "new_follows") if m != metric)
            table.add_row(escape(settings.relative(post.path)), _number(post.value(metric)), *(_number(post.value(m)) for m in others))
        console.print(f"\nTop {top} by {metric.replace('_', ' ')}:")
        console.print(table)


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:g}"


def _rate(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _print_draft_check(settings: Settings, draft: DraftCheck) -> None:
    if draft.errors:
        icon, style = "✗", "red"
    elif draft.warnings:
        icon, style = "!", "yellow"
    else:
        icon, style = "✓", "green"
    lengths = [x_length(post) for post in draft.posts]
    shape = f"thread of {len(draft.posts)}" if len(draft.posts) > 1 else (draft.format or "post")
    size = f"longest {max(lengths)} chars" if lengths else "empty"
    console.print(Text.assemble((f"{icon} ", style), (settings.relative(draft.path), "bold"), f"  ({shape}, {size})"))
    for issue in draft.issues:
        colour = "red" if issue.level is Level.ERROR else "yellow"
        console.print(Text(f"    {issue.level.value}: {issue.message}", style=colour))


def _print_checks(checks: list[Check]) -> None:
    section = None
    for check in checks:
        if check.section != section:
            section = check.section
            console.print(Text(f"\n{section}", style="bold"))
        icon, style = _ICONS[check.status]
        console.print(Text.assemble((f"  {icon} ", style), (f"{check.name}: ", "bold"), check.detail))
        if check.hint:
            console.print(Text(f"      → {check.hint}", style="dim"))


def _print_sources(settings: Settings, sources: list[SourceInventory]) -> None:
    table = Table(title="\nContent", title_justify="left", title_style="bold", header_style="bold")
    table.add_column("Source")
    table.add_column("Folder")
    table.add_column("Counts as")
    table.add_column("Files", justify="right")
    for item in sources:
        if item.voice_eligible:
            counts_as = Text("your voice", style="green")
        elif item.ownership is Ownership.OWN:
            counts_as = Text("yours, not voice", style="cyan")
        else:
            counts_as = Text("someone else's", style="magenta")
        files = str(item.stats.supported_total)
        if item.stats.unsupported_total:
            files += f" (+{item.stats.unsupported_total} skipped)"
        table.add_row(item.name, settings.relative(item.path), counts_as, files)
    console.print(table)


def _print_summary(report: DoctorReport) -> None:
    failures, warnings = report.count(Status.FAIL), report.count(Status.WARN)
    console.print()
    if failures:
        extra = f", {warnings} warning(s)" if warnings else ""
        console.print(f"[red]✗ {failures} problem(s) to fix{extra}[/red]")
    elif warnings:
        console.print(f"[yellow]! Ready, with {warnings} warning(s)[/yellow]")
    else:
        console.print("[green]✓ All good[/green]")
