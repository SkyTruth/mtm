"""
Generate annual mining area statistics from a directory of annual footprint files.

Reads the per-year outputs of the annual mine footprint pipeline, e.g.
    1985_activeMining.geojson
    2024_activeMining_PROVISIONAL.tif
and prints the total mined area per year. Optionally draws a bar chart of year
vs. area (provisional years, in red, only when asked for) and writes the
numbers to annual_area_stats.csv beside the chart.

Vector files (.geojson, .shp, .gpkg) are reprojected to EPSG:5072 (CONUS Albers
equal area, the same projection used when the vectors are created) before
measuring. Raster files (.tif) count every non-zero, non-nodata pixel; for
geographic CRSs each pixel's area is computed from its latitude.

Usage (from the mtm/ directory):
    uv run python mtm_utils/generate_stats.py path/to/annual_files
    uv run python mtm_utils/generate_stats.py path/to/annual_files --chart --units acres
    uv run python mtm_utils/generate_stats.py path/to/annual_files --chart out/area.png --csv
    uv run python mtm_utils/generate_stats.py path/to/annual_files --chart --include-provisional
    uv run python mtm_utils/generate_stats.py path/to/annual_files --new-area --csv
    uv run python mtm_utils/generate_stats.py path/to/annual_files --new-area --chart --label-new-area

--new-area adds the area mined each year that wasn't mined in any earlier year
(first detection). It needs every file in the folder to be the same type, and
rasters on the same CRS and resolution.
"""

import re
from pathlib import Path

import click
import geopandas as gpd
import matplotlib

matplotlib.use("Agg")  # write files only; no display needed
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import rasterio
import shapely
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT

EQUAL_AREA_CRS = "EPSG:5072"
EARTH_RADIUS_M = 6371008.8  # mean Earth radius
SQ_M_PER_ACRE = 4046.8564224
SQ_M_PER_SQ_KM = 1e6

UNITS = {
    "km2": ("area_km2", "Area (km²)"),
    "acres": ("area_acres", "Area (acres)"),
}

VECTOR_EXTS = {".geojson", ".json", ".shp", ".gpkg"}
RASTER_EXTS = {".tif", ".tiff"}
YEAR_PATTERN = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")


def year_from_name(path: Path) -> int | None:
    """Pull the first 4-digit year (19xx/20xx) out of a file name."""
    match = YEAR_PATTERN.search(path.stem)
    return int(match.group(0)) if match else None


def read_vector(path: Path) -> gpd.GeoSeries:
    """Read a vector file as valid polygons in the equal-area CRS."""
    gdf = gpd.read_file(path)
    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:4326")  # GeoJSON default
    geoms = gdf.to_crs(EQUAL_AREA_CRS).geometry.make_valid()
    return geoms[~geoms.is_empty].explode(index_parts=False).reset_index(drop=True)


def mask_area_m2(mined: np.ndarray, transform, crs) -> float:
    """Total area of the True pixels in a boolean grid."""
    if not mined.any():
        return 0.0
    if crs is not None and crs.is_geographic:
        # Area of each row of pixels on a sphere:
        # R^2 * dlon * (sin(lat_top) - sin(lat_bottom))
        rows = np.arange(mined.shape[0])
        lat_top = transform.f + rows * transform.e
        lat_bottom = lat_top + transform.e
        row_area = (
            EARTH_RADIUS_M**2
            * np.radians(abs(transform.a))
            * np.abs(np.sin(np.radians(lat_top)) - np.sin(np.radians(lat_bottom)))
        )
        return float((mined.sum(axis=1) * row_area).sum())
    pixel_area = abs(transform.a * transform.e - transform.b * transform.d)
    return float(mined.sum() * pixel_area)


def mined_pixels(band: np.ndarray, nodata) -> np.ndarray:
    """Pixels that are non-zero and not nodata."""
    mined = band != 0
    if nodata is not None and nodata != 0:
        mined &= ~np.isnan(band) if np.isnan(nodata) else band != nodata
    return mined


def by_year(files: list[dict]):
    """Yield the files grouped by year, in year order."""
    for year in sorted({f["year"] for f in files}):
        yield [f for f in sorted(files, key=lambda f: f["file"]) if f["year"] == year]


def vector_areas(files: list[dict], new_area: bool) -> None:
    """
    Set area_m2 (and new_area_m2) on each file dict, reading each file once.

    New area is the part of a year's polygons not covered by any earlier year.
    `previous` holds the footprint of all earlier years as merged, non-overlapping
    shapes, so a polygon's overlap with it is just the sum of pairwise intersections.
    """
    previous = gpd.GeoSeries([], crs=EQUAL_AREA_CRS)
    for group in by_year(files):
        year_geoms = []
        for f in group:
            click.echo(f"  > {f['year']}: {f['file']}")
            geoms = read_vector(f["path"])
            f["area_m2"] = float(geoms.area.sum())
            if not new_area:
                continue
            overlap = 0.0
            if not previous.empty and not geoms.empty:
                cur_idx, prev_idx = previous.sindex.query(geoms, predicate="intersects")
                pairs = shapely.intersection(geoms.values[cur_idx], previous.values[prev_idx])
                overlap = float(shapely.area(pairs).sum())
            f["new_area_m2"] = f["area_m2"] - overlap
            year_geoms.append(geoms)

        if not year_geoms:
            continue
        # Fold this year into `previous`: merge it with only the earlier shapes it
        # touches, and keep the untouched ones as they are.
        current = pd.concat(year_geoms, ignore_index=True)
        touched = np.zeros(len(previous), dtype=bool)
        if not previous.empty:
            touched[np.unique(previous.sindex.query(current, predicate="intersects")[1])] = True
        merged = shapely.disjoint_subset_union_all(
            np.concatenate([previous.values[touched], current.values])
        )
        merged = gpd.GeoSeries([merged], crs=EQUAL_AREA_CRS).explode(index_parts=False)
        previous = pd.concat([previous[~touched], merged], ignore_index=True)


def raster_areas(files: list[dict], new_area: bool) -> None:
    """
    Set area_m2 (and new_area_m2) on each file dict, reading each file once.

    New area counts mined pixels that weren't mined in any earlier year, tracked on
    one common grid covering every raster's extent.
    """
    if new_area:
        with rasterio.open(files[0]["path"]) as src:
            crs = src.crs
            res_x, res_y = src.res
        bounds = []
        for f in files:
            with rasterio.open(f["path"]) as src:
                if src.crs != crs or not np.allclose(src.res, (res_x, res_y)):
                    raise click.ClickException(
                        f"{f['file']} has a different CRS or resolution than {files[0]['file']}; "
                        "--new-area needs rasters on the same grid."
                    )
                bounds.append(src.bounds)
        left = min(b.left for b in bounds)
        top = max(b.top for b in bounds)
        width = int(round((max(b.right for b in bounds) - left) / res_x))
        height = int(round((top - min(b.bottom for b in bounds)) / res_y))
        grid_transform = rasterio.transform.from_origin(left, top, res_x, res_y)
        previous = np.zeros((height, width), dtype=bool)

    for group in by_year(files):
        updates = []
        for f in group:
            click.echo(f"  > {f['year']}: {f['file']}")
            with rasterio.open(f["path"]) as src:
                mined = mined_pixels(src.read(1), src.nodata)
                f["area_m2"] = mask_area_m2(mined, src.transform, src.crs)
                if not new_area:
                    continue

                col = (src.bounds.left - left) / res_x
                row = (top - src.bounds.top) / res_y
                if np.isclose(col, round(col)) and np.isclose(row, round(row)):
                    # Already on the common grid: just slice out its window.
                    r0, c0 = int(round(row)), int(round(col))
                    window = np.s_[r0 : r0 + src.height, c0 : c0 + src.width]
                    transform = src.transform
                else:
                    # Off-grid: resample onto the common grid (slower).
                    with WarpedVRT(
                        src, crs=crs, transform=grid_transform, width=width, height=height,
                        resampling=Resampling.nearest,
                    ) as vrt:
                        mined = mined_pixels(vrt.read(1), vrt.nodata)
                    window = np.s_[:, :]
                    transform = grid_transform

            f["new_area_m2"] = mask_area_m2(mined & ~previous[window], transform, crs)
            updates.append((window, mined))
        for window, mined in updates:
            previous[window] |= mined


def generate_annual_stats(input_dir: Path, new_area: bool = False) -> pd.DataFrame:
    files = []
    for path in sorted(input_dir.iterdir()):
        ext = path.suffix.lower()
        if ext in VECTOR_EXTS:
            kind = "vector"
        elif ext in RASTER_EXTS:
            kind = "raster"
        else:
            continue

        year = year_from_name(path)
        if year is None:
            click.echo(f"  > Skipping {path.name}: no year in file name", err=True)
            continue
        files.append(
            {
                "year": year,
                "file": path.name,
                "path": path,
                "kind": kind,
                "provisional": "PROVISIONAL" in path.stem.upper(),
            }
        )

    if not files:
        raise click.ClickException(f"No year-named raster or vector files found in {input_dir}")

    vectors = [f for f in files if f["kind"] == "vector"]
    rasters = [f for f in files if f["kind"] == "raster"]
    if new_area and vectors and rasters:
        raise click.ClickException(
            "--new-area needs one file type; this folder has both rasters and vectors."
        )
    if vectors:
        vector_areas(vectors, new_area)
    if rasters:
        # Let GDAL decompress each GeoTIFF's tiles on all CPU cores; reading is
        # nearly all of the run time for large rasters.
        with rasterio.Env(GDAL_NUM_THREADS="ALL_CPUS"):
            raster_areas(rasters, new_area)

    columns = ["year", "file", "provisional", "area_m2"] + (["new_area_m2"] if new_area else [])
    df = pd.DataFrame(files)[columns].sort_values(["year", "file"]).reset_index(drop=True)
    for prefix in ["area", "new_area"] if new_area else ["area"]:
        df[f"{prefix}_km2"] = df[f"{prefix}_m2"] / SQ_M_PER_SQ_KM
        df[f"{prefix}_acres"] = df[f"{prefix}_m2"] / SQ_M_PER_ACRE
    return df


def plot_annual_area(
    df: pd.DataFrame,
    output: Path,
    units: str = "km2",
    include_provisional: bool = False,
    label_new_area: bool = False,
) -> None:
    """
    Bar chart of year vs. mined area. Provisional years are drawn only if requested.

    If the data has new-area columns, each bar gets a lighter cap on top showing
    that year's new area; with label_new_area, each cap is labeled with its value.
    """
    column, label = UNITS[units]
    new_column = f"new_{column}"
    show_new = new_column in df.columns
    data = df if include_provisional else df[~df["provisional"]]
    if data.empty:
        raise click.ClickException("No data to chart (all years are provisional; try --include-provisional).")

    # One bar per year: if a year has several files, prefer the final (non-provisional) one.
    data = data.sort_values(["year", "provisional", "file"]).drop_duplicates("year")

    fig, ax = plt.subplots(figsize=(max(8, len(data) * 0.3), 5))
    for rows, name, color in [
        (data[~data["provisional"]], "Final", "#4a6fa5"),
        (data[data["provisional"]], "Provisional", "#c0392b"),
    ]:
        if not rows.empty:
            base = rows[column] - rows[new_column] if show_new else rows[column]
            ax.bar(rows["year"], base, color=color, label=name)

    if show_new:
        # Light blue caps on final years, light red on provisional ones. The legend's
        # "New Area" swatch takes the first bar's color (light blue unless every
        # charted year is provisional).
        caps = ax.bar(
            data["year"],
            data[new_column],
            bottom=data[column] - data[new_column],
            color=["#eba59d" if p else "#a9c4e8" for p in data["provisional"]],
            label="New Area",
        )
        if label_new_area:
            texts = ax.bar_label(
                caps,
                labels=[f"{v:,.0f}" for v in data[new_column]],
                label_type="edge",
                rotation=90,
                padding=2,
                fontsize=7,
                color="#33415c",
            )
            # Make room above the tallest bars for the labels.
            fig.canvas.draw()
            to_data = ax.transData.inverted()
            label_top = max(to_data.transform(t.get_window_extent())[1][1] for t in texts)
            ax.set_ylim(top=max(ax.get_ylim()[1], label_top * 1.02))

    if show_new or data["provisional"].any():
        ax.legend(frameon=False, loc="upper left")

    title = "Annual Active Mining Area"
    ax.set_title(title + (" and New Area" if show_new else ""))
    ax.set_xlabel("Year")
    ax.set_ylabel(label)
    ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:,.0f}"))
    ax.xaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", alpha=0.3)
    ax.set_axisbelow(True)

    fig.tight_layout()
    fig.savefig(output, dpi=200)
    plt.close(fig)


@click.command()
@click.argument("input_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--chart",
    "chart",
    is_flag=False,
    flag_value="",
    default=None,
    metavar="[PATH]",
    help="Also draw a year vs. area chart. Give a path (.png, .pdf, .svg) or leave "
    "blank for INPUT_DIR/annual_area_<units>.png.",
)
@click.option(
    "--units",
    type=click.Choice(list(UNITS)),
    default="km2",
    show_default=True,
    help="Area units for the chart.",
)
@click.option(
    "--include-provisional",
    is_flag=True,
    help="Include provisional years in the chart, as red bars (they are always in the CSV).",
)
@click.option(
    "--csv",
    "write_csv",
    is_flag=True,
    help="Also write annual_area_stats.csv, in the same directory as the chart "
    "(INPUT_DIR if no chart path is given).",
)
@click.option(
    "--new-area",
    is_flag=True,
    help="Also calculate new area per year: area mined that year that wasn't mined in "
    "any earlier year. The first year's new area equals its total area.",
)
@click.option(
    "--label-new-area",
    is_flag=True,
    help="Label each new-area cap on the chart with its area. Needs --new-area and --chart.",
)
def main(
    input_dir: Path,
    chart: str | None,
    units: str,
    include_provisional: bool,
    write_csv: bool,
    new_area: bool,
    label_new_area: bool,
):
    """Compute total mined area per year for every annual file in INPUT_DIR."""
    if label_new_area and not (new_area and chart is not None):
        raise click.UsageError("--label-new-area needs both --new-area and --chart.")
    df = generate_annual_stats(input_dir, new_area=new_area)

    shown = ["year", "provisional", "area_km2", "area_acres"]
    if new_area:
        shown += ["new_area_km2", "new_area_acres"]
    with pd.option_context("display.float_format", "{:,.2f}".format):
        click.echo(df[shown].to_string(index=False))

    chart_path = None
    if chart is not None:
        chart_path = Path(chart) if chart else input_dir / f"annual_area_{units}.png"
        chart_path.parent.mkdir(parents=True, exist_ok=True)
        plot_annual_area(
            df,
            chart_path,
            units=units,
            include_provisional=include_provisional,
            label_new_area=label_new_area,
        )
        click.echo(f"\nWrote chart to {chart_path}")

    if write_csv:
        csv_dir = chart_path.parent if chart_path is not None else input_dir
        csv_path = csv_dir / "annual_area_stats.csv"
        df.to_csv(csv_path, index=False)
        click.echo(f"Wrote {len(df)} rows to {csv_path}")


if __name__ == "__main__":
    main()
