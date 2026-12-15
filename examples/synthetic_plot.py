"""Synthetic interface example only; not a scientific test-case answer."""
import matplotlib.pyplot as plt
import numpy as np


def make_figure():
    x = np.linspace(0.0, 2.0 * np.pi, 120)
    fig = plt.figure(figsize=(3.6, 2.7), dpi=120, constrained_layout=True)
    ax = fig.add_subplot(111)
    ax.plot(x, np.sin(x), color="#276fbf", linewidth=1.2, label="synthetic sine")
    ax.plot(x, np.cos(x), color="#bf4e30", linewidth=1.0, linestyle="--", label="synthetic cosine")
    ax.set_title("Synthetic export interface")
    ax.set_xlabel("phase (rad)")
    ax.set_ylabel("amplitude (a.u.)")
    ax.set_xticks([0.0, np.pi, 2.0 * np.pi], labels=["0", "π", "2π"])
    ax.set_yticks([-1.0, 0.0, 1.0])
    ax.text(0.02, 0.02, "synthetic data only", transform=ax.transAxes, fontsize=6)
    ax.legend(loc="upper right", fontsize=7, frameon=True)
    ax.grid(True, linewidth=0.5, color="#c8c8c8")
    return fig
