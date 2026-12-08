"""Local Git contribution heatmap and per-desk provider token usage rollups.

Strictly read-only over local Git repositories and local Workbench state files:
no external network calls and no credential reads.
"""

import os
import subprocess
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import now

DEFAULT_DAILY_BUDGET = 250_000


def utc_today():
    return datetime.now(timezone.utc).date()


def _clean_git_env():
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"} or upper.startswith("GIT_CONFIG_"):
            del env[key]
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _git(repo: Path, *args):
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), *args],
            env=_clean_git_env(), capture_output=True, text=True, timeout=20,
            encoding="utf-8", errors="replace",
        )
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _collect_desks(config):
    """Collect unique desk definitions across configured projects."""
    desks = {}
    for pdata in config.get("projects", {}).values():
        for did, info in pdata.get("desks", {}).items():
            if did not in desks:
                desks[did] = {
                    "id": did,
                    "name": info.get("name", did),
                    "color": info.get("color", "#6a4cc2"),
                    "handle": info.get("handle", ""),
                }
    return desks


def _match_actor(author_name, author_email, desks, owner_label):
    low_name = (author_name or "").strip().casefold()
    low_email = (author_email or "").strip().casefold()
    for did, info in desks.items():
        handle = (info.get("handle") or "").casefold()
        name = (info.get("name") or "").casefold()
        if handle and (low_name == handle or handle in low_email):
            return did
        if name and (low_name == name or f"{did}[bot]" in low_email):
            return did
    if "[bot]" in low_name or "[bot]" in low_email:
        for did in desks:
            if did.casefold() in low_name or did.casefold() in low_email:
                return did
    owner_low = (owner_label or "").strip().casefold()
    if owner_low and owner_low != "you" and (low_name == owner_low or owner_low in low_email):
        return "owner"
    return "owner" if "[bot]" not in low_name and "[bot]" not in low_email else "other"


def contributions(config, weeks=20, today=None):
    """Build a GitHub-style daily commit grid across configured project workspaces."""
    weeks = max(4, min(int(weeks or 20), 52))
    end = today or date.today()
    days_since_sunday = (end.weekday() + 1) % 7
    start = end - timedelta(days=(weeks - 1) * 7 + days_since_sunday)
    since_arg = start.isoformat()

    desks = _collect_desks(config)
    owner_label = config.get("owner_label") or "You"

    repos = {}
    seen_commons = set()
    for pid, target in config.get("projects", {}).items():
        for info in target.get("desks", {}).values():
            ws = Path(info.get("workspace", ""))
            if not ws.is_dir():
                continue
            common = _git(ws, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
            if not common:
                continue
            resolved_common = Path(common).resolve()
            if resolved_common not in seen_commons:
                seen_commons.add(resolved_common)
                repos[pid] = ws.resolve()
                break

    counts = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    seen_shas = set()
    for pid, repo in repos.items():
        raw = _git(repo, "log", "--all", f"--since={since_arg}", "--date=short", "--format=%H|%ad|%an|%ae")
        for line in raw.splitlines():
            parts = line.split("|", 3)
            if len(parts) != 4:
                continue
            sha, day_str, name, email = parts
            if (pid, sha) in seen_shas:
                continue
            seen_shas.add((pid, sha))
            if day_str < since_arg or day_str > end.isoformat():
                continue
            actor = _match_actor(name, email, desks, owner_label)
            counts[day_str][actor][pid] += 1

    days = []
    totals_by_agent = defaultdict(int)
    totals_by_project = defaultdict(int)
    grand_total = 0
    cursor = start
    while cursor <= end:
        key = cursor.isoformat()
        day_actors = {}
        day_projects = defaultdict(int)
        day_matrix = {}
        day_total = 0
        for actor, proj_map in counts.get(key, {}).items():
            actor_sum = sum(proj_map.values())
            day_actors[actor] = actor_sum
            day_matrix[actor] = dict(proj_map)
            totals_by_agent[actor] += actor_sum
            day_total += actor_sum
            for pid, cnt in proj_map.items():
                day_projects[pid] += cnt
                totals_by_project[pid] += cnt
        grand_total += day_total
        days.append({
            "date": key,
            "total": day_total,
            "by_agent": day_actors,
            "by_project": dict(day_projects),
            "matrix": day_matrix,
        })
        cursor += timedelta(days=1)

    actors = list(desks.values())
    actors.append({"id": "owner", "name": owner_label, "color": "#6a4cc2", "handle": ""})

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "weeks": weeks,
        "projects": list(repos.keys()),
        "actors": actors,
        "days": days,
        "totals": {
            "all": grand_total,
            "by_agent": dict(totals_by_agent),
            "by_project": dict(totals_by_project),
        },
        "checked_at": now(),
    }


def record_usage(store, project, desk_id, usage, seconds=0):
    """Roll provider token counts into usage.json atomically (daily + active thread)."""
    if not isinstance(usage, dict):
        return None
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    think = int(usage.get("thinking_tokens") or 0)
    cache = int(usage.get("cache_read_tokens") or 0)
    total = int(usage.get("total_tokens") or (inp + out))
    if total <= 0 and inp <= 0 and out <= 0:
        return None
    day_key = now()[:10]
    tkey = f"{project}--{desk_id}"

    def mutate(doc):
        days = doc.setdefault("days", {})
        day_desks = days.setdefault(day_key, {})
        cur = day_desks.get(desk_id, {"turns": 0, "input_tokens": 0, "output_tokens": 0,
                                      "thinking_tokens": 0, "cache_read_tokens": 0,
                                      "total_tokens": 0, "seconds": 0})
        cur["turns"] += 1
        cur["input_tokens"] += inp
        cur["output_tokens"] += out
        cur["thinking_tokens"] += think
        cur["cache_read_tokens"] += cache
        cur["total_tokens"] += total
        cur["seconds"] += int(seconds or 0)
        day_desks[desk_id] = cur

        threads = doc.setdefault("threads", {})
        tcur = threads.get(tkey, {"turns": 0, "total_tokens": 0, "input_tokens": 0, "output_tokens": 0})
        tcur["turns"] += 1
        tcur["input_tokens"] += inp
        tcur["output_tokens"] += out
        tcur["total_tokens"] += total
        threads[tkey] = tcur

    store.update_json("usage", lambda: {"days": {}, "threads": {}}, mutate)
    return {"input_tokens": inp, "output_tokens": out, "thinking_tokens": think,
            "cache_read_tokens": cache, "total_tokens": total}


def reset_thread_usage(store, project, desk_id):
    tkey = f"{project}--{desk_id}"
    def mutate(doc):
        if tkey in doc.get("threads", {}):
            doc["threads"][tkey] = {"turns": 0, "total_tokens": 0, "input_tokens": 0, "output_tokens": 0}
    store.update_json("usage", lambda: {"days": {}, "threads": {}}, mutate)


def summarize_usage(config, store, project=None, budgets=None, today=None):
    """Return today, 7-day, and active-thread token usage per configured desk."""
    doc = store.read_json("usage", {"days": {}, "threads": {}})
    days = doc.get("days", {})
    threads = doc.get("threads", {})
    budgets = budgets if isinstance(budgets, dict) else {}
    ref = today or utc_today()
    today_key = ref.isoformat()
    week_keys = {(ref - timedelta(days=i)).isoformat() for i in range(7)}

    target_desks = (
        config.get("projects", {}).get(project, {}).get("desks")
        if project else _collect_desks(config)
    ) or {}

    summary = []
    for did, info in target_desks.items():
        t_row = days.get(today_key, {}).get(did, {})
        w_total = w_in = w_out = w_cache = w_turns = 0
        for dkey, per_desk in days.items():
            if dkey in week_keys and did in per_desk:
                row = per_desk[did]
                w_total += int(row.get("total_tokens") or 0)
                w_in += int(row.get("input_tokens") or 0)
                w_out += int(row.get("output_tokens") or 0)
                w_cache += int(row.get("cache_read_tokens") or 0)
                w_turns += int(row.get("turns") or 0)
        budget = int(budgets.get(did) or DEFAULT_DAILY_BUDGET)
        today_total = int(t_row.get("total_tokens") or 0)
        thread_row = threads.get(f"{project}--{did}", {}) if project else {}
        cache_pct = round((w_cache / w_in) * 100) if w_in > 0 else 0
        summary.append({
            "id": did,
            "name": info.get("name", did),
            "color": info.get("color", "#6a4cc2"),
            "budget": budget,
            "pct": min(100, round((today_total / budget) * 100)) if budget > 0 else 0,
            "today": {
                "turns": int(t_row.get("turns") or 0),
                "total_tokens": today_total,
                "input_tokens": int(t_row.get("input_tokens") or 0),
                "output_tokens": int(t_row.get("output_tokens") or 0),
                "cache_read_tokens": int(t_row.get("cache_read_tokens") or 0),
            },
            "week": {
                "turns": w_turns,
                "total_tokens": w_total,
                "input_tokens": w_in,
                "output_tokens": w_out,
                "cache_read_tokens": w_cache,
                "cache_pct": cache_pct,
            },
            "thread": {
                "turns": int(thread_row.get("turns") or 0),
                "total_tokens": int(thread_row.get("total_tokens") or 0),
            },
        })
    return {"date": today_key, "agents": summary, "checked_at": now()}
