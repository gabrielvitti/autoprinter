"""Apply a measured, row-dependent print-to-cut correction to a native Liene PLT."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

import numpy as np


MOVE = re.compile(r"([UD])(-?\d+),(-?\d+)")


def load_rows(profile_path: Path) -> list[list[float]]:
    return json.loads(profile_path.read_text())["rows_plt"]


def compensate_plt(text: str, rows: list[list[float]]) -> str:
    """Rows are [commanded PLT X, actual minus commanded X, actual minus commanded Y].

    PLT X runs from the bottom of the portrait sheet toward the top, and PLT Y
    runs from left to right. Row offsets are specified in native PLT units.
    """
    samples = np.asarray(rows, dtype=float)
    if samples.ndim != 2 or samples.shape[1] != 3 or len(samples) < 2:
        raise ValueError("Expected at least two [commanded X, X offset, Y offset] rows")
    if not np.isfinite(samples).all():
        raise ValueError("Calibration rows must contain finite values")
    command_x, offset_x, offset_y = samples[samples[:, 0].argsort()].T
    actual_x = command_x + offset_x
    if (np.diff(command_x) <= 0).any() or (np.diff(actual_x) <= 0).any():
        raise ValueError("Calibration rows must map to strictly increasing positions")

    def corrected(x: float, y: float) -> tuple[int, int]:
        # Interpolate the inverse of the forward row displacement. Use the
        # closest measured displacement outside the calibration grid.
        new_x = x + np.interp(x, actual_x, -offset_x)
        new_y = y - np.interp(new_x, command_x, offset_y)
        return round(new_x), round(new_y)

    tokens = text.split()
    if (len(tokens) < 4 or tokens[:2] != ["IN", "VER0.1.0"]
            or not tokens[2].startswith("KP") or tokens[-1] != "@"):
        raise ValueError("Expected a native Liene PLT header and footer")
    if len(tokens) == 4:
        return text
    moves = [MOVE.fullmatch(token) for token in tokens[3:-1]]
    if any(move is None for move in moves):
        raise ValueError("Expected integer U/D coordinates in the Liene PLT")
    if moves[0][1] != "U" or moves[-1][1] != "U" or int(moves[-1][3]) != 0:
        raise ValueError("Expected a starting move and a trailing park move")

    output = tokens[:3]
    previous = None
    for move in moves[:-1]:
        pen, raw_x, raw_y = move.groups()
        x, y = int(raw_x), int(raw_y)
        points = []
        if pen == "D" and previous is not None and previous[0] != x:
            old_x, old_y = previous
            # A single straight cut can cross a row boundary. Split it at the
            # boundary so every resulting segment follows the inverse map.
            boundaries = actual_x[(min(old_x, x) < actual_x) & (actual_x < max(old_x, x))]
            if x < old_x:
                boundaries = boundaries[::-1]
            points.extend((edge, old_y + (y - old_y) * (edge - old_x) / (x - old_x))
                          for edge in boundaries)
        points.append((x, y))
        for point_x, point_y in points:
            new_x, new_y = corrected(point_x, point_y)
            if min(new_x, new_y) < 0:
                raise ValueError("Calibration sends a cut coordinate below zero")
            output.append(f"{pen}{new_x},{new_y}")
        previous = x, y

    park_x, _ = corrected(int(moves[-1][2]), 0)
    if park_x < 0:
        raise ValueError("Calibration sends the park coordinate below zero")
    output.append(f"U{park_x},0")
    return " ".join(output) + "  @ "


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve():
        parser.error("Choose a separate output path to preserve the original PLT")
    corrected = compensate_plt(args.input.read_text(), load_rows(args.profile))
    args.output.write_text(corrected)


if __name__ == "__main__":
    main()
