"""Offline upgrade of the installed public library using its own archived TJA files."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from chart_library import ChartLibrary, _file_sha256
from configuration_index import INDEX_VERSION, create_tables, index_routes
from scripts.tja_timeline import parse_timelines


def rebuild(root, quota_mib=512):
    root = Path(root).resolve()
    library = ChartLibrary(root)
    library._refresh()
    current_id = library._build_id
    manifest = library._manifest
    if manifest.get("configurationIndexVersion") == INDEX_VERSION:
        return current_id
    source = root / "versions" / current_id
    for filename in ("tja.zip", "sources.json"):
        expected = manifest["files"][filename]
        path = source / filename
        if (
            path.stat().st_size != expected["bytes"]
            or _file_sha256(path) != expected["sha256"]
        ):
            raise ValueError(f"归档文件校验失败：{filename}")
    used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    free = shutil.disk_usage(root).free
    min_copy = sum(
        manifest["files"][name]["bytes"]
        for name in ("analysis.sqlite3", "tja.zip", "sources.json")
    )
    if quota_mib * 1048576 - used < min_copy or free < min_copy:
        raise ValueError("谱面库配额或磁盘剩余空间不足。")
    new_id = f"{current_id[:52]}-cfg{INDEX_VERSION}-{uuid.uuid4().hex[:8]}"
    destination = root / "versions" / new_id
    pointer = root / "current.json"
    with tempfile.TemporaryDirectory(prefix=".configuration-", dir=root) as temp:
        staging = Path(temp) / new_id
        staging.mkdir()
        for name in ("analysis.sqlite3", "tja.zip", "sources.json"):
            shutil.copyfile(source / name, staging / name)
        indexed = _populate(staging)
        files = {
            path.name: {"bytes": path.stat().st_size, "sha256": _file_sha256(path)}
            for path in staging.iterdir()
        }
        updated = {
            **manifest,
            "buildId": new_id,
            "configurationIndexVersion": INDEX_VERSION,
            "configurationSourceBuildId": current_id,
            "configurationRoutes": indexed,
            "files": files,
        }
        (staging / "manifest.json").write_text(
            json.dumps(updated, ensure_ascii=False), encoding="utf-8"
        )
        size = sum(path.stat().st_size for path in staging.iterdir())
        if used + size > quota_mib * 1048576:
            raise ValueError("重建后的谱面库超过配额，原版本仍可使用。")
        if json.loads(pointer.read_bytes())["buildId"] != current_id:
            raise ValueError("重建期间谱面库版本发生变化，请重新运行。")
        new_pointer = Path(temp) / "current.json"
        new_pointer.write_text(json.dumps({"buildId": new_id}), encoding="utf-8")
        staging.rename(destination)
        new_pointer.replace(pointer)
    return new_id


def _populate(directory):
    sources = json.loads((directory / "sources.json").read_bytes())
    with (
        closing(sqlite3.connect(directory / "analysis.sqlite3")) as db,
        db,
        zipfile.ZipFile(directory / "tja.zip") as archive,
        tempfile.TemporaryDirectory(dir=directory) as temp,
    ):
        create_tables(db)
        grouped = {}
        for key, blob in db.execute("SELECT key,payload FROM charts ORDER BY key"):
            payload = json.loads(gzip.decompress(blob))
            spec = payload["source"]
            if key != payload["chartKey"] or spec["sha256"] != sources.get(
                spec["path"]
            ):
                raise ValueError("谱面库来源或谱面键校验失败。")
            grouped.setdefault(spec["path"], []).append(
                (
                    key,
                    payload["course"],
                    spec["courseOccurrence"],
                    {
                        name: data["summary"]["notes"]
                        for name, data in payload["routes"].items()
                    },
                )
            )
        chart_path = Path(temp) / "chart.tja"
        total = 0
        for path, entries in sorted(grouped.items()):
            raw = archive.read(path)
            if hashlib.sha256(raw).hexdigest() != sources[path]:
                raise ValueError(f"TJA 文件校验失败：{path}")
            chart_path.write_bytes(raw)
            timelines = {
                (row["course"], row["courseOccurrence"]): row["routes"]
                for row in parse_timelines(chart_path)
            }
            for key, course, occurrence, saved in entries:
                routes = timelines[(course, occurrence)]
                if routes.keys() != saved.keys() or any(
                    len(route["taps"]) != saved[name] for name, route in routes.items()
                ):
                    raise ValueError(
                        f"TJA 路线或击打计数与原分析不符：{path} {course} {occurrence}"
                    )
                index_routes(db, key, routes)
                total += len(routes)
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("新分析数据库校验失败。")
    return total


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--quota-mib", type=int, default=512)
    options = parser.parse_args()
    print(rebuild(options.library, options.quota_mib))
