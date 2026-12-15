from enum import StrEnum
from typing import Annotated

import typer

# Command bodies import their modules: geopandas and friends add ~100 MiB to every nowcast process.
app = typer.Typer(help="Reference tables built once.")


@app.command()
def bmkg_candidates(
    limit: Annotated[int | None, typer.Option(min=0, help="Maximum kecamatan to process.")] = None,
    max_tries: Annotated[int, typer.Option(min=1, help="Villages to try per kecamatan.")] = 3,
) -> None:
    from nowcast.registry.bmkg_points import sweep

    sweep(limit, max_tries)


@app.command()
def bmkg_picks() -> None:
    """Pick a BMKG forecast point for each admin area."""
    from nowcast.registry.bmkg_points import build_picks

    build_picks()


@app.command()
def check(
    wilayah: Annotated[bool, typer.Option(help="Verify alias codes on wilayah.id.")] = False,
) -> None:
    """Validate the registry tables."""
    from nowcast.registry.check import run as run_checks

    if not run_checks(wilayah):
        raise typer.Exit(1)


@app.command()
def boundaries(
    force: Annotated[bool, typer.Option(help="Replace the existing download.")] = False,
) -> None:
    """Download the full-resolution boundaries."""
    from nowcast.registry.boundaries import download

    download(force)


@app.command()
def dim_area() -> None:
    """Build the area dimension from the full-resolution boundaries."""
    from nowcast.registry.dim_area import build

    build()


@app.command()
def mergir_grid() -> None:
    """Fetch and verify the MERGIR grid coordinates."""
    from nowcast.registry.grids import fetch_mergir_grid

    fetch_mergir_grid()


class MembershipGrid(StrEnum):
    imerg = "imerg"
    mergir = "mergir"
    all = "all"


@app.command()
def membership(grid: Annotated[MembershipGrid, typer.Option()]) -> None:
    """Build area-weighted grid membership for admin areas."""
    from nowcast.registry.membership import build as build_membership

    build_membership(grid.value)


@app.command()
def neighbours() -> None:
    """Build border and nearest-neighbour links for admin areas."""
    from nowcast.registry.neighbours import build as build_neighbours

    build_neighbours()
