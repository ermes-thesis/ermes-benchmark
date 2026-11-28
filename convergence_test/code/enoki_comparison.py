"""Plot Ermes (sequential/eventual) latency next to the Enoki traces.

A single figure combines the Ermes runs in data/enoki_comparison/{sequential,
eventual}/ (parsed with data_processor) with the Enoki cloud-state and
replicated-state traces from data/enoki/. Styling follows
micro_bench/round_graph_generator.py: color and marker identify the system,
the line style the Ermes consistency mode (sequential '-', eventual '--';
Enoki lines are always solid),
and hollow markers identify the reading client.

Latency is averaged over fixed time windows (--bucket-seconds, default: one
15 s client round) measured from each experiment's first request; the x axis
is expressed in epochs (window start / 15 s, numbered from 1).
"""

import argparse
import inspect
import math
import sys
import zipfile
from pathlib import Path

import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.ticker import MaxNLocator

sys.dont_write_bytecode = True

import config
import data_processor
import enoki


CONSISTENCY_MODELS = ("sequential", "eventual")
OUTPUT_NAME = "execution_time_analysis"
EPOCH_SECONDS = data_processor.ROUND_DURATION_S

# Okabe-Ito colorblind-safe palette (same as the round graphs)
ARCH_STYLE = {
    "Ermes":            {"color": "#0072B2", "marker": "^"},
    "Enoki-Cloud":      {"color": "#E69F00", "marker": "o"},
    "Enoki-Replicated": {"color": "#009E73", "marker": "s"},
}
MODE_LINESTYLE = {"sequential": "-", "eventual": "--"}  # Enoki (no mode) -> '-'

LABEL_FONTSIZE = 16
TICK_FONTSIZE = 14
MAX_MARKERS_PER_LINE = 20


def load_ermes_dataframes(archive: Path, bucket_seconds: float) -> list[pd.DataFrame]:
    """Parse an Ermes archive and return [writer_df, reader_df]."""
    csv_data, log_data = data_processor.process_zip_files(archive)
    dfs = data_processor.parse_dfs(csv_data, data_processor.parse_log(log_data))
    dfs = [df for df in dfs if not df.empty and "Group" in df.columns]

    writers = [df for df in dfs if df["FuncName"].str.contains("write", case=False).any()]
    readers = [df for df in dfs if df["FuncName"].str.contains("read", case=False).any()]
    if len(writers) != 1 or len(readers) != 1:
        raise ValueError(f"{archive} must contain exactly one writer and one reader CSV")

    result = [writers[0].copy(), readers[0].copy()]
    # Re-bucket with the requested granularity (parse_dfs uses fixed 15 s rounds),
    # measured from the first request of either client.
    t0 = min(pd.to_datetime(df["StartTime"], utc=True).min() for df in result)
    for df in result:
        delta_s = (pd.to_datetime(df["StartTime"], utc=True) - t0).dt.total_seconds()
        df["Group"] = (delta_s // bucket_seconds).astype(int)
        # data_processor divides FuncDuration (ms) by 1000; plot in ms so the
        # values are comparable with the Enoki traces.
        df["Duration"] = df["FuncDuration"].astype(float)
    return result


def load_enoki_dataframes(archive: Path, bucket_seconds: float) -> list[pd.DataFrame]:
    """Return [writer_df, reader_df] for an Enoki archive, one row per window."""
    with zipfile.ZipFile(archive) as archive_file:
        members = [m for m in archive_file.namelist() if not m.endswith("/")]

    result = []
    for kind in ("write", "read"):
        matches = [m for m in members if kind in Path(m).name.lower()]
        if len(matches) != 1:
            raise ValueError(f"{archive} must contain exactly one {kind} CSV")
        trace = enoki.load_trace(archive, matches[0], bucket_seconds)
        result.append(pd.DataFrame({
            "Group": (trace["elapsed_s"] // bucket_seconds).round().astype(int),
            "Duration": trace["latency_ms"],
        }))
    return result


def find_single_zip(directory: Path) -> Path:
    archives = sorted(f for f in directory.glob("*.zip") if not f.name.startswith("_"))
    if len(archives) != 1:
        raise ValueError(f"Expected exactly one ZIP archive in {directory}, found {len(archives)}")
    return archives[0]


def collect_series(data_dir: Path, bucket_seconds: float) -> list[dict]:
    """Return one entry per line: architecture, mode, role and its dataframe."""
    series = []
    for mode in CONSISTENCY_MODELS:
        archive = find_single_zip(data_dir / "enoki_comparison" / mode)
        print(f"Processing {archive}...")
        writer, reader = load_ermes_dataframes(archive, bucket_seconds)
        series += [
            {"arch": "Ermes", "mode": mode, "role": "writer", "df": writer},
            {"arch": "Ermes", "mode": mode, "role": "reader", "df": reader},
        ]

    enoki_archives = {}
    for experiment_type, archive in enoki.find_archives(data_dir / "enoki"):
        if experiment_type in enoki_archives:
            raise ValueError(f"More than one Enoki {experiment_type} archive found")
        enoki_archives[experiment_type] = archive
    for experiment_type in ("cloud", "replicated"):
        if experiment_type not in enoki_archives:
            raise ValueError(f"Missing Enoki {experiment_type} archive")
        print(f"Processing {enoki_archives[experiment_type]}...")
        writer, reader = load_enoki_dataframes(enoki_archives[experiment_type], bucket_seconds)
        arch = f"Enoki-{experiment_type.capitalize()}"
        series += [
            {"arch": arch, "mode": None, "role": "writer", "df": writer},
            {"arch": arch, "mode": None, "role": "reader", "df": reader},
        ]
    return series


def plot_comparison(series: list[dict], output_dir: Path, bucket_seconds: float,
                    max_epochs: float, legend_kwargs=None) -> Path:
    if legend_kwargs is None:
        legend_kwargs = dict(loc="best")

    fig, ax = plt.subplots(figsize=(6, 4))
    fig.patch.set_facecolor("white")

    max_groups = math.ceil(max_epochs * EPOCH_SECONDS / bucket_seconds)
    for entry in series:
        latency = entry["df"].groupby("Group")["Duration"].mean().sort_index()
        latency = latency[latency.index < max_groups]
        epochs = 1 + latency.index * bucket_seconds / EPOCH_SECONDS

        style = ARCH_STYLE.get(entry["arch"], {"color": "tab:gray", "marker": "d"})
        linestyle = MODE_LINESTYLE.get(entry["mode"], "-")
        label = f"{entry['arch']} {entry['role']}"
        if entry["mode"]:
            label += f" [{entry['mode']}]"

        ax.plot(epochs, latency.values, label=label, color=style["color"],
                marker=style["marker"], linestyle=linestyle,
                linewidth=2, markersize=6,
                # Hollow markers for the reading client
                markerfacecolor="white" if entry["role"] == "reader" else style["color"],
                markevery=max(1, math.ceil(len(latency) / MAX_MARKERS_PER_LINE)))

    ax.set_xlabel("Epoch", fontsize=LABEL_FONTSIZE)
    ax.set_ylabel("Latency (ms)", fontsize=LABEL_FONTSIZE)
    ax.tick_params(axis="both", labelsize=TICK_FONTSIZE)

    ax.set_facecolor("white")
    ax.yaxis.grid(True, color="#cccccc", linewidth=0.6)
    ax.xaxis.grid(False)
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_color("#333333")

    ax.legend(handlelength=3, **legend_kwargs)
    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    # No tight_layout: it would shrink the axes to fit the outside legend;
    # bbox_inches='tight' below keeps the legend in frame instead.

    # Non-default granularities get a suffix so they don't overwrite the main figure.
    base = OUTPUT_NAME
    if bucket_seconds != EPOCH_SECONDS:
        base += f"_{bucket_seconds:g}s"
    (output_dir / "pdf").mkdir(parents=True, exist_ok=True)
    png_path = output_dir / f"{base}.png"
    pdf_path = output_dir / "pdf" / f"{base}.pdf"
    fig.savefig(png_path, dpi=300, facecolor="white", bbox_inches="tight")
    fig.savefig(pdf_path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return pdf_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare Ermes sequential/eventual latency with the Enoki traces."
    )
    parser.add_argument("--bucket-seconds", type=float, default=EPOCH_SECONDS,
                        help="Width of the averaging window in seconds "
                             f"(default: {EPOCH_SECONDS:g}, one epoch).")
    parser.add_argument("--max-epochs", type=float, default=10,
                        help="Number of epochs shown (default: 10, the whole run).")
    args = parser.parse_args()
    if args.bucket_seconds <= 0:
        parser.error("--bucket-seconds must be greater than zero")

    base_dir = Path(inspect.getfile(inspect.currentframe())).resolve().parent
    data_dir = (base_dir / config.data_dir).resolve()
    output_dir = (base_dir / config.out_dir / "enoki_comparison").resolve()

    series = collect_series(data_dir, args.bucket_seconds)

    # Eight lines: the legend goes below the axes, in two columns.
    legend_kwargs = dict(loc="upper center", bbox_to_anchor=(0.5, -0.22), ncol=2,
                         fontsize=10, framealpha=0.9)
    pdf_path = plot_comparison(series, output_dir, args.bucket_seconds,
                               args.max_epochs, legend_kwargs=legend_kwargs)
    print(f"Saved {pdf_path}")


if __name__ == "__main__":
    main()
