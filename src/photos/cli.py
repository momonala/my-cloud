"""`mycloud photos`: back up the iCloud photo library to the drive at PHOTOS_DIR, verify it, and prune it."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC
from datetime import datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from src.core.env import PHOTOS_DIR
from src.photos import library
from src.photos import prune as pruning
from src.photos.backup import MAX_FRUITLESS_REFRESHES
from src.photos.backup import BackupIndex
from src.photos.backup import MetadataPullFailed
from src.photos.backup import Survey
from src.photos.backup import SyncPlan
from src.photos.backup import apply_plan
from src.photos.backup import eligible
from src.photos.backup import survey
from src.photos.drive import damage
from src.photos.icloud_source import authenticate
from src.photos.library import Mark
from src.photos.models import PhotoMetadata

app = typer.Typer(help="Back up the iCloud photo library to an external drive.", no_args_is_help=True)
console = Console()

_UNIT_STEP = 1000.0

_MARK_LABELS = {
    Mark.ICLOUD: "iCloud only, the drive keeps its copy",
    Mark.DRIVE: "the drive only, iCloud keeps its copy",
    Mark.EVERYWHERE: "iCloud and the drive, the last copy",
}

_NOTHING_TO_DO = "\n[green]Nothing to do -- the drive already matches iCloud.[/green]"


@app.callback()
def _show_progress() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")


def format_bytes(num_bytes: float) -> str:
    """Render a byte count in decimal units, matching how Apple reports storage."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < _UNIT_STEP:
            return f"{size:.1f} {unit}"
        size /= _UNIT_STEP
    return f"{size:.1f} TB"


def _drive() -> Path:
    """The mounted backup drive.

    Raises:
        typer.Exit: If PHOTOS_DIR is unset or not a directory.
    """
    if PHOTOS_DIR is None:
        typer.echo("Set PHOTOS_DIR in .env to the backup drive's directory.", err=True)
        raise typer.Exit(1)
    if not PHOTOS_DIR.is_dir():
        typer.echo(f"{PHOTOS_DIR} is not a directory -- is the drive mounted?", err=True)
        raise typer.Exit(1)
    return PHOTOS_DIR


def _metadata_age(conn: sqlite3.Connection) -> str:
    """How stale the library's view of iCloud is, in words."""
    pulled = library.pulled_at(conn)
    if pulled is None:
        return "iCloud has never been pulled"
    age = datetime.now(UTC) - pulled
    hours = age.total_seconds() / 3600
    return f"the metadata is {hours:.0f}h old" if hours < 48 else f"the metadata is {age.days} days old"


def _survey(conn: sqlite3.Connection, directory: Path) -> Survey:
    """Look at iCloud and the drive, reporting what the pull found."""
    try:
        found = survey(conn, directory, api=authenticate())
    except MetadataPullFailed as incomplete:
        typer.echo(
            f"{incomplete.result.failed_pages} metadata pages failed after retries, so nothing was "
            "downloaded. Re-run to try again.",
            err=True,
        )
        raise typer.Exit(1) from incomplete
    console.print(f"Pulled metadata for {found.pulled.written:,} iCloud items.")
    to_back_up = len(found.index.recorded) + len(found.index.missing)
    console.print(f"iCloud assets to back up: {to_back_up:,}   files on drive: {found.files_on_drive:,}\n")
    return found


def _print_plan(plan: SyncPlan, index: BackupIndex, directory: Path) -> None:
    summary = Table(title=f"Sync plan for {directory}")
    summary.add_column("Operation")
    summary.add_column("Files", justify="right")
    summary.add_column("Size", justify="right")
    summary.add_row("already backed up", f"{len(index.recorded):,}", "-")
    if plan.downloads:
        live = sum(1 for download in plan.downloads if download.live_destination)
        label = "download" + (f" ({live:,} with a Live Photo clip)" if live else "")
        summary.add_row(label, f"{len(plan.downloads):,}", format_bytes(plan.download_bytes))
    console.print(summary)

    if index.stray:
        console.print(
            f"\n[yellow]{len(index.stray):,} file(s) here belong to no library record. This "
            "directory should hold only what a sync put in it:[/yellow]"
        )
        for path in index.stray[:20]:
            console.print(f"  {path.relative_to(directory)}")


@app.command("plan")
def plan_command() -> None:
    """Report what a download would fetch, without fetching anything."""
    directory = _drive()
    with library.library(directory) as conn:
        found = _survey(conn, directory)
        _print_plan(found.plan, found.index, directory)
        _print_icloud_comparison(conn, found.in_icloud, library.backed_up(conn))
        if found.plan.is_empty:
            console.print(_NOTHING_TO_DO)


@app.command("download")
def download_command() -> None:
    """Download every asset the drive is missing.

    Exits non-zero if the metadata pull was incomplete or any download failed.
    """
    directory = _drive()
    with library.library(directory) as conn:
        found = _survey(conn, directory)
        _print_plan(found.plan, found.index, directory)
        if found.plan.is_empty:
            console.print(_NOTHING_TO_DO)
            return

        outcome = apply_plan(found.plan, directory, conn, api=found.api)
        for filename in outcome.unfetched:
            console.print(f"  [yellow]! {filename}: not found in any album[/yellow]")
        if outcome.aborted:
            console.print(
                f"\n[red]Gave up: {MAX_FRUITLESS_REFRESHES} fresh sessions in a row downloaded "
                f"nothing, with {outcome.remaining:,} to go. What did land is recorded; re-run to "
                "continue.[/red]"
            )

        reopened = outcome.sessions_reopened
        refreshed = f", re-opened the session {reopened}x" if reopened else ""
        console.print(
            f"\n[green]Downloaded {outcome.downloaded:,}[/green], failed {outcome.failed:,}{refreshed}."
        )
        if outcome.failed:
            raise typer.Exit(1)


@app.command("verify")
def verify_command() -> None:
    """Hash every file the library records against the drive; refresh the dump only when all pass.

    Exits non-zero only on damage to the backup itself.
    """
    directory = _drive()
    with library.library(directory) as conn:
        backed_up = library.backed_up(conn)
        if not backed_up:
            typer.echo(f"No files recorded in {directory / library.LIBRARY_NAME}.", err=True)
            raise typer.Exit(1)

        problems: list[str] = []
        files = 0
        for asset in sorted(backed_up.values(), key=lambda item: item.files[0].relative_path):
            for item in asset.files:
                files += 1
                if problem := damage(directory, item):
                    problems.append(problem)

        console.print(f"The library records {len(backed_up):,} assets in {files:,} files.")
        if problems:
            console.print(f"[red]{len(problems)} problem(s):[/red]")
            for problem in problems[:40]:
                console.print(f"  {problem}")
        else:
            console.print(f"[green]All {files:,} present and verified byte-for-byte.[/green]")
            written = library.write_dump(conn, directory)
            console.print(f"Wrote {library.DUMP_NAME} ({format_bytes(written)}).")

        _print_icloud_comparison(conn, library.load_assets(conn, in_icloud_only=True), backed_up)
        if problems:
            raise typer.Exit(1)


@app.command("prune")
def prune_command(
    mark: Mark | None = typer.Option(
        None, help="Only carry out one kind of mark. The default does them all."
    ),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation and delete."),
) -> None:
    """Delete what the gallery marked. Prints the plan and stops there unless `--yes` is given.

    Exits non-zero if any deletion failed.
    """
    directory = _drive()
    with library.library(directory) as conn:
        plan = pruning.build_plan(conn, directory, mark=mark)
        _print_prune_plan(plan)
        if plan.is_empty:
            console.print("\n[green]Nothing to delete.[/green]")
            return
        if not yes:
            console.print("\n[yellow]Nothing deleted. Re-run with --yes to carry this out.[/yellow]")
            return

        outcome = pruning.apply_plan(plan, directory, conn, api=authenticate())

    console.print(
        f"\n[green]Deleted {len(outcome.freed_icloud):,} from iCloud[/green] "
        f"({format_bytes(outcome.icloud_bytes)}), removed {len(outcome.freed_drive):,} from the drive "
        f"({format_bytes(outcome.drive_bytes)})."
    )
    for asset_id, reason in outcome.failures:
        console.print(f"  [red]! {asset_id}: {reason}[/red]")
    if outcome.failures:
        console.print(f"[red]{len(outcome.failures):,} failed and are still marked.[/red]")
        raise typer.Exit(1)


def _print_prune_plan(plan: pruning.PrunePlan) -> None:
    """What the prune would delete, and what it will not touch."""
    summary = Table(title="Prune plan")
    summary.add_column("Where the bytes go")
    summary.add_column("Assets", justify="right")
    summary.add_column("Frees in iCloud", justify="right")
    summary.add_column("Frees on the drive", justify="right")
    for mark in Mark:
        count = sum(1 for target in plan.ready if target.mark == mark)
        if not count:
            continue
        icloud = plan.icloud_bytes(mark)
        drive = plan.drive_bytes(mark)
        summary.add_row(
            _MARK_LABELS[mark],
            f"{count:,}",
            format_bytes(icloud) if icloud else "-",
            format_bytes(drive) if drive else "-",
        )
    console.print(summary)

    if plan.blocked:
        console.print(
            f"\n[yellow]{len(plan.blocked):,} marked asset(s) will not be touched. They stay "
            "marked, so fixing the reason and re-running picks them up:[/yellow]"
        )
        for held in plan.blocked[:40]:
            console.print(f"  {held.target.filename}: {held.reason}")


def _print_icloud_comparison(
    conn: sqlite3.Connection, in_icloud: list[PhotoMetadata], backed_up: dict[str, library.BackedUpAsset]
) -> None:
    """Say how the drive's records line up with the library's view of iCloud."""
    backup_only = set(backed_up) - {photo.id for photo in in_icloud}
    unbacked = {photo.id for photo in eligible(in_icloud)} - set(backed_up)

    console.print(f"\nAgainst iCloud, as of the last pull ({_metadata_age(conn)}):")
    console.print(f"  [green]{len(backed_up) - len(backup_only):,}[/green] still in iCloud and backed up")
    if backup_only:
        freed = sum(backed_up[asset_id].total_bytes for asset_id in backup_only)
        console.print(
            f"  [cyan]{len(backup_only):,}[/cyan] backup-only, no longer in iCloud "
            f"({format_bytes(freed)} this drive is the only copy of)"
        )
    if unbacked:
        console.print(f"  [yellow]{len(unbacked):,}[/yellow] iCloud assets not backed up yet -- run download")
