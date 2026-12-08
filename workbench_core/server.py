"""Local-only Workbench HTTP server driven by workbench.toml (or built-in demo mode).

Binds strictly to 127.0.0.1. Write endpoints require a local Host header, a local
Origin header (when present), and the X-Workbench: 1 header. CI cards read
GitHub pull request and default-branch status directly through workforce_gateway.
"""

import json
import os
import re
import subprocess
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import assets, stats
from .adapters import ADAPTERS, MEETING_PREAMBLE
from .store import Store, now

STATIC = Path(__file__).resolve().parent / "static"
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}
CI_GOOD = {"success", "skipped", "neutral"}
NAME = re.compile(r"[\w-]{1,64}")
UI_GLOBAL = ("view", "reduced_motion", "project", "theme", "hidden_projects", "token_budgets", "sound")
UI_PER_PROJECT = ("open_agent", "pr_number", "meeting_attendees", "meeting_agenda", "asset_config")
MEETING_CONTEXT_LIMIT = 16
MEETING_MESSAGE_CHARS = 1200


class WorkbenchConfigError(ValueError):
    """Raised when a workbench.toml file is invalid."""


def _clean_git_env():
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"} or upper.startswith("GIT_CONFIG_"):
            del env[key]
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def git(workspace, *args, timeout=12):
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(workspace), *args],
            env=_clean_git_env(), capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def git_desk_summary(workspace, default_branch="main"):
    """Return compact local Git status for a desk without network calls."""
    ws = Path(workspace)
    summary = {
        "folder": ws.name,
        "branch": None,
        "head_sha": None,
        "detached": False,
        "dirty_count": 0,
        "ahead": 0,
        "behind": 0,
        "unpushed": 0,
    }
    if not ws.is_dir():
        return summary

    st = git(ws, "status", "--porcelain=v2", "--branch")
    upstream = None
    up_ahead = up_behind = None
    if st is not None:
        dirty = 0
        for line in st.splitlines():
            if line.startswith("# branch.oid "):
                oid = line[13:].strip()
                if oid != "(initial)":
                    summary["head_sha"] = oid
            elif line.startswith("# branch.head "):
                head = line[14:].strip()
                summary["detached"] = head == "(detached)"
                summary["branch"] = "HEAD" if summary["detached"] else head
            elif line.startswith("# branch.upstream "):
                upstream = line[18:].strip()
            elif line.startswith("# branch.ab "):
                parts = line[12:].strip().split()
                if len(parts) == 2:
                    try:
                        up_ahead = abs(int(parts[0]))
                        up_behind = abs(int(parts[1]))
                    except ValueError:
                        pass
            elif line and not line.startswith("#"):
                dirty += 1
        summary["dirty_count"] = dirty
    else:
        branch = git(ws, "rev-parse", "--abbrev-ref", "HEAD")
        summary["branch"] = branch
        summary["head_sha"] = git(ws, "rev-parse", "HEAD")
        summary["detached"] = branch == "HEAD"

    branch = summary["branch"]
    expected_default_up = f"origin/{default_branch}"
    if upstream == expected_default_up and up_ahead is not None and up_behind is not None:
        summary["ahead"] = up_ahead
        summary["behind"] = up_behind
    else:
        counts = git(ws, "rev-list", "--left-right", "--count", f"{expected_default_up}...HEAD")
        if counts:
            parts = counts.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                summary["behind"] = int(parts[0])
                summary["ahead"] = int(parts[1])

    if branch and branch not in ("HEAD", default_branch):
        expected_branch_up = f"origin/{branch}"
        if upstream == expected_branch_up and up_ahead is not None:
            summary["unpushed"] = up_ahead
        else:
            remote_ref = git(ws, "rev-parse", "--verify", f"refs/remotes/origin/{branch}")
            if remote_ref:
                unpushed_str = git(ws, "rev-list", "--count", f"origin/{branch}..HEAD")
                summary["unpushed"] = int(unpushed_str) if unpushed_str and unpushed_str.isdigit() else 0
            else:
                summary["unpushed"] = summary["ahead"]
    return summary


def inspect_desk_git(workspace, default_branch="main"):
    """Read-only branch status, diff stat, and recent commits for one desk."""
    ws = Path(workspace)
    if not ws.is_dir():
        return {"ok": False, "error": f"Workspace folder does not exist: {ws}"}
    branch = git(ws, "rev-parse", "--abbrev-ref", "HEAD") or "detached"
    status = git(ws, "status", "--short") or "(clean working tree)"
    diff_stat = git(ws, "diff", "--stat") or "(no unstaged diff)"
    recent = git(ws, "log", "-n", "8", "--oneline") or ""
    ahead = git(ws, "log", "-n", "8", "--oneline", f"origin/{default_branch}..HEAD") or ""
    return {
        "ok": True,
        "workspace": str(ws),
        "branch": branch,
        "status": status,
        "diff_stat": diff_stat,
        "ahead_commits": [line for line in ahead.splitlines() if line.strip()],
        "recent_commits": [line for line in recent.splitlines() if line.strip()],
    }


def match_cached_pr(branch, ci_data):
    """Match a desk's branch against cached PR reads for this project."""
    if not branch or branch == "HEAD":
        return None
    prs = dict((ci_data or {}).get("prs") or {})
    latest = (ci_data or {}).get("pr") or {}
    if latest.get("number"):
        prs.setdefault(str(latest["number"]), latest)
    for entry in prs.values():
        if (entry.get("head_branch") or "").casefold() == branch.casefold():
            state = "merged" if entry.get("merged") else ("draft" if entry.get("draft") else (entry.get("state") or "open"))
            return {
                "number": entry["number"],
                "state": state,
                "result": entry.get("result") or "unknown",
                "title": entry.get("title") or "",
                "head_sha": entry.get("head_sha") or "",
                "url": entry.get("url") or "",
                "checked_at": entry.get("checked_at"),
            }
    return None


def summarize_ci(runs, commit_status=None):
    runs = runs or []
    state = commit_status.get("state") if isinstance(commit_status, dict) else commit_status
    if any(r.get("status") != "completed" for r in runs) or state == "pending":
        return "pending"
    conclusions = [r.get("conclusion") for r in runs]
    if state in ("failure", "error") or any(c not in CI_GOOD for c in conclusions):
        return "failure"
    if any(c == "success" for c in conclusions) or state == "success":
        return "success"
    return "none"


def demo_config(workspace=None):
    """Built-in starter configuration for first-run or --demo launches."""
    ws = str(Path(workspace or ".").resolve())
    return {
        "title": "Workforce Workbench",
        "owner_label": "You",
        "demo_mode": True,
        "projects": {
            "demo": {
                "repository": "example-org/example-repo",
                "default_branch": "main",
                "gateway_config": None,
                "gateway_profile": None,
                "assets": None,
                "desks": {
                    "builder": {
                        "name": "Builder", "label": "Demo CLI", "adapter": "demo",
                        "role": "Feature implementation and tests", "workspace": ws, "color": "#2e8b57",
                    },
                    "reviewer": {
                        "name": "Reviewer", "label": "Demo CLI", "adapter": "demo",
                        "role": "Architecture review and planning", "workspace": ws, "color": "#b8734b",
                    },
                    "helper": {
                        "name": "Helper", "label": "Stand-in", "adapter": "stand-in",
                        "role": "Configure a CLI adapter in workbench.local.toml", "workspace": ws, "color": "#4f74c2",
                    },
                },
            }
        },
    }


def load_workbench_config(path: Path, gateway_config=None, gateway_profile=None):
    """Read and validate workbench.toml relative to its containing folder."""
    path = Path(path).resolve()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise WorkbenchConfigError(f"Could not read workbench config {path}: {error}") from error
    base = path.parent
    wb = raw.get("workbench", {}) if isinstance(raw.get("workbench"), dict) else {}
    raw_projects = raw.get("projects")
    if not isinstance(raw_projects, dict) or not raw_projects:
        raise WorkbenchConfigError("workbench config must define at least one [projects.<name>] table.")
    projects = {}
    for pid, pdata in raw_projects.items():
        if not isinstance(pid, str) or not NAME.fullmatch(pid) or not isinstance(pdata, dict):
            raise WorkbenchConfigError(f"Invalid project name or table: {pid!r}")
        raw_desks = pdata.get("desks")
        if not isinstance(raw_desks, dict) or not raw_desks:
            continue
        desks = {}
        for did, ddata in raw_desks.items():
            if not isinstance(did, str) or not NAME.fullmatch(did) or not isinstance(ddata, dict):
                raise WorkbenchConfigError(f"Invalid desk '{did}' in project '{pid}'.")
            adapter = str(ddata.get("adapter", "stand-in")).strip().lower()
            if adapter not in ADAPTERS:
                raise WorkbenchConfigError(f"Unknown adapter '{adapter}' for desk '{did}'.")
            ws_raw = ddata.get("workspace", ".")
            ws_path = Path(ws_raw)
            if not ws_path.is_absolute():
                ws_path = (base / ws_path).resolve()
            desks[did] = {
                "name": str(ddata.get("name") or did),
                "label": str(ddata.get("label") or adapter),
                "adapter": adapter,
                "role": str(ddata.get("role") or ""),
                "workspace": str(ws_path),
                "color": str(ddata.get("color") or "#5b6d92"),
            }
        if not desks:
            continue
        gw_cfg = pdata.get("gateway_config") or (str(gateway_config) if gateway_config else None)
        if gw_cfg:
            gw_path = Path(gw_cfg)
            if not gw_path.is_absolute():
                gw_path = (base / gw_path).resolve()
            gw_cfg = str(gw_path)
        asset_cfg = None
        if isinstance(pdata.get("assets"), dict):
            try:
                asset_cfg = assets.validate_asset_config(pdata["assets"])
            except assets.AssetError as error:
                raise WorkbenchConfigError(f"Invalid [projects.{pid}.assets]: {error}") from error
        projects[pid] = {
            "repository": str(pdata.get("repository") or pid),
            "default_branch": str(pdata.get("default_branch") or "main"),
            "gateway_config": gw_cfg,
            "gateway_profile": pdata.get("gateway_profile") or gateway_profile,
            "assets": asset_cfg,
            "desks": desks,
        }
    if not projects:
        raise WorkbenchConfigError("No project in workbench config defines any desks.")
    state_raw = wb.get("state_dir")
    state_dir = None
    if state_raw:
        sp = Path(state_raw)
        state_dir = str(sp if sp.is_absolute() else (base / sp).resolve())
    return {
        "title": str(wb.get("title") or "Workforce Workbench"),
        "owner_label": str(wb.get("owner_label") or "You"),
        "state_dir": state_dir,
        "demo_mode": False,
        "projects": projects,
    }


def default_state_dir():
    return Path.cwd() / ".workbench-state"


def default_backup_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME") or str(Path.home())
    return Path(base) / "WorkforceGateway" / "Workbench" / "backups"


class ProjectDesks:
    """The desks, conversations, assets, setup checks, and CI cards of one configured project."""

    def __init__(self, bench, project):
        self.bench, self.project = bench, project
        self._roundtable_lock = threading.Lock()
        self.roundtable_active = False
        self.active_speaker = None
        self._assets_cache = None
        target = bench.config["projects"][project]
        self.adapters = {}
        for desk_id, info in target["desks"].items():
            kind = bench.adapter_overrides.get(desk_id, info["adapter"])
            self.adapters[desk_id] = ADAPTERS[kind](
                project, desk_id, info, info["workspace"], bench.store,
                context_fn=self.asset_preamble_hint,
            )
            self.adapters[desk_id].recover()

    def worktree_sources(self):
        target = self.bench.config["projects"][self.project]
        return [
            {
                "source": desk_id,
                "label": info["name"],
                "color": info["color"],
                "path": Path(info["workspace"]),
            }
            for desk_id, info in target["desks"].items()
        ]

    def asset_config(self):
        target = self.bench.config["projects"][self.project]
        return assets.resolve_asset_config(target, self.bench.ui(self.project), self.worktree_sources())

    def asset_preamble_hint(self):
        return assets.format_asset_preamble_hint(self.asset_config())

    def list_assets(self, fresh=False):
        now_m = time.monotonic()
        if not fresh and self._assets_cache and (now_m - self._assets_cache[0]) < 3.0:
            return self._assets_cache[1]
        data = assets.list_project_assets(self.worktree_sources(), self.asset_config())
        self._assets_cache = (now_m, data)
        return data

    def invalidate_assets_cache(self):
        self._assets_cache = None

    def asset_detail(self, source, rel_path):
        return assets.inspect_asset_detail(self.worktree_sources(), source, rel_path, self.asset_config())

    def asset_raw(self, source, rel_path):
        _, _, full, _ = assets.resolve_worktree_file(
            self.worktree_sources(), source, rel_path, set(assets.IMAGE_TYPES),
        )
        return full, assets.IMAGE_TYPES[full.suffix.lower()]

    def audit_asset(self, source, rel_path, compare_source=None, compare_path=None):
        return assets.audit_asset(
            self.worktree_sources(), source, rel_path,
            compare_source=compare_source, compare_path=compare_path,
        )

    def inspect_git(self, desk_id):
        target = self.bench.config["projects"][self.project]
        return inspect_desk_git(target["desks"][desk_id]["workspace"], target["default_branch"])

    def desks(self):
        target = self.bench.config["projects"][self.project]
        default_branch = target["default_branch"]
        desk_ids = list(self.adapters.keys())
        if len(desk_ids) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(desk_ids))) as pool:
                results = list(pool.map(
                    lambda d: git_desk_summary(target["desks"][d]["workspace"], default_branch),
                    desk_ids,
                ))
            summaries = dict(zip(desk_ids, results))
        else:
            summaries = {d: git_desk_summary(target["desks"][d]["workspace"], default_branch) for d in desk_ids}

        ci_data = self.bench.ci(self.project)
        desks = []
        for desk_id, adapter in self.adapters.items():
            info = target["desks"][desk_id]
            s = summaries[desk_id]
            pr = match_cached_pr(s["branch"], ci_data)
            unpushed = s["unpushed"]
            if pr and pr.get("head_sha") and s.get("head_sha") == pr["head_sha"]:
                unpushed = 0
            desks.append({
                "id": desk_id,
                "name": info["name"],
                "label": info["label"],
                "color": info["color"],
                "role": info["role"],
                "workspace": info["workspace"],
                "folder": s["folder"],
                "branch": s["branch"],
                "detached": s["detached"],
                "dirty_count": s["dirty_count"],
                "ahead": s["ahead"],
                "behind": s["behind"],
                "unpushed": unpushed,
                "pr": pr,
                "checked_at": now(),
                "adapter": adapter.kind,
                "status": adapter.status(),
            })
        return {
            "project": self.project,
            "repository": target["repository"],
            "default_branch": default_branch,
            "has_gateway": bool(target.get("gateway_config")),
            "desks": desks,
            "latest": self.latest_ids(),
        }

    def latest_ids(self):
        ids = {}
        for key in (*self.adapters.keys(), "meeting"):
            msgs = self.bench.store.messages(self.project, key)
            ids[key] = msgs[-1]["id"] if msgs else 0
        return ids

    def setup_check(self, desk_id):
        target = self.bench.config["projects"][self.project]
        info = target["desks"][desk_id]
        st = self.adapters[desk_id].status()
        conn = st.get("connection", "stand-in")
        if conn in ("connected", "ready", "demo"):
            cli_pill = {"id": "cli", "label": "CLI", "level": "ok", "detail": st.get("detail") or conn}
        elif conn == "stand-in":
            cli_pill = {"id": "cli", "label": "CLI", "level": "warn", "detail": st.get("detail") or "Stand-in"}
        else:
            cli_pill = {"id": "cli", "label": "CLI", "level": "bad", "detail": st.get("detail") or "Disconnected"}

        ws = Path(info["workspace"])
        is_repo = ws.is_dir() and git(ws, "rev-parse", "--is-inside-work-tree") == "true"
        if not is_repo:
            wt_pill = {"id": "workspace", "label": "Workspace", "level": "bad", "detail": f"Not a Git repo: {ws}"}
            git_pill = {"id": "git", "label": "Git ID", "level": "bad", "detail": "Workspace unavailable"}
        else:
            dirty = [line for line in (git(ws, "status", "--short") or "").splitlines() if line.strip()]
            branch = git(ws, "rev-parse", "--abbrev-ref", "HEAD") or "detached"
            wt_pill = (
                {"id": "workspace", "label": "Workspace", "level": "warn",
                 "detail": f"{branch} · {len(dirty)} uncommitted change(s)"}
                if dirty else
                {"id": "workspace", "label": "Workspace", "level": "ok", "detail": f"{branch} · clean"}
            )
            author = git(ws, "var", "GIT_AUTHOR_IDENT") or ""
            short_author = author.split(">")[0] + ">" if ">" in author else author
            git_pill = (
                {"id": "git", "label": "Git ID", "level": "ok", "detail": short_author}
                if short_author else
                {"id": "git", "label": "Git ID", "level": "warn", "detail": "Git author not configured"}
            )

        gw_cfg = target.get("gateway_config")
        if not gw_cfg:
            gw_pill = {"id": "gateway", "label": "CI gateway", "level": "warn",
                       "detail": "Optional: set gateway_config in workbench.local.toml for live CI cards"}
        elif Path(gw_cfg).is_file():
            gw_pill = {"id": "gateway", "label": "CI gateway", "level": "ok",
                       "detail": f"Profile {target.get('gateway_profile') or 'default'} ready"}
        else:
            gw_pill = {"id": "gateway", "label": "CI gateway", "level": "bad",
                       "detail": f"Missing gateway config: {gw_cfg}"}

        return {"desk": desk_id, "project": self.project,
                "pills": [cli_pill, wt_pill, git_pill, gw_pill], "checked_at": now()}

    # Meeting room --------------------------------------------------------
    def meeting_attendees(self, requested=None):
        valid = list(self.adapters.keys())
        if requested is not None:
            chosen = [a for a in requested if a in self.adapters]
        else:
            saved = self.bench.ui(self.project).get("meeting_attendees")
            chosen = [a for a in saved if a in self.adapters] if isinstance(saved, list) else []
        if not chosen:
            live = [a for a, ad in self.adapters.items() if ad.kind != "stand-in"]
            chosen = live or valid
        return chosen

    def meeting_status(self, after=0):
        return {
            "messages": self.bench.store.messages(self.project, "meeting", after),
            "working": {a: ad.working for a, ad in self.adapters.items()},
            "attendees": self.meeting_attendees(),
            "agenda": self.bench.ui(self.project).get("meeting_agenda") or "",
            "roundtable": self.roundtable_active,
            "active_speaker": self.active_speaker,
        }

    def _meeting_transcript(self):
        recent = self.bench.store.messages(self.project, "meeting")[-MEETING_CONTEXT_LIMIT:]
        lines = []
        for item in recent:
            if item.get("role") == "system":
                continue
            speaker = (
                self.bench.config["owner_label"] if item.get("role") == "user"
                else item.get("speaker_name") or item.get("speaker") or "Desk"
            )
            body = (item.get("text") or "").strip()
            if len(body) > MEETING_MESSAGE_CHARS:
                body = body[:MEETING_MESSAGE_CHARS] + " […]"
            lines.append(f"{speaker}: {body}")
        return "\n".join(lines) or "(no earlier messages)"

    def _build_meeting_prompt(self, desk_id, seated, instruction):
        adapter = self.adapters[desk_id]
        attendee_names = ", ".join(self.adapters[a].identity["name"] for a in seated)
        agenda = (self.bench.ui(self.project).get("meeting_agenda") or "").strip()
        agenda_line = (f"Meeting agenda: {agenda}. " if agenda else "") + self.asset_preamble_hint()
        return MEETING_PREAMBLE.format(
            name=adapter.identity["name"],
            role=adapter.identity.get("role") or adapter.identity.get("label", "Assistant"),
            project=self.project,
            attendees=attendee_names,
            agenda_line=agenda_line,
            transcript=self._meeting_transcript(),
            instruction=instruction,
        )

    def send_meeting(self, text, attendees=None):
        if self.roundtable_active:
            return None, "A roundtable discussion turn is already in progress."
        seated = self.meeting_attendees(attendees)
        if not seated:
            return None, "Choose at least one desk to sit at the meeting table."
        mentions = {m.lower() for m in re.findall(r"@([a-zA-Z0-9_-]+)", text)}
        targets = [a for a in seated if a.lower() in mentions] if mentions else list(seated)
        if not targets:
            targets = list(seated)
        busy = [self.adapters[a].identity["name"] for a in targets if self.adapters[a].working]
        if busy:
            return None, f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} still replying."
        self.bench.save_ui(self.project, {"meeting_attendees": seated})
        self.bench.store.append(self.project, "meeting", "user", text, attendees=targets)
        for desk_id in targets:
            prompt = self._build_meeting_prompt(desk_id, seated, "Respond to the latest message.")
            error = self.adapters[desk_id].send_meeting(prompt)
            if error:
                self.bench.store.append(self.project, "meeting", "system", error,
                                        speaker=desk_id, speaker_name=self.adapters[desk_id].identity["name"])
        return targets, None

    def discuss_round(self, attendees=None):
        """Run one sequential brainstorming round across seated live desks."""
        seated = self.meeting_attendees(attendees)
        live = [a for a in seated if self.adapters[a].kind != "stand-in"]
        if len(live) < 2:
            return None, "Seat at least two live desks to run a roundtable discussion."
        if not self._roundtable_lock.acquire(blocking=False):
            return None, "A roundtable discussion turn is already in progress."
        busy = [self.adapters[a].identity["name"] for a in live if self.adapters[a].working]
        if busy:
            self._roundtable_lock.release()
            return None, f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} still replying."
        self.bench.save_ui(self.project, {"meeting_attendees": seated})
        self.roundtable_active = True
        names = ", ".join(self.adapters[a].identity["name"] for a in live)
        self.bench.store.append(self.project, "meeting", "system", f"Roundtable discussion (1 round): {names}.")

        def run_sequence():
            try:
                for desk_id in live:
                    self.active_speaker = desk_id
                    done = threading.Event()
                    prompt = self._build_meeting_prompt(
                        desk_id, seated,
                        "Build on or constructively challenge the other attendees' latest points in this "
                        "brainstorming round. Keep it concise (3–6 sentences) and hand the floor onward.",
                    )
                    error = self.adapters[desk_id].send_meeting(prompt, on_done=done.set)
                    if error:
                        self.bench.store.append(self.project, "meeting", "system", error,
                                                speaker=desk_id, speaker_name=self.adapters[desk_id].identity["name"])
                    else:
                        done.wait(timeout=620)
            finally:
                self.active_speaker = None
                self.roundtable_active = False
                self._roundtable_lock.release()

        threading.Thread(target=run_sequence, daemon=True).start()
        return live, None

    def summarize_meeting(self, attendees=None):
        """Ask the first seated live desk to summarize agreed points and next steps."""
        if self.roundtable_active:
            return None, "Wait for the roundtable turn to finish before summarizing."
        seated = self.meeting_attendees(attendees)
        live = [a for a in seated if self.adapters[a].kind != "stand-in"]
        if not live:
            return None, "Seat at least one live desk to summarize the meeting."
        desk_id = live[0]
        if self.adapters[desk_id].working:
            return None, f"{self.adapters[desk_id].identity['name']} is still replying."
        self.bench.store.append(self.project, "meeting", "system",
                                f"Requested meeting summary from {self.adapters[desk_id].identity['name']}.")
        prompt = self._build_meeting_prompt(
            desk_id, seated,
            "Summarize this meeting briefly in Markdown with three short sections: "
            "**Agreed**, **Open questions**, and **Suggested next steps**.",
        )
        error = self.adapters[desk_id].send_meeting(prompt)
        return (None, error) if error else (desk_id, None)

    # CI via workforce_gateway (read-only) --------------------------------
    def refresh_pr(self, number):
        ci = self.bench.ci(self.project)
        data, error = self.bench.gateway_read(self.project, "pr", number)
        if error:
            entry = {**ci.get("pr", {}), "error": error, "error_at": now()}
        else:
            runs = data.get("check_runs", [])
            entry = {
                "number": data["number"], "title": data.get("title"), "url": data.get("url"),
                "state": data.get("state"), "merged": data.get("merged"),
                "draft": bool(data.get("draft")),
                "head_branch": data.get("head_branch"), "base_branch": data.get("base_branch"),
                "head_sha": data.get("head_sha"),
                "result": summarize_ci(runs, data.get("commit_status")),
                "runs": runs,
                "checked_at": now(), "error": None,
            }
            ci.setdefault("prs", {})[str(data["number"])] = entry
        ci["pr"] = entry
        return self.bench.save_ci(self.project, ci)

    def refresh_default(self):
        ci = self.bench.ci(self.project)
        data, error = self.bench.gateway_read(self.project, "ci")
        previous = ci.get("master", {}) if ci.get("master", {}).get("live") else {}
        if error:
            entry = {**previous, "live": bool(previous), "error": error, "error_at": now()}
        else:
            runs = data.get("check_runs", [])
            entry = {
                "live": True, "branch": data["branch"], "head_sha": data["head_sha"],
                "url": data.get("url"),
                "result": summarize_ci(runs, data.get("commit_status")),
                "runs": runs,
                "checked_at": now(), "error": None,
            }
        ci["master"] = entry
        return self.bench.save_ci(self.project, ci)


class Workbench:
    def __init__(self, config, state_dir, adapter_overrides=None, gateway_factory=None):
        self.config = config
        self.store = Store(Path(state_dir))
        self.adapter_overrides = adapter_overrides or {}
        self.gateway_factory = gateway_factory
        self._lock = threading.Lock()
        self._projects = {}
        self._contrib_cache = {}
        self.default_project = self.projects()[0]

    def projects(self):
        return list(self.config["projects"].keys())

    def project(self, name):
        if not name:
            last = self.store.read_json("ui", {}).get("project")
            name = last if last in self.projects() else self.default_project
        if not isinstance(name, str) or not NAME.fullmatch(name) or name not in self.projects():
            return None
        with self._lock:
            if name not in self._projects:
                self._projects[name] = ProjectDesks(self, name)
            return self._projects[name]

    def usage_stats(self, project):
        budgets = self.store.read_json("ui", {}).get("token_budgets") or {}
        return stats.summarize_usage(self.config, self.store, project=project, budgets=budgets)

    def contribution_stats(self, weeks=20, fresh=False):
        weeks = max(4, min(int(weeks or 20), 52))
        now_m = time.monotonic()
        cached = self._contrib_cache.get(weeks)
        if not fresh and cached and (now_m - cached[0]) < 10.0:
            return cached[1]
        data = stats.contributions(self.config, weeks=weeks)
        self._contrib_cache[weeks] = (now_m, data)
        return data

    def ui(self, project):
        ui = self.store.read_json("ui", {})
        flat = {key: ui[key] for key in UI_GLOBAL if key in ui}
        return {**flat, **ui.get("projects", {}).get(project, {})}

    def save_ui(self, project, changes):
        def mutate(ui):
            mine = ui.setdefault("projects", {}).setdefault(project, {})
            for key, value in changes.items():
                if key in UI_PER_PROJECT:
                    mine[key] = value
                elif key in UI_GLOBAL:
                    ui[key] = value
        self.store.update_json("ui", dict, mutate)
        if "asset_config" in changes and project in self._projects:
            self._projects[project].invalidate_assets_cache()
        return self.ui(project)

    def ci(self, project):
        ci = self.store.read_json("ci", {}).get("projects", {}).get(project, {})
        ci.setdefault("master", {"live": False})
        return ci

    def save_ci(self, project, value):
        def mutate(ci):
            ci.setdefault("projects", {})[project] = value
        self.store.update_json("ci", dict, mutate)
        return value

    def gateway_read(self, project, kind, number=None):
        target = self.config["projects"][project]
        cfg_path = target.get("gateway_config")
        profile = target.get("gateway_profile")
        if not cfg_path:
            return None, "Set gateway_config in workbench.local.toml to enable live GitHub CI cards."
        try:
            if self.gateway_factory:
                gw = self.gateway_factory(Path(cfg_path), profile)
            else:
                import workforce_gateway
                gw = workforce_gateway.GitHub(workforce_gateway.read_config(Path(cfg_path), profile))
            data = gw.pull_request(int(number)) if kind == "pr" else gw.default_branch_status()
            return data, None
        except Exception as error:
            return None, str(error) or "Gateway CI read failed."

    def state(self, name):
        desks = self.project(name)
        return {
            **desks.desks(),
            "title": self.config["title"],
            "owner_label": self.config["owner_label"],
            "demo_mode": bool(self.config.get("demo_mode")),
            "projects": self.projects(),
            "ui": self.ui(desks.project),
            "ci": self.ci(desks.project),
        }


class Handler(BaseHTTPRequestHandler):
    bench: Workbench = None
    port = 8765

    def log_message(self, *args):
        pass

    def _allowed(self, write=False):
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if self.headers.get("Host") not in hosts:
            return False
        if write:
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in hosts}:
                return False
            if self.headers.get("X-Workbench") != "1":
                return False
        return True

    def _write_bytes(self, body: bytes):
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, value, code=200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_bytes(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 256_000:
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return None
        return body if isinstance(body, dict) else None

    def do_GET(self):
        if not self._allowed():
            return self._json({"error": "forbidden"}, 403)
        url = urlparse(self.path)
        query = parse_qs(url.query)
        bench = self.bench
        if url.path == "/api/health":
            return self._json({"ok": True})
        if url.path.startswith("/api/"):
            desks = bench.project(query.get("project", [None])[0])
            if desks is None:
                return self._json({"error": "Unknown project."}, 404)
            if url.path == "/api/state":
                return self._json(bench.state(desks.project))
            if url.path == "/api/meeting":
                after = int(query.get("after", ["0"])[0] or 0)
                return self._json(desks.meeting_status(after))
            if url.path == "/api/stats/usage":
                return self._json(bench.usage_stats(desks.project))
            if url.path == "/api/stats/contributions":
                weeks = query.get("weeks", ["20"])[0]
                fresh = query.get("fresh", ["0"])[0] == "1"
                return self._json(bench.contribution_stats(int(weeks) if weeks.isdigit() else 20, fresh=fresh))
            if url.path == "/api/assets":
                fresh = query.get("fresh", ["0"])[0] == "1"
                return self._json(desks.list_assets(fresh=fresh))
            if url.path == "/api/assets/detail":
                source = query.get("source", [""])[0]
                rel = query.get("path", [""])[0]
                try:
                    return self._json(desks.asset_detail(source, rel))
                except assets.AssetError as problem:
                    return self._json({"error": str(problem)}, 404)
            if url.path == "/api/assets/raw":
                source = query.get("source", [""])[0]
                rel = query.get("path", [""])[0]
                try:
                    full, mime = desks.asset_raw(source, rel)
                    raw = full.read_bytes()
                except (assets.AssetError, OSError) as problem:
                    return self._json({"error": str(problem)}, 404)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                return self._write_bytes(raw)
            match = re.fullmatch(r"/api/desks/(\w+)/git", url.path)
            if match and match.group(1) in desks.adapters:
                return self._json(desks.inspect_git(match.group(1)))
            match = re.fullmatch(r"/api/setup-check/(\w+)", url.path)
            if match and match.group(1) in desks.adapters:
                return self._json(desks.setup_check(match.group(1)))
            match = re.fullmatch(r"/api/conversations/(\w+)", url.path)
            if match and match.group(1) in desks.adapters:
                after = int(query.get("after", ["0"])[0] or 0)
                desk_id = match.group(1)
                return self._json({
                    "messages": bench.store.messages(desks.project, desk_id, after),
                    "status": desks.adapters[desk_id].status(),
                })
            return self._json({"error": "not found"}, 404)
        name = "app.html" if url.path in ("/", "/index.html") else url.path.lstrip("/")
        path = (STATIC / name).resolve()
        if STATIC in path.parents and path.is_file() and path.suffix in TYPES:
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", TYPES[path.suffix])
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self._write_bytes(body)
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._allowed(write=True):
            return self._json({"error": "forbidden"}, 403)
        body = self._body()
        if body is None:
            return self._json({"error": "bad request"}, 400)
        bench, path = self.bench, urlparse(self.path).path
        if path == "/api/server/shutdown":
            self._json({"ok": True, "message": "Workbench server is stopping."})
            threading.Timer(0.15, self.server.shutdown).start()
            return
        desks = bench.project(body.get("project"))
        if desks is None:
            return self._json({"error": "Unknown project."}, 404)
        match = re.fullmatch(r"/api/conversations/(\w+)", path)
        if match and match.group(1) in desks.adapters:
            text = str(body.get("text", "")).strip()
            if not text or len(text) > 8000:
                return self._json({"error": "Write a message up to 8,000 characters."}, 400)
            error = desks.adapters[match.group(1)].send(text)
            return self._json({"error": error} if error else {"ok": True}, 409 if error else 200)
        match = re.fullmatch(r"/api/conversations/(\w+)/reset", path)
        if match and match.group(1) in desks.adapters:
            error = desks.adapters[match.group(1)].reset_thread()
            return self._json({"error": error} if error else {"ok": True}, 409 if error else 200)
        if path == "/api/meeting":
            text = str(body.get("text", "")).strip()
            if not text or len(text) > 8000:
                return self._json({"error": "Write a message up to 8,000 characters."}, 400)
            attendees = body.get("attendees")
            if attendees is not None and not isinstance(attendees, list):
                return self._json({"error": "Attendees must be a list of desk ids."}, 400)
            targets, error = desks.send_meeting(text, attendees)
            return self._json({"error": error} if error else {"ok": True, "targets": targets}, 409 if error else 200)
        if path == "/api/meeting/discuss":
            attendees = body.get("attendees")
            if attendees is not None and not isinstance(attendees, list):
                return self._json({"error": "Attendees must be a list of desk ids."}, 400)
            targets, error = desks.discuss_round(attendees)
            return self._json({"error": error} if error else {"ok": True, "targets": targets}, 409 if error else 200)
        if path == "/api/meeting/summarize":
            attendees = body.get("attendees")
            if attendees is not None and not isinstance(attendees, list):
                return self._json({"error": "Attendees must be a list of desk ids."}, 400)
            speaker, error = desks.summarize_meeting(attendees)
            return self._json({"error": error} if error else {"ok": True, "speaker": speaker}, 409 if error else 200)
        if path == "/api/assets/audit":
            try:
                return self._json(desks.audit_asset(
                    body.get("source"), body.get("path"),
                    compare_source=body.get("compare_source"),
                    compare_path=body.get("compare_path"),
                ))
            except assets.AssetError as problem:
                return self._json({"error": str(problem)}, 400)
        if path == "/api/ui":
            changes = {k: v for k, v in body.items() if k in UI_GLOBAL + UI_PER_PROJECT}
            if "project" in changes and bench.project(changes["project"]) is None:
                return self._json({"error": "Unknown project."}, 404)
            if "theme" in changes and changes["theme"] not in ("auto", "light", "dark"):
                return self._json({"error": "Theme must be auto, light, or dark."}, 400)
            if "hidden_projects" in changes:
                if not isinstance(changes["hidden_projects"], list):
                    return self._json({"error": "hidden_projects must be a list."}, 400)
                changes["hidden_projects"] = [p for p in changes["hidden_projects"] if p in bench.projects()]
            if "token_budgets" in changes:
                if not isinstance(changes["token_budgets"], dict):
                    return self._json({"error": "token_budgets must be an object."}, 400)
                all_desks = set()
                for p in bench.config["projects"].values():
                    all_desks.update(p.get("desks", {}).keys())
                cleaned = {}
                for did, val in changes["token_budgets"].items():
                    if did in all_desks and isinstance(val, int) and 1000 <= val <= 50_000_000:
                        cleaned[did] = val
                changes["token_budgets"] = cleaned
            if "asset_config" in changes:
                try:
                    changes["asset_config"] = assets.validate_asset_config(changes["asset_config"])
                except assets.AssetError as problem:
                    return self._json({"error": str(problem)}, 400)
            return self._json(bench.save_ui(desks.project, changes))
        if path == "/api/ci/pr":
            number = body.get("number")
            if not str(number).isdigit():
                return self._json({"error": "Enter a numeric PR number."}, 400)
            return self._json(desks.refresh_pr(int(number)))
        if path == "/api/ci/master":
            return self._json(desks.refresh_default())
        return self._json({"error": "not found"}, 404)


def run_workbench(workbench_config=None, gateway_config=None, gateway_profile=None,
                  port=8765, state_dir=None, backup_dir=None, demo=False, adapter_overrides=None):
    """Start the local Workbench HTTP server."""
    if demo or not workbench_config or not Path(workbench_config).is_file():
        config = demo_config()
    else:
        config = load_workbench_config(Path(workbench_config), gateway_config, gateway_profile)
    resolved_state = Path(state_dir or config.get("state_dir") or default_state_dir())
    if backup_dir and str(backup_dir).lower() != "off":
        try:
            copied = Store(resolved_state).backup(Path(backup_dir))
            print(f"State backed up to {copied}" if copied else "Today's state backup already exists.")
        except OSError as problem:
            print(f"State backup failed: {problem}")
    bench = Workbench(config, resolved_state, adapter_overrides=adapter_overrides)
    handler = type("WorkbenchHandler", (Handler,), {"bench": bench, "port": port})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    mode = " (demo mode)" if config.get("demo_mode") else ""
    print(f"Workbench on http://127.0.0.1:{port}/{mode}  (projects: {', '.join(bench.projects())}; Ctrl+C stops)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
