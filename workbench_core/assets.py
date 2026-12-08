"""Read-only multi-workspace asset gallery, header/pixel inspector, and metadata auditor.

Scans configured per-project relative asset folders (e.g. `assets/drafts`, `assets/final`)
across configured desk workspaces:
- Zero writes to repository files; strict path-containment and CSP headers on raw image bytes.
- Pure-stdlib dimension, alpha, C2PA/generator-metadata, and 8-bit PNG pixel/seam analyzer.
- Pairs artwork with companion `.md` / `.json` / `.toml` / `.txt` draft briefs.
"""

import hashlib
import os
import re
import struct
import subprocess
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

IMAGE_TYPES = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}
BRIEF_EXTS = (".md", ".json", ".toml", ".txt", ".yaml", ".yml")
FORBIDDEN_SEGMENTS = {
    ".git", "handoffs", "credentials", "node_modules", "__pycache__",
    ".claude", ".codex", ".gemini", ".workbench-state",
}
DEFAULT_ROOTS = ["assets/drafts", "assets/audited-sources", "assets/final"]
DEFAULT_CATEGORIES = ["sprites", "cards", "tilesets"]
MAX_SCAN_ASSETS = 600
MAX_BRIEF_CHARS = 24_000
MAX_PNG_PIXELS = 4_200_000


class AssetError(Exception):
    pass


def _clean_git_env():
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"} or upper.startswith("GIT_CONFIG_"):
            del env[key]
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def sanitize_rel_dir(raw):
    """Validate and normalize a repo-relative directory path (POSIX slashes, no traversal)."""
    s = str(raw or "").strip().replace("\\", "/").strip("/")
    if not s:
        raise AssetError("Asset folder path cannot be empty.")
    if ":" in s or s.startswith("/") or ".." in s.split("/"):
        raise AssetError(f"Asset folder must be a safe relative path inside the workspace: {raw}")
    if any(seg.lower() in FORBIDDEN_SEGMENTS for seg in s.split("/")):
        raise AssetError(f"Asset folder cannot point inside restricted directory: {raw}")
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,160}", s):
        raise AssetError(f"Asset folder contains unsupported characters: {raw}")
    return s


def validate_asset_config(raw):
    """Validate user-supplied per-project asset folder settings."""
    if not isinstance(raw, dict):
        raise AssetError("Asset configuration must be a JSON object.")
    drop_dir = sanitize_rel_dir(raw.get("drop_dir") or "assets/drafts")
    raw_roots = raw.get("roots")
    if isinstance(raw_roots, str):
        raw_roots = [part.strip() for part in raw_roots.replace("\n", ",").split(",") if part.strip()]
    roots = []
    for item in (raw_roots or [drop_dir]):
        clean = sanitize_rel_dir(item)
        if clean not in roots:
            roots.append(clean)
    if drop_dir not in roots:
        roots.insert(0, drop_dir)

    raw_cats = raw.get("categories")
    if isinstance(raw_cats, str):
        raw_cats = [part.strip() for part in raw_cats.split(",") if part.strip()]
    categories = []
    for item in (raw_cats if raw_cats is not None else DEFAULT_CATEGORIES):
        c = re.sub(r"[^A-Za-z0-9_-]", "", str(item).strip().lower())
        if c and c not in categories:
            categories.append(c)
    return {"drop_dir": drop_dir, "roots": roots[:12], "categories": categories[:12]}


def resolve_asset_config(project_target, ui_settings=None, worktrees=()):
    """Resolve effective asset drop folder, scan roots, and categories for a project."""
    saved = (ui_settings or {}).get("asset_config") or (project_target or {}).get("assets")
    if isinstance(saved, dict):
        try:
            return validate_asset_config(saved)
        except AssetError:
            pass

    detected_roots = []
    for candidate in (*DEFAULT_ROOTS, "assets", "art"):
        for wt in worktrees:
            p = Path(wt["path"]) / candidate
            if p.is_dir():
                if candidate not in detected_roots:
                    detected_roots.append(candidate)
                break
    if "assets/drafts" in detected_roots:
        roots = [r for r in detected_roots if r != "assets"]
        return {"drop_dir": "assets/drafts", "roots": roots, "categories": list(DEFAULT_CATEGORIES)}
    if detected_roots:
        return {"drop_dir": detected_roots[0], "roots": detected_roots, "categories": list(DEFAULT_CATEGORIES)}
    return {"drop_dir": "assets/drafts", "roots": list(DEFAULT_ROOTS), "categories": list(DEFAULT_CATEGORIES)}


def format_asset_preamble_hint(config):
    """One-line hint for planning preambles so CLI adapters know where new assets belong."""
    if not config:
        return ""
    drop = config.get("drop_dir", "assets/drafts")
    cats = config.get("categories") or []
    sub = f" (subfolders: {', '.join(f'{drop}/{c}' for c in cats)})" if cats else ""
    return f"Project asset drop folder inside your workspace: `{drop}`{sub}. "


def inspect_image_header(path: Path, full_scan=True):
    """Parse dimensions, color mode, alpha, and C2PA/generator metadata."""
    ext = path.suffix.lower()
    info = {
        "format": ext.lstrip(".").upper(),
        "width": None,
        "height": None,
        "color_mode": None,
        "has_alpha": None,
        "metadata_flags": [],
    }
    try:
        if full_scan:
            data = path.read_bytes()
        else:
            with path.open("rb") as fh:
                data = fh.read(8192)
    except OSError:
        return info

    if ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        pos = 8
        n = len(data)
        color_names = {0: "Grayscale", 2: "RGB", 3: "Indexed", 4: "Grayscale+Alpha", 6: "RGBA"}
        has_trns = False
        meta_flags = set()
        while pos + 8 <= n:
            length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
            if not full_scan and pos + 8 + length > n and info["width"] is not None:
                break
            chunk_data = data[pos + 8:min(n, pos + 8 + length)]
            cname = ctype.decode("latin1", errors="replace")
            if cname == "IHDR" and len(chunk_data) >= 13:
                w, h, bit_depth, color_type = struct.unpack(">IIBB", chunk_data[:10])
                info["width"], info["height"] = int(w), int(h)
                info["color_mode"] = f"{color_names.get(color_type, f'Type{color_type}')} ({bit_depth}-bit)"
                info["has_alpha"] = color_type in (4, 6)
            elif cname == "tRNS":
                has_trns = True
            elif cname in ("c2pa", "caBX", "jumd", "jumb"):
                meta_flags.add("C2PA / Content Credentials")
            elif cname in ("tEXt", "iTXt", "zTXt"):
                low = chunk_data[:120].lower()
                if any(k in low for k in (b"c2pa", b"jumbf", b"dall-e", b"midjourney", b"stable diffusion", b"comfyui", b"firefly", b"imagen", b"gemini", b"openai", b"parameters", b"software")):
                    meta_flags.add(f"Generator/Software text ({cname})")
                else:
                    meta_flags.add(f"Text chunk ({cname})")
            elif cname == "eXIf":
                meta_flags.add("EXIF chunk")
            pos += 12 + length
            if cname == "IEND":
                break
        if has_trns and info["has_alpha"] is False:
            info["has_alpha"] = True
        info["metadata_flags"] = sorted(meta_flags)
        return info

    if ext == ".gif" and data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        info["width"], info["height"] = int(w), int(h)
        info["color_mode"] = "Indexed"
        return info

    if ext == ".webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        pos = 12
        n = len(data)
        meta_flags = set()
        while pos + 8 <= n:
            fourcc = data[pos:pos + 4]
            size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
            chunk = data[pos + 8:min(n, pos + 8 + size)]
            if fourcc == b"VP8X" and len(chunk) >= 10:
                flags = chunk[0]
                w = 1 + int.from_bytes(chunk[4:7], "little")
                h = 1 + int.from_bytes(chunk[7:10], "little")
                info["width"], info["height"] = w, h
                info["has_alpha"] = bool(flags & 0x10)
                info["color_mode"] = "RGBA" if info["has_alpha"] else "RGB"
            elif fourcc == b"VP8 " and len(chunk) >= 10 and info["width"] is None:
                if chunk[3:6] == b"\x9d\x01\x2a":
                    w, h = struct.unpack("<HH", chunk[6:10])
                    info["width"], info["height"] = w & 0x3FFF, h & 0x3FFF
                    info["has_alpha"] = False
                    info["color_mode"] = "RGB (lossy)"
            elif fourcc == b"VP8L" and len(chunk) >= 5 and info["width"] is None and chunk[0] == 0x2F:
                bits = struct.unpack("<I", chunk[1:5])[0]
                info["width"] = (bits & 0x3FFF) + 1
                info["height"] = ((bits >> 14) & 0x3FFF) + 1
                info["has_alpha"] = bool((bits >> 28) & 1)
                info["color_mode"] = "RGBA (lossless)" if info["has_alpha"] else "RGB (lossless)"
            elif fourcc in (b"EXIF", b"XMP "):
                meta_flags.add(fourcc.decode("latin1").strip())
            if not full_scan and info["width"] is not None:
                break
            pos += 8 + size + (size & 1)
        if b"c2pa" in data.lower():
            meta_flags.add("C2PA / Content Credentials")
        info["metadata_flags"] = sorted(meta_flags)
        return info

    if ext in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8"):
        pos = 2
        n = len(data)
        meta_flags = set()
        while pos + 4 <= n and data[pos] == 0xFF:
            marker = data[pos + 1]
            if marker == 0xFF:
                pos += 1
                continue
            if marker in (0xD8, 0xD9):
                pos += 2
                continue
            length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
            seg = data[pos + 4:min(n, pos + 2 + length)]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3) and len(seg) >= 6:
                h, w, comps = struct.unpack(">HHB", seg[1:6])
                info["width"], info["height"] = int(w), int(h)
                info["color_mode"] = "Grayscale" if comps == 1 else ("CMYK" if comps == 4 else "RGB")
                info["has_alpha"] = False
            elif marker == 0xEB and (b"c2pa" in seg.lower() or b"jumb" in seg.lower()):
                meta_flags.add("C2PA / JUMBF (APP11)")
            elif marker == 0xE1:
                if b"c2pa" in seg.lower():
                    meta_flags.add("C2PA XMP")
                elif seg.startswith(b"Exif\x00\x00"):
                    meta_flags.add("EXIF")
            pos += 2 + length
        info["metadata_flags"] = sorted(meta_flags)
        return info

    if ext == ".svg":
        text = data[:65536].decode("utf-8", errors="replace")
        info["color_mode"] = "Vector SVG"
        info["has_alpha"] = True
        meta_flags = set()
        low = text.lower()
        if "c2pa" in low or "contentcredentials" in low or "jumbf" in low:
            meta_flags.add("C2PA / Content Credentials")
        if "<metadata" in low:
            meta_flags.add("<metadata> element")
        try:
            root = ET.fromstring(text)
            w_attr = root.attrib.get("width", "")
            h_attr = root.attrib.get("height", "")
            vb = root.attrib.get("viewBox", "")
            wm = re.match(r"^\s*(\d+(?:\.\d+)?)", w_attr)
            hm = re.match(r"^\s*(\d+(?:\.\d+)?)", h_attr)
            if wm and hm:
                info["width"], info["height"] = round(float(wm.group(1))), round(float(hm.group(1)))
            elif vb:
                parts = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
                if len(parts) == 4:
                    info["width"], info["height"] = round(parts[2]), round(parts[3])
        except ET.ParseError:
            pass
        info["metadata_flags"] = sorted(meta_flags)
        return info

    return info


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def analyze_png_pixels_stdlib(path: Path):
    """Pure-Python 8-bit PNG pixel analyzer (alpha halos, unique colors, self-tile seams)."""
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    n = len(data)
    w = h = bit_depth = color_type = interlace = 0
    plte = None
    trns = None
    idat = bytearray()
    while pos + 8 <= n:
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"IHDR" and len(chunk) >= 13:
            w, h, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk[:13])
        elif ctype == b"PLTE":
            plte = chunk
        elif ctype == b"tRNS":
            trns = chunk
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
        pos += 12 + length

    if bit_depth != 8 or interlace != 0 or w <= 0 or h <= 0 or (w * h) > MAX_PNG_PIXELS:
        return None
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if not channels:
        return None
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None

    stride = w * channels
    if len(raw) < h * (1 + stride):
        return None

    prev = bytearray(stride)
    rows_rgba = []
    idx = 0
    for _ in range(h):
        ftype = raw[idx]
        idx += 1
        cur = bytearray(raw[idx:idx + stride])
        idx += stride
        if ftype == 1:
            for x in range(channels, stride):
                cur[x] = (cur[x] + cur[x - channels]) & 0xFF
        elif ftype == 2:
            for x in range(stride):
                cur[x] = (cur[x] + prev[x]) & 0xFF
        elif ftype == 3:
            for x in range(stride):
                left = cur[x - channels] if x >= channels else 0
                cur[x] = (cur[x] + ((left + prev[x]) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(stride):
                left = cur[x - channels] if x >= channels else 0
                up = prev[x]
                up_left = prev[x - channels] if x >= channels else 0
                cur[x] = (cur[x] + _paeth(left, up, up_left)) & 0xFF
        prev = cur

        row_px = []
        if color_type == 6:
            for x in range(0, stride, 4):
                row_px.append((cur[x], cur[x + 1], cur[x + 2], cur[x + 3]))
        elif color_type == 2:
            rgb_trns = struct.unpack(">HHH", trns[:6]) if trns and len(trns) >= 6 else None
            for x in range(0, stride, 3):
                rgb = (cur[x], cur[x + 1], cur[x + 2])
                a = 0 if (rgb_trns and rgb == tuple(v & 0xFF for v in rgb_trns)) else 255
                row_px.append((rgb[0], rgb[1], rgb[2], a))
        elif color_type == 4:
            for x in range(0, stride, 2):
                g = cur[x]
                row_px.append((g, g, g, cur[x + 1]))
        elif color_type == 0:
            g_trns = (trns[1] if trns and len(trns) >= 2 else None)
            for x in range(stride):
                g = cur[x]
                row_px.append((g, g, g, 0 if g == g_trns else 255))
        elif color_type == 3 and plte:
            for x in range(stride):
                pidx = cur[x]
                base = pidx * 3
                r, g, b = (plte[base], plte[base + 1], plte[base + 2]) if base + 3 <= len(plte) else (0, 0, 0)
                a = trns[pidx] if (trns and pidx < len(trns)) else 255
                row_px.append((r, g, b, a))
        else:
            return None
        rows_rgba.append(row_px)

    alpha0 = partial = black_alpha0 = black_touching = pure_bw = 0
    colors = set()
    for y in range(h):
        row = rows_rgba[y]
        for x in range(w):
            r, g, b, a = row[x]
            if a == 0:
                alpha0 += 1
                if r == 0 and g == 0 and b == 0:
                    black_alpha0 += 1
                    touches = (
                        (y > 0 and rows_rgba[y - 1][x][3] > 0)
                        or (y + 1 < h and rows_rgba[y + 1][x][3] > 0)
                        or (x > 0 and row[x - 1][3] > 0)
                        or (x + 1 < w and row[x + 1][3] > 0)
                    )
                    if touches:
                        black_touching += 1
            else:
                if a < 255:
                    partial += 1
                colors.add((r, g, b))
                if (r == 0 and g == 0 and b == 0) or (r == 255 and g == 255 and b == 255):
                    pure_bw += 1

    h_diffs, h_mism = [], 0
    for y in range(h):
        L, R = rows_rgba[y][0], rows_rgba[y][-1]
        if (L[3] > 0) != (R[3] > 0):
            h_mism += 1
        elif L[3] > 0 and R[3] > 0:
            h_diffs.append((abs(L[0] - R[0]) + abs(L[1] - R[1]) + abs(L[2] - R[2])) / 3.0)
    v_diffs, v_mism = [], 0
    for x in range(w):
        T, B = rows_rgba[0][x], rows_rgba[-1][x]
        if (T[3] > 0) != (B[3] > 0):
            v_mism += 1
        elif T[3] > 0 and B[3] > 0:
            v_diffs.append((abs(T[0] - B[0]) + abs(T[1] - B[1]) + abs(T[2] - B[2])) / 3.0)

    return {
        "width": w,
        "height": h,
        "unique_colors": len(colors),
        "alpha0": alpha0,
        "partial_alpha": partial,
        "black_under_alpha0": black_alpha0,
        "black_touching_art": black_touching,
        "pure_bw_visible": pure_bw,
        "self_seam_h": round(sum(h_diffs) / len(h_diffs), 2) if h_diffs else None,
        "self_seam_h_alpha_mismatch": h_mism,
        "self_seam_v": round(sum(v_diffs) / len(v_diffs), 2) if v_diffs else None,
        "self_seam_v_alpha_mismatch": v_mism,
    }


def _git_status_map(wt_root: Path, roots):
    branch = None
    status_map = {}
    try:
        b = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(wt_root), "rev-parse", "--abbrev-ref", "HEAD"],
            env=_clean_git_env(), capture_output=True, text=True, timeout=8, encoding="utf-8", errors="replace",
        )
        if b.returncode == 0:
            branch = b.stdout.strip()
        existing = [r for r in roots if (wt_root / r).exists()]
        if not existing:
            return branch, status_map
        st = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(wt_root), "status", "--porcelain", "-uall", "--", *existing],
            env=_clean_git_env(), capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace",
        )
        if st.returncode == 0:
            for line in st.stdout.splitlines():
                if len(line) < 4:
                    continue
                xy = line[:2]
                rel = line[3:].strip()
                if " -> " in rel:
                    rel = rel.split(" -> ", 1)[1].strip()
                rel = rel.strip('"').replace("\\", "/")
                if "?" in xy:
                    status_map[rel] = "untracked"
                elif xy[0] != " " and xy[1] == " ":
                    status_map[rel] = "staged"
                else:
                    status_map[rel] = "modified"
    except (OSError, subprocess.SubprocessError):
        pass
    return branch, status_map


def _infer_stage_and_category(rel_posix, config):
    parts = [p.lower() for p in rel_posix.split("/")[:-1]]
    stage = "other"
    for known in ("drafts", "audited-sources", "final"):
        if known in parts:
            stage = known
            break
    else:
        for r in config.get("roots", []):
            tail = r.split("/")[-1].lower()
            if tail in parts:
                stage = tail
                break
    category = "general"
    for cat in (*config.get("categories", []), "sprites", "cards", "tilesets", "props"):
        if cat.lower() in parts:
            category = cat.lower()
            break
    return stage, category


def _find_companion_brief(wt_root: Path, img_path: Path):
    stem = img_path.stem
    candidates = []
    for suffix_stem in (stem, f"{stem}-card", f"{stem}_card", f"{stem}-brief"):
        for ext in BRIEF_EXTS:
            candidates.append(img_path.parent / f"{suffix_stem}{ext}")
    parts = list(img_path.relative_to(wt_root).parts)
    for idx, seg in enumerate(parts[:-1]):
        if seg.lower() in ("sprites", "art"):
            parallel_dir = wt_root.joinpath(*parts[:idx], "cards", *parts[idx + 1:-1])
            stage_cards_dir = wt_root.joinpath(*parts[:idx], "cards")
            for base_dir in (parallel_dir, stage_cards_dir):
                for suffix_stem in (stem, f"{stem}-card", f"{stem}_card"):
                    for ext in BRIEF_EXTS:
                        candidates.append(base_dir / f"{suffix_stem}{ext}")
            break
    for cand in candidates:
        if cand.is_file():
            try:
                rel = cand.resolve().relative_to(wt_root.resolve()).as_posix()
                return {"name": cand.name, "rel_path": rel}
            except ValueError:
                continue
    return None


def _match_companion_from_index(rel_posix, brief_index):
    if not brief_index:
        return None
    dir_posix, _, fname = rel_posix.rpartition("/")
    stem = os.path.splitext(fname)[0].lower()
    candidate_dirs = [dir_posix]
    parts = dir_posix.split("/") if dir_posix else []
    for idx, seg in enumerate(parts):
        if seg.lower() in ("sprites", "art"):
            prefix = "/".join(parts[:idx])
            tail = "/".join(parts[idx + 1:])
            cards_base = f"{prefix}/cards" if prefix else "cards"
            if tail:
                candidate_dirs.append(f"{cards_base}/{tail}")
            candidate_dirs.append(cards_base)
            break
    for d in candidate_dirs:
        for s in (stem, f"{stem}-card", f"{stem}_card", f"{stem}-brief"):
            hit = brief_index.get((d.lower(), s))
            if hit:
                return hit
    return None


def resolve_worktree_file(worktrees, source, rel_path, allowed_exts=None):
    """Safely resolve a relative file inside a named workspace, blocking traversal and restricted dirs."""
    wt = next((w for w in worktrees if w["source"] == source), None)
    if not wt:
        raise AssetError("Unknown asset workspace source.")
    wt_root = Path(wt["path"]).resolve()
    if not wt_root.is_dir():
        raise AssetError("Workspace folder is unavailable.")
    clean_rel = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or ".." in clean_rel.split("/") or ":" in clean_rel:
        raise AssetError("Invalid relative asset path.")
    if any(seg.lower() in FORBIDDEN_SEGMENTS for seg in clean_rel.split("/")):
        raise AssetError("Access to restricted directory is not allowed.")
    full = (wt_root / clean_rel).resolve()
    try:
        ok = full.is_relative_to(wt_root)
    except AttributeError:
        ok = str(full).casefold().startswith(str(wt_root).casefold() + os.sep)
    if not ok or not full.is_file():
        raise AssetError("Asset file not found inside workspace.")
    if allowed_exts is not None and full.suffix.lower() not in allowed_exts:
        raise AssetError("Unsupported asset file extension.")
    return wt, wt_root, full, clean_rel


def _scan_one_worktree(wt, resolved: Path, roots, config, per_wt_cap):
    branch, git_map = _git_status_map(resolved, roots)
    drop_abs = str(resolved / Path(config["drop_dir"]))
    src_meta = {
        "source": wt["source"],
        "label": wt["label"],
        "color": wt.get("color", "#6d6476"),
        "branch": branch,
        "workspace": str(wt["path"]),
        "drop_path": drop_abs,
    }
    found_files = []
    seen_files = set()
    brief_index = {}

    for rel_root in roots:
        start = resolved / rel_root
        if not start.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = [d for d in dirnames if d.lower() not in FORBIDDEN_SEGMENTS]
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                fpath = Path(dirpath) / fname
                if ext in BRIEF_EXTS:
                    rel_b = fpath.relative_to(resolved).as_posix()
                    b_dir, _, _ = rel_b.rpartition("/")
                    b_stem = os.path.splitext(fname)[0].lower()
                    brief_index.setdefault((b_dir.lower(), b_stem), {"name": fname, "rel_path": rel_b})
                    continue
                if ext not in IMAGE_TYPES or fpath in seen_files:
                    continue
                seen_files.add(fpath)
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                rel_posix = fpath.relative_to(resolved).as_posix()
                is_new = rel_posix in git_map
                found_files.append((0 if is_new else 1, -st.st_mtime, st.st_mtime, st.st_size, rel_posix, fpath))

    found_files.sort(key=lambda t: (t[0], t[1]))
    wt_items = []
    for _, _, mtime, size_bytes, rel_posix, fpath in found_files[:per_wt_cap]:
        hdr = inspect_image_header(fpath, full_scan=False)
        stage, category = _infer_stage_and_category(rel_posix, config)
        git_status = git_map.get(rel_posix, "committed")
        companion = _match_companion_from_index(rel_posix, brief_index)
        wt_items.append({
            "id": f"{wt['source']}::{rel_posix}",
            "source": wt["source"],
            "source_label": wt["label"],
            "color": wt.get("color", "#6d6476"),
            "branch": branch,
            "name": fpath.name,
            "rel_path": rel_posix,
            "full_path": str(fpath),
            "stage": stage,
            "category": category,
            "git_status": git_status,
            "is_new": git_status != "committed",
            "mtime": mtime,
            "size_bytes": size_bytes,
            "format": hdr["format"],
            "width": hdr["width"],
            "height": hdr["height"],
            "color_mode": hdr["color_mode"],
            "has_alpha": hdr["has_alpha"],
            "metadata_flags": hdr["metadata_flags"],
            "companion": companion,
        })
    return src_meta, wt_items, len(found_files)


def list_project_assets(worktrees, config):
    """Scan configured asset roots concurrently across all workspaces for a project."""
    seen_dirs = set()
    active_wts = []
    for wt in worktrees:
        wt_path = Path(wt["path"])
        if not wt_path.is_dir():
            continue
        resolved = wt_path.resolve()
        if resolved in seen_dirs:
            continue
        seen_dirs.add(resolved)
        active_wts.append((wt, resolved))

    roots = config.get("roots") or list(DEFAULT_ROOTS)
    if not active_wts:
        return {"config": config, "sources": [], "assets": [], "total": 0}

    per_wt_cap = max(150, MAX_SCAN_ASSETS // max(1, len(active_wts)) + 80)
    if len(active_wts) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(active_wts))) as pool:
            results = list(pool.map(
                lambda pair: _scan_one_worktree(pair[0], pair[1], roots, config, per_wt_cap),
                active_wts,
            ))
    else:
        results = [_scan_one_worktree(active_wts[0][0], active_wts[0][1], roots, config, per_wt_cap)]

    sources_meta = [r[0] for r in results]
    items = [item for r in results for item in r[1]]
    total_found = sum(r[2] for r in results)

    items.sort(key=lambda x: (0 if x["is_new"] else 1, -x["mtime"], x["name"].lower()))
    return {
        "config": config,
        "sources": sources_meta,
        "assets": items[:MAX_SCAN_ASSETS],
        "total": total_found,
    }


def inspect_asset_detail(worktrees, source, rel_path, config):
    """Return full Lightbox details + companion draft brief text for one asset."""
    wt, wt_root, full, clean_rel = resolve_worktree_file(worktrees, source, rel_path, set(IMAGE_TYPES))
    st = full.stat()
    hdr = inspect_image_header(full, full_scan=True)
    sha12 = hashlib.sha256(full.read_bytes()).hexdigest()[:12]
    branch, git_map = _git_status_map(wt_root, [clean_rel])
    stage, category = _infer_stage_and_category(clean_rel, config)
    companion = _find_companion_brief(wt_root, full)
    companion_detail = None
    if companion:
        try:
            _, _, comp_full, _ = resolve_worktree_file(worktrees, source, companion["rel_path"], set(BRIEF_EXTS))
            text = comp_full.read_text(encoding="utf-8", errors="replace")
            if len(text) > MAX_BRIEF_CHARS:
                text = text[:MAX_BRIEF_CHARS] + "\n\n[…truncated by Workbench]"
            companion_detail = {**companion, "full_path": str(comp_full), "text": text}
        except (AssetError, OSError):
            pass

    return {
        "source": source,
        "source_label": wt["label"],
        "branch": branch,
        "name": full.name,
        "rel_path": clean_rel,
        "full_path": str(full),
        "stage": stage,
        "category": category,
        "git_status": git_map.get(clean_rel, "committed"),
        "size_bytes": st.st_size,
        "sha256": sha12,
        "hdr": hdr,
        "companion": companion_detail,
    }


def audit_asset(worktrees, source, rel_path, compare_source=None, compare_path=None):
    """Run read-only pure-stdlib pixel, seam, and embedded metadata checks."""
    wt, _, full, clean_rel = resolve_worktree_file(worktrees, source, rel_path, set(IMAGE_TYPES))
    raw_bytes = full.read_bytes()
    sha12 = hashlib.sha256(raw_bytes).hexdigest()[:12]
    hdr = inspect_image_header(full, full_scan=True)

    lines = [
        f"Asset: {clean_rel} ({wt['label']})",
        f"Format: {hdr['format']} · {hdr['width'] or '?'}×{hdr['height'] or '?'} px · {len(raw_bytes):,} bytes · sha256 {sha12}",
        f"Color / Alpha: {hdr['color_mode'] or 'unknown'} · has_alpha={hdr['has_alpha']}",
    ]
    if hdr["metadata_flags"]:
        lines.append(f"⚠ Embedded metadata detected: {', '.join(hdr['metadata_flags'])} (strip generator/C2PA chunks before publishing)")
    else:
        lines.append("✓ Embedded metadata / C2PA check: clean (no C2PA or generator chunks detected)")

    png_stats = analyze_png_pixels_stdlib(full) if full.suffix.lower() == ".png" else None
    if png_stats:
        lines.append(
            f"PNG pixels: {png_stats['unique_colors']} unique visible colors · "
            f"alpha0={png_stats['alpha0']:,} · partial_alpha={png_stats['partial_alpha']:,} · "
            f"pure_black_or_white={png_stats['pure_bw_visible']:,}"
        )
        halo_flag = "⚠" if png_stats["black_touching_art"] > 0 else "✓"
        lines.append(
            f"{halo_flag} Hidden black under alpha=0: {png_stats['black_under_alpha0']:,} total "
            f"({png_stats['black_touching_art']:,} touching visible art)"
        )
        lines.append(
            f"Self-tile seam step: H(left↔right)={png_stats['self_seam_h']} (alpha mismatch {png_stats['self_seam_h_alpha_mismatch']}) · "
            f"V(top↔bottom)={png_stats['self_seam_v']} (alpha mismatch {png_stats['self_seam_v_alpha_mismatch']})"
        )

    if compare_source and compare_path:
        wt_b, _, comp_full, comp_rel = resolve_worktree_file(worktrees, compare_source, compare_path, set(IMAGE_TYPES))
        comp_bytes = comp_full.read_bytes()
        comp_hdr = inspect_image_header(comp_full, full_scan=True)
        same_bytes = raw_bytes == comp_bytes
        same_dims = (hdr["width"], hdr["height"]) == (comp_hdr["width"], comp_hdr["height"])
        lines.append(
            f"\nCompare B: {comp_rel} ({wt_b['label']}) · {comp_hdr['width'] or '?'}×{comp_hdr['height'] or '?'} px · "
            f"exact_bytes_equal={same_bytes} · same_dimensions={same_dims}"
        )

    return {
        "ok": True,
        "hdr": hdr,
        "png_stats": png_stats,
        "report": "\n".join(lines),
    }
