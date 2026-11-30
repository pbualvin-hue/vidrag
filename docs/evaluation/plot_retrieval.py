"""Redraw the figure from results.json with Python and Matplotlib."""
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent
runs = json.loads((HERE / "results.json").read_text(encoding="utf-8"))["retrieval"]
plt.rcParams.update({"font.size": 10, "svg.fonttype": "none", "svg.hashsalt": "vidrag-eval"})
fig, axes = plt.subplots(1, 2, figsize=(11, 4.6), gridspec_kw={"width_ratios": [1.6, 1]})
fig.subplots_adjust(left=.08, right=.98, top=.76, bottom=.22, wspace=.23)
fig.suptitle("What changes when the vector distance limit is tightened?", x=.04,
             y=.96, ha="left", fontsize=17, fontweight="bold")
for ax, key, title in zip(axes, ["fixed", "supplement"], ["Fixed queries", "Supplemental queries"]):
    group = [r for r in runs if r["set"] == key]
    for field, total, color, offset, label in [
        ("hits", "positives", "#006B69", -.19, "Answerable: relevant passage in top 5"),
        ("false_hits", "negatives", "#AD4C1D", .19, "Unanswerable: any result returned"),
    ]:
        x = [i + offset for i in range(len(group))]
        pct = [100 * r[field] / r[total] for r in group]
        ax.bar(x, pct, width=.34, color=color, label=label)
        for pos, value, r in zip(x, pct, group):
            ax.text(pos, value + 2, f"{r[field]}/{r[total]}", ha="center", color=color, fontsize=9)
    ax.set(title=title, xlabel="Maximum vector distance", ylim=(0, 114))
    ax.set_xticks(range(len(group)), [f"{r['max_distance']:.2f}" for r in group])
    ax.set_yticks([0, 25, 50, 75, 100], ["0%", "25%", "50%", "75%", "100%"])
    ax.grid(axis="y", alpha=.16)
    ax.set_axisbelow(True)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.tick_params(axis="both", length=0, pad=5)
handles, labels = axes[0].get_legend_handles_labels()
fig.legend(handles, labels, loc="lower center", ncol=2, frameon=False)
output = HERE / "retrieval.svg"
fig.savefig(output, metadata={"Date": None, "Title": "vidrag retrieval threshold checks"})
lines = output.read_text(encoding="utf-8").splitlines()
output.write_text("\n".join(line.rstrip() for line in lines) + "\n", encoding="utf-8", newline="\n")
