"""Frozen coefficients and chart-specific 9-star replacements for the bundled catalog."""

import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path

RESOURCE = Path(__file__).resolve().parent / "resource"
FILENAME = "rating_calibration.v1.json"
VERSION = "2026-12-27.2"


def load_calibration(directory):
    raw = (directory / FILENAME).read_bytes()
    manifest = json.loads((directory / "charts.manifest.json").read_bytes())
    if hashlib.sha256(raw).hexdigest() != manifest.get("calibrationSha256"):
        raise ValueError("Rating 校准表校验失败")
    data = json.loads(raw)
    if (
        data["schemaVersion"] != 1
        or data["version"] != VERSION
        or manifest.get("calibrationVersion") != VERSION
        or data["chartsSha256"] != manifest["sha256"]
    ):
        raise ValueError("Rating 校准表与基础曲库版本不匹配")
    return data


@lru_cache(maxsize=1)
def calibration():
    """Defer reading the release so the original model can be replayed on its own."""
    return load_calibration(RESOURCE)


@lru_cache(maxsize=1)
def curve_coefficients(constants, starts):
    weights = calibration()["coefficients"]
    coefficients = tuple(weights[str(float(c))] for c in constants)
    if len(weights) != len(constants) or not all(
        abs(k) <= 0.55 and (c - start) * abs(k) <= 0.8
        for c, start, k in zip(constants, starts, coefficients)
    ):
        raise ValueError("高精度曲线参数越界")
    return coefficients


def apply_constants(charts, raw, directory):
    """One pass at load time. Leave per-route features and all V1 fields intact."""
    manifest = directory / "charts.manifest.json"
    # Small standalone fixtures and historical libraries may have no calibration.
    if not (directory / FILENAME).is_file():
        if directory.resolve() == RESOURCE or (
            manifest.is_file()
            and "calibrationSha256" in json.loads(manifest.read_bytes())
        ):
            raise ValueError("Rating 校准表缺失")
        return
    if not manifest.is_file():
        raise ValueError("Rating 校准清单缺失")
    data = load_calibration(directory)
    if data != calibration() or hashlib.sha256(raw).hexdigest() != data["chartsSha256"]:
        raise ValueError("九星校准表绑定的曲库已变更")
    seen = set()
    for item in data["charts"]:
        key = item["id"], item["level"]
        chart = charts.get(key)
        base = item["base"]
        new = item["calibrated"]
        if (
            not chart
            or key in seen
            or chart["totalNotes"] != item["notes"]
            or (chart.get("feature") or {}).get("aiConstant") != base
            or not math.isfinite(new)
            or not 1 <= new <= 11.6
            or abs(base - new) > 0.350001
        ):
            raise ValueError(f"九星校准记录不匹配 {key}")
        seen.add(key)
        chart["feature"]["aiConstant"] = new
