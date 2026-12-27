"""Freeze public song identities separately from the rating/model catalog.

Inputs are public Sakura/kinoko catalogs and the already reviewed ESE mapping.
No player data, API credentials, rating constants or inferred IDs are stored.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.build_aliases import read_tja_title
from scripts.song_identity import exact_candidates
from song_alias import normalize

DATA_VERSION = "2026-12-27.1"
SOURCE_URLS = {
    "sakura": "https://viewer.sakura-bot.cn/api/content/songs",
    "kinoko": "https://kinoko.zorua.cn/api/scores/catalog?schema_version=3",
    "rating": "resource/charts.v1.json.gz",
    "ese": "https://ese.tjadataba.se/ESE/ESE.git",
}


def read(path):
    raw = Path(path).read_bytes()
    return json.loads(gzip.decompress(raw) if str(path).endswith(".gz") else raw)


def keyed(rows, field):
    result = {}
    for row in rows:
        sid = row[field]
        if type(sid) is not int or sid <= 0 or sid in result:
            raise ValueError(f"invalid/duplicate game ID: {sid}")
        result[sid] = row
    return result


def apply_reviewed_cn_updates(songs):
    """Keep dated official corrections when upstream catalogs lag behind."""
    override_path = ROOT / "scripts/data/cn_catalog_overrides.json"
    overrides = read(override_path)
    for entry in overrides["songs"]:
        song = songs[str(entry["id"])]
        old_title = song["title"]
        song["names"].setdefault(old_title, ["previous-canonical"])
        song["cnStatus"] = entry["cnStatus"]
        song["cnStatusEvidence"] = {
            k: entry[k] for k in ("effectiveDate", "source", "reason")
        }
        if entry.get("title"):
            song["title"] = entry["title"]
            tags = song["names"].setdefault(entry["title"], [])
            if "cn-official:2026-10-14" not in tags:
                tags.append("cn-official:2026-10-14")
    review_path = ROOT / "scripts/data/cn_constant_backfill.json"
    for row in read(review_path)["charts"]:
        if row["status"] != "verified":
            continue
        song = songs[str(row["id"])]
        song["levels"][str(row["level"])].update(
            stars=row["stars"], totalNotes=row["totalNotes"]
        )
        for name in (row["sourceTitle"], row["sourceTitleJa"]):
            if name:
                tags = song["names"].setdefault(name, [])
                if "reviewed-tja:2026-10-16" not in tags:
                    tags.append("reviewed-tja:2026-10-16")
    for song in songs.values():
        for meta in song["levels"].values():
            meta["cnAvailable"] = song["cnStatus"] == "current" and meta.get(
                "cnDifficultyListed", False
            )


def apply_live_availability(songs, sakura):
    """Shelf status alone also includes Ura charts only playable outside CN."""
    for sid, row in sakura.items():
        cn = row.get("arcade_availability", {}).get("cn", {})
        if cn.get("freshness") != "live" or cn.get("status") not in (
            "available",
            "absent",
        ):
            continue
        song = songs[str(sid)]
        available = cn["status"] == "available"
        song["cnStatus"] = "current" if available else "archive"
        for level, meta in song["levels"].items():
            stars = cn["levels"].get(level)
            listed = available and type(stars) is int and stars > 0
            meta.update(cnDifficultyListed=listed, cnAvailable=listed)
            if listed:
                meta["stars"] = stars


def build(
    sakura_path,
    kinoko_path,
    ese_root=None,
    mapping_path=None,
    index_path=None,
    *,
    previous=None,
    resource=None,
):
    sakura = keyed(read(sakura_path)["songs"], "id")
    kinoko = keyed(read(kinoko_path)["songs"], "game_id")
    chart_path = (resource or ROOT / "resource") / "charts.v1.json.gz"
    charts = read(chart_path)
    prior = read(previous) if previous else {}
    rated = {}
    for row in charts:
        rated.setdefault(row["id"], []).append(row)
    if not previous:
        mapping, index = read(mapping_path), read(index_path)
        if mapping["eseRevision"] != index["eseRevision"]:
            raise ValueError("ESE revision mismatch")
    excluded = [
        {
            "sourceId": sid,
            "title": row["song_name"],
            "reason": "Sakura other shelf; no confirmed game_id in kinoko/rating",
        }
        for sid, row in sakura.items()
        if row.get("shelf_status") == 2 and sid not in kinoko and sid not in rated
    ]
    excluded_ids = {entry["sourceId"] for entry in excluded}
    sakura = {sid: row for sid, row in sakura.items() if sid not in excluded_ids}
    songs, differences = {}, []
    for sid in sorted(set(sakura) | set(kinoko) | set(rated)):
        s, k, r = sakura.get(sid, {}), kinoko.get(sid, {}), rated.get(sid, [])
        old = prior.get("songs", {}).get(str(sid), {})
        names = dict(old.get("names", {}))
        decision = "same_game_id; retain source spelling and version qualifiers"
        reject_sakura = (
            sid == 23
            and s.get("song_name_jp") == "Campus mode!!"
            and k.get("title", {}).get("jp") == "さよならクロール"
        )
        if reject_sakura:
            decision = "conflicting identity and stars; retain Kinoko identity only"
        reject_kinoko_jp = (
            sid == 1545 and k.get("title", {}).get("jp") == "人誑し / ひとたらし"
        )
        if reject_kinoko_jp:
            decision = "reject unrelated Kinoko JP title; Sakura and local ESE agree on 君はドコ？"
        if s and k and normalize(s.get("song_name_jp")) != normalize(k["title"]["jp"]):
            differences.append(
                {
                    "songNo": sid,
                    "sakura": s["song_name_jp"],
                    "kinoko": k["title"]["jp"],
                    "decision": decision,
                }
            )
        if reject_sakura:
            s = {}
        if reject_kinoko_jp:
            k = {**k, "title": {"zh": k["title"]["zh"]}}

        def add(value, source, *, names=names):
            if isinstance(value, str) and value.strip() and value != "-":
                names.setdefault(value.strip(), [])
                if source not in names[value.strip()]:
                    names[value.strip()].append(source)

        # Current mainland title first. Retired songs retain the previously
        # localized title, rather than being renamed to an archive's romaji.
        title = (
            (s.get("song_name") if s.get("shelf_status") == 0 else None)
            or old.get("title")
            or (r[0]["title"] if r else s.get("song_name"))
            or k.get("title", {}).get("zh")
            or k.get("title", {}).get("jp")
        )
        jp = (
            (r[0].get("titleJa") if r else None)
            or s.get("song_name_jp")
            or k.get("title", {}).get("jp")
        )
        if not title:
            raise ValueError(f"missing title: {sid}")
        for row in r:
            add(row["title"], "rating:title")
            add(row.get("titleJa"), "rating:titleJa")
        add(s.get("song_name"), "sakura:cn")
        add(s.get("song_name_jp"), "sakura:jp")
        add(k.get("title", {}).get("zh"), "kinoko:zh")
        add(k.get("title", {}).get("jp"), "kinoko:jp")
        levels = {
            row["level"]: {"stars": None, "totalNotes": row["totalNotes"]} for row in r
        }
        for level in range(1, 6):
            stars = s.get(f"level_{level}")
            if type(stars) is int and stars > 0:
                notes = (s.get("max_combo") or [None] * 5)[level - 1]
                levels.setdefault(
                    level,
                    {
                        "stars": stars,
                        "totalNotes": notes if type(notes) is int else None,
                    },
                )
                levels[level]["stars"] = stars
        if not levels and "双打" in title:
            for side in s.get("ourtaiko_difficulties", []):
                if side["side"] == "p1":
                    levels[side["difficulty"]] = {
                        "stars": side["level"],
                        "totalNotes": None,
                    }
        for row in k.get("charts", []):
            if type(row.get("stars")) is int and row["stars"] > 0:
                levels.setdefault(
                    row["level"], {"stars": row["stars"], "totalNotes": None}
                )
        for level, previous_meta in old.get("levels", {}).items():
            meta = levels.setdefault(int(level), dict(previous_meta))
            for field in ("stars", "totalNotes"):
                if not meta.get(field):
                    meta[field] = previous_meta.get(field)
        for level, meta in levels.items():
            cn_stars = s.get(f"level_{level}")
            meta["cnDifficultyListed"] = type(cn_stars) is int and cn_stars > 0
        songs[str(sid)] = {
            "title": title,
            "titleJa": jp,
            "genre": s.get("type") or (r[0].get("genre") if r else k.get("genre_name")),
            "cnStatus": {0: "current", 1: "archive", 2: "other"}.get(
                s.get("shelf_status"),
                "archive"
                if old.get("cnStatus") in ("archive", "current")
                else "unknown",
            ),
            "kinokoId": k.get("kinoko_id"),
            "names": names,
            "levels": {str(level): data for level, data in sorted(levels.items())},
        }

    apply_reviewed_cn_updates(songs)
    apply_live_availability(songs, sakura)

    if previous:
        # Reuse the exact reviewed bindings, even when ESE has since renamed a file.
        sources = prior["sources"]
        for name, path in (
            ("sakura", sakura_path),
            ("kinoko", kinoko_path),
            ("rating", chart_path),
        ):
            sources[name]["sha256"] = hashlib.sha256(
                Path(path).read_bytes()
            ).hexdigest()
        snapshots = {
            row.get("arcade_availability", {}).get("cn", {}).get("snapshot_sha256")
            for row in sakura.values()
        }
        if len(snapshots) != 1 or not all(snapshots):
            raise ValueError("Missing or inconsistent CN availability snapshots")
        sample = next(iter(sakura.values()))["arcade_availability"]["cn"]
        sources["cnAvailability"] = {
            k: sample[k] for k in ("source", "observed_at", "snapshot_sha256")
        }
        return {
            **prior,
            "dataVersion": DATA_VERSION,
            "retrievedDate": DATA_VERSION.split(".")[0],
            "sources": sources,
            "sourceDifferences": differences,
            "excludedSourceEntries": excluded,
            "songs": songs,
        }

    # Keep proven mappings; extend only with an exact independent source title, course,
    # note count AND stars, and one source chart. Ambiguous variants stay out.
    linked = {}
    for row in mapping["mappings"]:
        if row.get("status") == "matched" and row.get("selected"):
            linked[(row["songNo"], row["level"])] = row["selected"]
    extra = []
    for sid, song in songs.items():
        for level in (4, 5):
            key = (int(sid), level)
            data = song["levels"].get(str(level))
            if not data:
                continue
            if key not in linked:
                matches = exact_candidates(index["charts"], song, level)
                if len(matches) == 1:
                    selected = {
                        key: matches[0][key]
                        for key in (
                            "relativePath",
                            "course",
                            "fingerprint",
                            "totalNotes",
                        )
                    }
                    linked[key] = selected
                    extra.append(
                        {
                            "songNo": int(sid),
                            "level": level,
                            "selected": selected,
                            "evidence": "game_id+catalog_title+level+stars+notes+unique_ese_chart",
                        }
                    )
            selected = linked.get(key)
            if selected:
                title, jp = read_tja_title(Path(ese_root) / selected["relativePath"])
                for name, tag in ((title, "ese:title"), (jp, "ese:titleJa")):
                    if name:
                        sources = song["names"].setdefault(name, [])
                        if tag not in sources:
                            sources.append(tag)
    sources = {
        name: {
            "url": SOURCE_URLS[name],
            "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        }
        for name, path in (
            ("sakura", sakura_path),
            ("kinoko", kinoko_path),
            ("rating", ROOT / "resource/charts.v1.json.gz"),
            ("ese", mapping_path),
        )
    }
    sources["ese"].update(
        revision=index["eseRevision"],
        indexSha256=hashlib.sha256(Path(index_path).read_bytes()).hexdigest(),
    )
    sources["cnReview"] = {
        "url": "scripts/data/cn_catalog_overrides.json",
        "sha256": hashlib.sha256(
            (ROOT / "scripts/data/cn_catalog_overrides.json").read_bytes()
        ).hexdigest(),
    }
    sources["cnChartReview"] = {
        "url": "scripts/data/cn_constant_backfill.json",
        "sha256": hashlib.sha256(
            (ROOT / "scripts/data/cn_constant_backfill.json").read_bytes()
        ).hexdigest(),
    }
    return {
        "schemaVersion": 1,
        "dataVersion": DATA_VERSION,
        "retrievedDate": DATA_VERSION.split(".")[0],
        "sources": sources,
        "sourceDifferences": differences,
        "excludedSourceEntries": excluded,
        "eseSupplementalMappings": extra,
        "songs": songs,
    }


def catalog_charts(payload):
    return [
        {
            "id": int(sid),
            "level": int(level),
            "title": song["title"],
            "titleJa": song["titleJa"],
            "names": list(song["names"]),
            **data,
        }
        for sid, song in payload["songs"].items()
        for level, data in song["levels"].items()
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("sakura", "kinoko", "ese-root", "mapping", "index", "previous"):
        parser.add_argument("--" + arg, required=arg in ("sakura", "kinoko"), type=Path)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "scripts/data/song_names.json"
    )
    args = parser.parse_args()
    if not args.previous and not all((args.ese_root, args.mapping, args.index)):
        parser.error("Supply --previous or --ese-root, --mapping and --index")
    payload = build(
        args.sakura,
        args.kinoko,
        args.ese_root,
        args.mapping,
        args.index,
        previous=args.previous,
    )
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "songs": len(payload["songs"]),
                "sourceDifferences": len(payload["sourceDifferences"]),
                "extraESE": len(payload["eseSupplementalMappings"]),
            },
            ensure_ascii=False,
        )
    )
