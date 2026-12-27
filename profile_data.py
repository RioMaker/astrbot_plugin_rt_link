"""Data contracts for Profile, seven BPM bands and versioned configuration history."""
from __future__ import annotations

import copy
import gzip
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .rating import TOTAL_RT_DIGITS, calculate_rhythm_ability, chart_for_record
    from .rating_calibration import calibration
else:
    from rating import TOTAL_RT_DIGITS, calculate_rhythm_ability, chart_for_record
    from rating_calibration import calibration

BANDS=[('ultraslow','超慢速','0–<110'),('slow','慢速','110–<140'),
       ('normal','常规','140–<180'),('fast','高速','180–<220'),
       ('ultrafast','超高速','220–<280'),('rapid','急速','280–330'),('laser','激光级','>330')]
RESOURCE=Path(__file__).resolve().parent/'resource'/'profile_configurations.v1.json.gz'
CONFIGURATION_ALGORITHM = 'rhythm-v2-r2-constant-cap-bpm7-branches-v1+20261227.2'
_ARCHIVED_RESOURCES: set[tuple[str, str]] = set()

def bpm_band(value):
    value=abs(float(value))
    for upper,key in ((110,'ultraslow'),(140,'slow'),(180,'normal'),(220,'fast'),(280,'ultrafast')):
        if value<upper:return key
    return 'rapid' if value<=330 else 'laser'

def load_configuration_catalog(charts,path=None):
    path=Path(path or RESOURCE)
    try:
        raw=path.read_bytes();payload=json.loads(gzip.decompress(raw))
        if payload['schemaVersion']!=1 or payload['bands']!=[list(b) for b in BANDS]:
            raise ValueError('不支持的 BPM 分档版本')
        if payload.get('algorithmVersion') != CONFIGURATION_ALGORITHM:
            raise ValueError('配置理论上限与玩家 Rating 算法不匹配')
        if payload.get('ratingCalibration') != calibration() or any(
            (charts.get((r['id'], r['level']), {}).get('feature') or {}).get('aiConstant') != r['calibrated']
            for r in calibration()['charts']
        ):
            raise ValueError('配置理论上限与九星校准版本不匹配')
        source=path.parent/'charts.v1.json.gz'
        if not source.is_file():
            source=RESOURCE.parent/'charts.v1.json.gz'
        if payload['chartsSha256']!=hashlib.sha256(source.read_bytes()).hexdigest():
            raise ValueError('配置资源与谱面库版本不匹配')
        rebuilt={}
        for item in payload['profiles']:
            key=(item['id'],item['level']);chart=charts.get(key)
            if not chart or chart.get('totalNotes')!=item['totalNotes']:
                raise ValueError('配置资源与谱面集合不匹配')
            rebuilt[key]={**chart,'feature':{**(chart.get('feature') or {}),'rhythmProfile':item['rhythmProfile']}}
        return {'available':True,'version':payload['version'],'hash':hashlib.sha256(raw).hexdigest(),
                'chartsHash':payload['chartsSha256'],'catalog':rebuilt,'cells':payload['cells'],'bands':BANDS}
    except (OSError,ValueError,KeyError,TypeError) as error:
        return {'available':False,'version':None,'catalog':{},'cells':[],'bands':BANDS,'error':str(error)}

def configuration_scores(records,catalog):
    if not catalog['available']:
        return {'available':False,'version':None,'bands':BANDS,'cells':[],'error':catalog.get('error','配置数据不可用')}
    selected=[]
    for row in records:
        chart=catalog['catalog'].get((row['id'],row['level']))
        if chart:
            chart=chart_for_record(chart,row)
            if chart.get('branchProfile'):
                chart={**chart,'feature':{**chart['feature'],'rhythmProfile':chart['configurationRhythmProfile']}}
            selected.append({**row,'chart':chart,'feature':chart['feature']})
    current={c['key']:c for c in calculate_rhythm_ability(selected, None, include_extras=False)['cells']}
    cells=[]
    for item in catalog['cells']:
        value=current.get(item['key'])
        cells.append({**item,'score':value['score'] if value else None,
                      'playerSamples':value['charts'] if value else 0,
                      'reason':None if value else 'catalog_insufficient' if item['catalogSamples'] < 3 else 'player_insufficient'})
    return {'available':True,'version':catalog['version'],'resourceHash':catalog['hash'],
            'algorithmVersion':CONFIGURATION_ALGORITHM,'chartsHash':catalog['chartsHash'],'bands':BANDS,'cells':cells}


def configuration_history_payload(analysis):
    """Keep scoring inputs, not credentials, API envelopes or mutable sync timestamps."""
    fields = ('id','level','goodCount','okCount','ngCount','dondafulComboCount',
              'aiConstantRaw','aiConstant','rating','accuracy','branchProfile','branchPaths','totalNotes')
    inputs = [{k:r.get(k) for k in fields} for r in analysis['records']]
    inputs.sort(key=lambda r:(r['id'],r['level']))
    config = analysis['profileConfigurations']
    return {'schemaVersion':1,'algorithmVersion':config['algorithmVersion'],
            'meta':analysis['meta'],'source':analysis['profileSource'],
            'configurations':config,'inputs':inputs}


def archive_configuration_resources(directory, config):
    """One immutable copy of shared weights per hash, independent of player count."""
    directory = Path(directory) / 'catalog_versions'
    directory.mkdir(parents=True, exist_ok=True)
    dir_key = str(directory.resolve())
    for name, digest in (('charts.v1.json.gz', config['chartsHash']),
                         (RESOURCE.name, config['resourceHash'])):
        target = directory / (digest + '.json.gz')
        cache_key = (dir_key, digest)
        if target.exists():
            if cache_key in _ARCHIVED_RESOURCES:
                continue
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise ValueError('归档谱面资源校验失败')
            _ARCHIVED_RESOURCES.add(cache_key)
            continue
        raw = (RESOURCE.parent / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('谱面资源在同步期间发生变化')
        # Atomic publication; concurrent players publish identical content.
        import os, tempfile
        fd, temporary = tempfile.mkstemp(dir=directory, suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(raw)
            os.replace(temporary, target)
            _ARCHIVED_RESOURCES.add(cache_key)
        finally:
            if os.path.exists(temporary):os.unlink(temporary)

def unique_score_rows(rows):
    """One chart per (song, difficulty), retaining exclusive historical best badges."""
    selected={}
    for original in rows:
        if original.get('level') not in (4,5):continue
        key=(original.get('id'),original['level']);old=selected.get(key)
        row=dict(original)
        if old:
            winner=row if float(row.get('highScore') or 0)>float(old.get('highScore') or 0) else old
            row=dict(winner)
            for field in ('clearCount','fullComboCount','dondafulComboCount','bestScoreRank'):
                row[field]=max(original.get(field) or 0,old.get(field) or 0)
        selected[key]=row
    return list(selected.values())


def score_sync_changes(previous, current):
    """Compare current bests with the preceding sync, never a historical peak."""
    old = {(row["song_no"], row["level"]): row for row in previous}
    items = []
    if old:
        for row in unique_score_rows(current):
            before = old.get((row["id"], row["level"]))
            score = row.get("highScore")
            if score is None:
                continue
            previous_score = before.get("high_score") if before else None
            if before and previous_score is None:
                continue
            delta = int(score) - int(previous_score) if before else None
            if delta == 0:
                continue
            items.append(
                {
                    "id": row["id"],
                    "level": row["level"],
                    "title": row.get("title"),
                    "previousScore": int(previous_score) if before else None,
                    "highScore": int(score),
                    "delta": delta,
                }
            )
    items.sort(
        key=lambda row: (
            row["delta"] is None,
            -abs(row["delta"] or 0),
            row["id"],
            row["level"],
        )
    )
    return {"baseline": bool(old), "items": items}



def profile_overview_counts(rows):
    """Count the same exclusive grades and crowns shown in the Profile overview."""
    counts = {f"rank:{rank}": 0 for rank in range(1, 9)}
    counts.update({f"crown:{state}": 0 for state in ("none", "clear", "fc", "ap")})
    for row in unique_score_rows(rows):
        rank_key = f"rank:{int(row.get('bestScoreRank') or 1)}"
        counts[rank_key] = counts.get(rank_key, 0) + 1
        state = next(
            (
                state
                for field, state in (
                    ("dondafulComboCount", "ap"),
                    ("fullComboCount", "fc"),
                    ("clearCount", "clear"),
                )
                if row.get(field)
            ),
            "none",
        )
        counts[f"crown:{state}"] += 1
    return counts


def profile_metric_snapshot(analysis):
    """Compact scalar baselines; do not persist evidence rows or credentials twice."""
    overview = (
        profile_overview_counts(analysis["profileScoreRows"])
        if "profileScoreRows" in analysis
        else None
    )
    if "profileSummary" in analysis:
        # Older compact baselines already retain the complete score rows.
        return {"overview": overview, **analysis["profileSummary"]}
    config = analysis.get("profileConfigurations") or {}
    return {
        "overview": overview,
        "rating": analysis.get(
            "profileRating", (analysis.get("summary") or {}).get("rating")
        ),
        "abilities": {
            r["key"]: {"score": r.get("score"), "charts": int(r.get("charts") or 0)}
            for r in (analysis.get("featureAbility") or {}).get("families", [])
        },
        "configurations": {
            **{
                k: config.get(k)
                for k in ("available", "version", "resourceHash", "algorithmVersion")
            },
            "cells": {r["key"]: r.get("score") for r in config.get("cells", [])},
        },
    }


def visible_metric_delta(before, after, digits=2):
    if before is None or after is None:
        return None
    try:
        before, after = float(before), float(after)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(before) and math.isfinite(after)):
        return None
    delta = round(round(after, digits) - round(before, digits), digits)
    return delta if delta else None


def _same_configuration_version(a, b):
    return (
        a.get("available")
        and b.get("available")
        and all(
            b.get(key) is not None and a.get(key) == b.get(key)
            for key in ("version", "resourceHash", "algorithmVersion")
        )
    )


def profile_metric_deltas(previous, current):
    old, new = profile_metric_snapshot(previous), profile_metric_snapshot(current)
    result = {
        "rating": visible_metric_delta(old["rating"], new["rating"], TOTAL_RT_DIGITS),
        "abilities": {},
        "configurations": {},
        "overview": {},
    }
    if old.get("overview") is not None and new.get("overview") is not None:
        result["overview"] = {
            key: count - old["overview"][key]
            for key, count in new["overview"].items()
            if key in old["overview"] and count != old["overview"][key]
        }
    for key, row in new["abilities"].items():
        before = old["abilities"].get(key)
        if before and before["charts"] >= 3 and row["charts"] >= 3:
            delta = visible_metric_delta(before["score"], row["score"])
            if delta is not None:
                result["abilities"][key] = delta
    a, b = old["configurations"], new["configurations"]
    if _same_configuration_version(a, b):
        for key, score in b["cells"].items():
            delta = visible_metric_delta(a["cells"].get(key), score)
            if delta is not None:
                result["configurations"][key] = delta
    return result


def _has_changes(changes):
    return bool(changes.get("items") or any((changes.get("metricDeltas") or {}).values()))


def add_profile_rating_changes(changes, previous, current, previous_scores=None):
    """Keep one batch of visible changes while advancing the comparison baseline."""
    changes = _compare_profile(changes, previous, current, previous_scores)
    if _has_changes(changes):
        if current.get("profileSyncedAt"):
            changes["changedAt"] = current["profileSyncedAt"]
        return changes
    if not changes["ratingBaseline"]:
        return changes

    last = previous.get("profileSyncChanges") or {}
    if not _has_changes(last):
        return changes

    # Missing scores and a fallback source's older rated snapshot can produce
    # no comparable delta. Never put an outdated score back on the image.
    def bests(profile):
        return {
            (row["id"], row["level"]): row.get("highScore")
            for row in profile.get("profileScoreRows", [])
        }

    if bests(previous) != bests(current):
        return changes
    changes["items"] = copy.deepcopy(last.get("items", []))
    if last.get("metricDeltas"):
        metrics = copy.deepcopy(last["metricDeltas"])
        old = profile_metric_snapshot(previous)
        new = profile_metric_snapshot(current)
        if not _same_configuration_version(old["configurations"], new["configurations"]):
            metrics["configurations"] = {}
        metrics["abilities"] = {
            key: value for key, value in metrics.get("abilities", {}).items()
            if new["abilities"].get(key, {}).get("charts", 0) >= 3
        }
        changes["metricDeltas"] = metrics
    changed_at = last.get("changedAt") or previous.get("profileSyncedAt")
    if changed_at and _has_changes(changes):
        changes["changedAt"] = changed_at
    return changes


def _compare_profile(changes, previous, current, previous_scores):
    """Compare player and aggregate scores under one isolated algorithm baseline."""
    changes = copy.deepcopy(changes)
    same_identity = (
        bool(previous)
        and changes["baseline"]
        and all(
            str((previous.get("meta") or {}).get(key) or "")
            == str(current["meta"].get(key) or "")
            for key in ("playerId", "server")
        )
        and previous.get("profileSource") == current["profileSource"]
    )
    compatible = same_identity and previous.get(
        "ratingAlgorithmVersion"
    ) == current.get("ratingAlgorithmVersion")
    changes["ratingModelChanged"] = bool(same_identity and not compatible)
    changes["ratingBaseline"] = bool(compatible)
    if not compatible:
        return changes
    changes["metricDeltas"] = profile_metric_deltas(previous, current)
    old = {(r["id"], r["level"]): r for r in previous.get("records", [])}
    old_scores = {
        (r["id"], r["level"]): r.get("highScore")
        for r in previous.get("profileScoreRows", [])
    }
    if previous_scores is not None:
        old_scores = {
            (r["song_no"], r["level"]): r.get("high_score") for r in previous_scores
        }
    scores = {
        (r["id"], r["level"]): r.get("highScore") for r in current["profileScoreRows"]
    }
    items = {(r["id"], r["level"]): r for r in changes["items"]}
    for row in current["records"]:
        key = (row["id"], row["level"])
        before = old.get(key)
        if before is None:
            continue
        values = {}
        for field, prefix, digits in (("rating", "rating", 2),):
            a, b = before.get(field), row.get(field)
            if a is None or b is None:
                continue
            try:
                a, b = float(a), float(b)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(a) and math.isfinite(b)):
                continue
            delta = round(round(b, digits) - round(a, digits), digits)
            if delta:
                values.update(
                    {
                        prefix + "Delta": delta,
                        "previous" + prefix.capitalize(): a,
                        field: b,
                    }
                )
        if not values:
            continue
        if key not in items:
            items[key] = {
                "id": row["id"],
                "level": row["level"],
                "title": row.get("title"),
                "previousScore": old_scores.get(key, before.get("highScore")),
                "highScore": scores.get(key),
                "delta": 0,
            }
        items[key].update(values)
    changes["items"] = sorted(
        items.values(),
        key=lambda r: (
            r["delta"] is None,
            -abs(r.get("ratingDelta") or 0),
            -abs(r["delta"] or 0),
            r["id"],
            r["level"],
        ),
    )
    return changes


def profile_rating_baseline(analysis):
    """Small player Rating baseline, isolated by account, server and source."""
    fields = ("id", "level", "title", "rating", "highScore")
    return {
        "meta": {key: analysis["meta"].get(key) for key in ("playerId", "server")},
        "profileSource": analysis["profileSource"],
        "profileSyncChanges": analysis.get("profileSyncChanges"),
        "ratingAlgorithmVersion": analysis.get("ratingAlgorithmVersion"),
        "profileScoreRows": analysis["profileScoreRows"],
        "records": [{key: r.get(key) for key in fields} for r in analysis["records"]],
        "profileSummary": profile_metric_snapshot(analysis),
    }


def build_profile_data(analysis, generated_at=None):
    generated_at = generated_at or datetime.now(timezone.utc)
    analysis = dict(analysis)
    # Ignore constant-change annotations left in a cache by the earlier UI.
    raw_changes = analysis.get("profileSyncChanges")
    if raw_changes is not None:
        changes = dict(raw_changes)
        changes["ratingBaseline"] = changes.get(
            "ratingBaseline", changes.get("valuesBaseline", False)
        )
        changes["items"] = [
            {
                k: v
                for k, v in row.items()
                if k not in ("constantDelta", "previousConstant", "aiConstant")
            }
            for row in changes.get("items") or []
            if row.get("delta") != 0 or row.get("ratingDelta")
        ]
        analysis["profileSyncChanges"] = changes
    records=[]
    for original_row in analysis.get('records') or []:
        if original_row.get('level') not in (4,5):continue
        value=float(original_row.get('rating') or 0)
        if not math.isfinite(value):continue
        row = dict(original_row)
        row['rating']=value
        constant = row.get('aiConstant') or row.get('constant')
        row['aiConstant']=float(constant) if constant is not None and math.isfinite(float(constant)) else None
        accuracy = float(row.get('accuracy') or 0)
        row['accuracy']=accuracy if math.isfinite(accuracy) else 0
        records.append(row)
    analysis['records']=unique_score_rows(records)
    meta=dict(analysis.get('meta') or {})
    meta.setdefault('playerId','未提供编号')
    analysis['meta']=meta
    summary=dict(analysis.get('summary') or {})
    summary.setdefault('rating',0)
    if analysis.get('profileRating') is not None:
        summary['rating'] = analysis['profileRating']
    analysis['summary']=summary
    families=(analysis.get('featureAbility') or {}).get('families') or []
    ranked=sorted((r for r in families if (r.get('charts') or 0)>=3),key=lambda r:r['score'],reverse=True)
    empty={'key':'chartPower','score':0,'charts':0}
    when=analysis.get('profileSyncedAt')
    if when:
        try:
            iso = when[:-1] + '+00:00' if isinstance(when, str) and when.endswith(('Z', 'z')) else when
            label='已同步 '+datetime.fromisoformat(iso).astimezone(timezone(timedelta(hours=8))).strftime('%Y.%m.%d %H:%M')
        except (ValueError,TypeError):label='同步时间未知'
    else:label='生成 '+generated_at.astimezone(timezone(timedelta(hours=8))).strftime('%Y.%m.%d %H:%M')
    configuration=analysis.get('profileConfigurations') or {'available':False,'bands':BANDS,'cells':[]}
    improvement=analysis.get('profileImprovement') or {'items':[],'targetName':'','targetRank':8}
    return {'analysis':analysis,'playerId':str(meta['playerId']),
            'serverLabel':{'cn':'国服','jp':'日服','unknown':'服务器未知'}.get(meta.get('server'),str(meta.get('server') or '服务器未知')) + (f" · {meta['provider']}" if meta.get('provider') else ''),
            'syncLabel':label,'footer':f'RTLink · AI v2 · {label}（北京时间）',
            'scoreRows':unique_score_rows(analysis.get('profileScoreRows',records)),
            'configurations':configuration,'improvement':improvement,
            'strongest':ranked[0] if ranked else empty,'weakest':ranked[-1] if ranked else empty,
            'history':analysis.get('configurationHistory') or []}
