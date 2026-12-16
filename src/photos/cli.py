"""`mycloud photos`: back up the iCloud photo library to the drive at PHOTOS_DIR, and verify it."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

from src.core.env import PHOTOS_DIR
from src.photos import library
from src.photos.backup import MAX_CONSECUTIVE_FAILURES
from src.photos.backup import apply
from src.photos.backup import survey
from src.photos.drive import damage
from src.photos.icloud_source import PageFetchError
from src.photos.icloud_source import authenticate

app = typer.Typer(help="Back up the iCloud photo library to an external drive.", no_args_is_help=True)
console = Console()

_UNIT_STEP = 1000.0


def format_bytes(num_bytes: float) -> str:
    """Render a byte count in decimal units, matching how Apple reports storage."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < _UNIT_STEP:
            return f"{size:.1f} {unit}"
        size /= _UNIT_STEP
    return f"{size:.1f} TB"


def _drive() -> Path:
    if PHOTOS_DIR is None:
        typer.echo("Set PHOTOS_DIR in .env to the backup drive's directory.", err=True)
        raise typer.Exit(1)
    if not PHOTOS_DIR.is_dir():
        typer.echo(f"{PHOTOS_DIR} is not a directory -- is the drive mounted?", err=True)
        raise typer.Exit(1)
    return PHOTOS_DIR


@app.command("download")
def download_command() -> None:
    """Pull iCloud's metadata, then download what the drive is missing. Exits non-zero on any failure."""
    directory = _drive()
    with library.writing(directory) as conn:
        api = authenticate()
        try:
            found = survey(conn, directory, api=api)
        except PageFetchError as error:
            typer.echo(f"The metadata pull failed, so nothing was downloaded: {error}", err=True)
            raise typer.Exit(1) from error

        console.print(
            f"iCloud holds {found.in_icloud:,} assets; {found.backed_up:,} already backed up, "
            f"{len(found.downloads):,} to download ({format_bytes(found.download_bytes)})."
        )
        if found.stray:
            console.print(f"[yellow]{len(found.stray):,} file(s) here belong to no library record:[/yellow]")
            for path in found.stray[:20]:
                console.print(f"  {path.relative_to(directory)}")
        if not found.downloads:
            console.print("[green]Nothing to do -- the drive already matches iCloud.[/green]")
            return

        outcome = apply(found.downloads, directory, conn, api=api)

    console.print(f"\n[green]Downloaded {outcome.downloaded:,}[/green], failed {outcome.failed:,}.")
    if outcome.aborted:
        console.print(
            f"[red]Stopped after {MAX_CONSECUTIVE_FAILURES} failures in a row, with {outcome.remaining:,} "
            "not tried. What landed is recorded; re-run to continue.[/red]"
        )
    if outcome.failed:
        raise typer.Exit(1)


@app.command("verify")
def verify_command() -> None:
    """Hash every file the library records against the drive; refresh the dump only when all pass."""
    directory = _drive()
    if not library.exists(directory):
        typer.echo(f"No library at {directory / library.LIBRARY_NAME}.", err=True)
        raise typer.Exit(1)
    with library.reading(directory) as conn:
        backed_up = library.backed_up(conn)
        if not backed_up:
            typer.echo(f"No files recorded in {directory / library.LIBRARY_NAME}.", err=True)
            raise typer.Exit(1)

        items = sorted(
            (item for files in backed_up.values() for item in files), key=lambda i: i.relative_path
        )
        problems = [problem for item in items if (problem := damage(directory, item))]

        console.print(f"The library records {len(backed_up):,} assets in {len(items):,} files.")
        if problems:
            console.print(f"[red]{len(problems)} problem(s):[/red]")
            for problem in problems[:40]:
                console.print(f"  {problem}")
            raise typer.Exit(1)
        console.print(f"[green]All {len(items):,} present and verified byte-for-byte.[/green]")
        written = library.write_dump(conn, directory)
        console.print(f"Wrote {library.DUMP_NAME} ({format_bytes(written)}).")
