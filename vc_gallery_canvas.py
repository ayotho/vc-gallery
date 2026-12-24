"""Canvas: a free board inside the Gallery, modelled on the Dreamina canvas.

Assets from the working folder sit on an endless board as cards, beside text notes, labelled sections and
prompt drafts, joined by reference lines. Layout only: it never moves files, changes `scene`, `shot_id` or
status, and it never generates (a prompt draft is text to copy; spend rules stay with the fire lanes).

Boards live with the project: <working folder>/.visual_chef/canvases/<id>.json

  GET    /canvas                  the page
  GET    /api/canvas              {folder, canvases:[{id,title,updated,nodes}]}
  GET    /api/canvas/<id>         one board
  POST   /api/canvas/<id>         save a board {title,nodes,edges,view,rev}; 409 if someone saved since `rev`
  DELETE /api/canvas/<id>         move a board to canvases/.trash (recoverable)
  POST   /api/canvas/<id>/arrange {by:"auto"|"folder"|"scene"|"status", only_missing?}
                                  add every asset not on the board yet, in sections that follow the Gallery's
                                  own organisation: folders, Segment and shot versions (see arrange())

Board: nodes [{id,type:"asset"|"text"|"section"|"draft", x,y,w,h, asset_id?, text?, title?, model?}],
edges [{from,to}] meaning "to was made with from as a reference".
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import unquote

_HERE = Path(__file__).resolve().parent
PAGE = _HERE / "visual_chef_canvas.html"
ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}$")
MAX_BYTES = 8_000_000
CARD_W, CARD_H, GAP, COL_GAP, PER_ROW = 220, 150, 16, 120, 4


def _dir(folder: Path) -> Path:
    d = folder / ".visual_chef" / "canvases"
    d.mkdir(parents=True, exist_ok=True)
    return d


def read(folder: Path, cid: str) -> dict:
    p = _dir(folder) / f"{cid}.json"
    if not p.exists():
        return {"id": cid, "title": cid.replace("-", " ").title(), "rev": 0, "nodes": [], "edges": [], "view": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def write(folder: Path, cid: str, doc: dict, expect_rev: int | None = None) -> dict:
    cur = read(folder, cid)
    if expect_rev is not None and int(cur.get("rev", 0)) != int(expect_rev):
        raise RuntimeError("stale")
    out = {"id": cid, "title": str(doc.get("title") or cur.get("title") or cid)[:120],
           "rev": int(cur.get("rev", 0)) + 1, "updated": time.time(),
           "nodes": [n for n in doc.get("nodes", []) if isinstance(n, dict) and n.get("id")],
           "edges": [e for e in doc.get("edges", []) if isinstance(e, dict) and e.get("from") and e.get("to")],
           "view": doc.get("view") if isinstance(doc.get("view"), dict) else {},
           "auto": bool(doc.get("auto", cur.get("auto", False))),
           "compact": bool(doc.get("compact", cur.get("compact", False))),
           "expand": bool(doc.get("expand", cur.get("expand", False))), "ver_rx": VER, "gaps": {"lane": LANE_GAP, "station": STATION_PAD, "stage": STAGE_PAD},
           "layout": int(doc.get("layout", cur.get("layout", 0)) or 0), "rules": str(doc.get("rules", cur.get("rules", "")) or ""),
           "homes": dict(doc.get("homes", cur.get("homes", {})) or {})}
    if out["rules"] == "segments":
        out["segment_layout"] = doc.get("segment_layout", cur.get("segment_layout"))
    ids = {n["id"] for n in out["nodes"]}
    out["edges"] = [e for e in out["edges"] if e["from"] in ids and e["to"] in ids]
    p = _dir(folder) / f"{cid}.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out), encoding="utf-8")
    tmp.replace(p)
    return out


def listing(folder: Path) -> list[dict]:
    out = []
    for p in sorted(_dir(folder).glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({"id": p.stem, "title": d.get("title") or p.stem, "updated": d.get("updated"), "nodes": len(d.get("nodes", [])),
                        "unified": (d.get("segment_layout") or {}).get("mode") == "unified"})
        except ValueError:
            out.append({"id": p.stem, "title": p.stem + " (unreadable)", "updated": None, "nodes": 0})
    return out


def trash(folder: Path, cid: str) -> bool:
    p = _dir(folder) / f"{cid}.json"
    if not p.exists():
        return False
    t = _dir(folder) / ".trash"
    t.mkdir(exist_ok=True)
    p.replace(t / f"{cid}-{int(time.time())}.json")
    return True


def _assets(db_path: Path, folder: Path) -> list[dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT id, file_path, filename, media_type, status, scene, shot_id FROM assets ORDER BY file_path")]
    finally:
        con.close()
    for r in rows:
        p = Path(r["file_path"])
        try:                                        # a shortcut (symlink) counts as where it sits, not where it points
            r["rel"] = p.relative_to(folder).as_posix()
        except ValueError:
            try:
                r["rel"] = p.resolve().relative_to(folder.resolve()).as_posix()
            except ValueError:
                r["rel"] = p.name
        m = VER_RX.search(p.name)
        r["ver"] = m.group(1) if m else None
    return rows


HIDE = [r"(^|/)frames[^/]*$", r"[_-]frames$"]     # render-frame folders hide themselves; scan.json "hide" replaces this


def _visibility(folder: Path) -> tuple[set, set, list]:
    """(hidden by hand, shown by hand, rule) for a working folder.

    <folder>/.vc_meta/folder_visibility.json  {"hidden": [...], "shown": [...]}   the director's own choices
    <folder>/.vc_meta/scan.json               {"hide": ["(^|/)frames[^/]*$"]}      regexes on a folder's relative path
    A folder the rule matches is hidden without anyone listing it, unless it is in "shown".
    """
    try:
        d = json.loads((folder / ".vc_meta" / "folder_visibility.json").read_text())
        d = d if isinstance(d, dict) else {"hidden": d}
    except (OSError, ValueError):
        d = {}
    try:
        raw = json.loads((folder / ".vc_meta" / "scan.json").read_text()).get("hide")
    except (OSError, ValueError, AttributeError):
        raw = None
    rule = []
    for pat in (HIDE if raw is None else raw):
        try:
            rule.append(re.compile(pat))
        except (re.error, TypeError):
            pass
    return set(d.get("hidden") or []), set(d.get("shown") or []), rule


# Folders the scan skipped (switching projects must be
# instant, so frame dumps are skipped, never probed). The scan owns this file;
# visibility reads it, so a skipped folder still shows in the Folders menu and
# the director can bring it back.
#   "sequences":   image-sequence folders it found (render / QA frame dumps)
#   "rule_hidden": folders it did not walk because the hide pattern matched
SKIPPED_FILE = Path(".visual_chef") / "skipped_dirs.json"


def skipped_dirs(folder: Path) -> tuple[set, set]:
    try:
        data = json.loads((Path(folder) / SKIPPED_FILE).read_text())
        return ({str(d) for d in (data.get("sequences") or [])},
                {str(d) for d in (data.get("rule_hidden") or [])})
    except (OSError, ValueError, AttributeError):
        return set(), set()


def sequence_dirs(folder: Path) -> set[str]:
    return skipped_dirs(folder)[0]


def save_skipped_dirs(folder: Path, sequences, rule_hidden) -> None:
    target = Path(folder) / SKIPPED_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps({"sequences": sorted(sequences), "rule_hidden": sorted(rule_hidden)}, indent=2))
    tmp.replace(target)


def hide_sequences(folder: Path) -> bool:
    """scan.json {"hide_sequences": false} switches sequence detection off for a project."""
    try:
        return json.loads((Path(folder) / ".vc_meta" / "scan.json").read_text()).get("hide_sequences", True) is not False
    except (OSError, ValueError, AttributeError):
        return True


def auto_hidden(folder: Path, dirs) -> set[str]:
    """Folders the rule hides and the director has not shown: those in `dirs` (relative
    paths) the hide patterns match, plus every image-sequence folder the scan found."""
    _, shown, rule = _visibility(folder)
    seq, rule_skipped = skipped_dirs(folder)
    seq = seq if hide_sequences(folder) else set()
    dirs = set(dirs) | rule_skipped
    return {d for d in dirs if d not in shown and any(rx.search(d) for rx in rule)} | (seq - shown)


def scan_prune_test(folder: Path):
    """For the scan: True when a relative folder must not be walked at all,
    because the director hid it by hand or the hide pattern hides it (and he
    has not shown it). Sequence folders are not pruned here: the scan detects
    those itself, and a sequence folder's subfolders still get walked."""
    hand, shown, rule = _visibility(folder)

    def test(rel: str) -> bool:
        return rel in hand or (rel not in shown and any(rx.search(rel) for rx in rule))
    return test, shown


def _hidden(folder: Path):
    """A test: is this relative folder (or one above it) hidden, by hand or by the rule?"""
    hand, shown, rule = _visibility(folder)
    seq = sequence_dirs(folder) if hide_sequences(folder) else set()
    seen: dict = {}

    def test(parent: str) -> bool:
        if parent not in seen:
            parts, hit = parent.split("/"), False
            for i in range(1, len(parts) + 1):
                d = "/".join(parts[:i])
                if d in hand or (d not in shown and (d in seq or any(rx.search(d) for rx in rule))):
                    hit = True
                    break
            seen[parent] = hit
        return seen[parent]
    return test


RANK = {"hero": 0, "accepted": 1}
VER = r"(?<![A-Za-z0-9])[vV](\d{2,4}[a-zA-Z]?)(?!\d)"      # the house _v### version mark; the page reads it from the board
VER_RX = re.compile(VER)
PICKS = "Picks"
# a pick is a verdict on a take, not a place. A picked card stays in its segment and shot and is
# only marked; the page's "Picks only" button filters to them. True brings back the old separate Picks box.
PICKS_OWN_BOX = False
# Same for trial takes: "test" says what a take is, not where it belongs, and a name match
# misfires ("blood_test"). A test take stays in its segment and shot. True brings back the separate Tests box.
TESTS_OWN_BOX = False
DEFAULT_LANES = {"Guides": [r"(^|/)guides?/"], "Start frames": [r"(^|/)(starts?|(start|first|end|last)[-_ ]?frames?)/"],
                 "Inputs": [r"(^|/)(inputs?|refs?|references?|plates?)/"], "Takes": [r"(^|/)(takes?|scouts?|probes?|final[^/]*)/"],
                 "Review boards": [r"(^|/)review/"]}


LAYOUT = 13          # bump when the auto layout changes shape: an auto board on an older number is laid out again
LOOSE = "Loose files"            # files sitting loose in the project folder, outside every stage folder
STAGE_GAP = 1000
LANE_GAP, STATION_PAD, STAGE_PAD = 200, 330, 640
RULES = _HERE / "stage_rules.json"     # the house stage rule, as the Gallery reads it; its "source" names the owner page


def _seg(name: str) -> str:
    """A folder name as the rule reads it: '02 Pre-production' -> 'pre-production', 'Look Frames' -> 'look-frames'."""
    return re.sub(r"[\s_]+", "-", re.sub(r"^\d{1,3}[\s._-]+", "", name.strip().lower()))


def stage_rules(folder: Path | None = None) -> dict:
    """The four-stage rule (Development, Pre-production, Production, Post), compiled.

    Read from stage_rules.json beside this module on every call, so a change there needs no code edit.
    One project may override it:  <folder>/.vc_meta/scan.json  {"stage_rules": {"Post": ["^grade-tests/"]}}
    (regexes on the path below the working folder, first match wins). The older "stages" key is retired:
    it mapped whole folders, and a file's stage now comes from what the file is."""
    raw = json.loads(RULES.read_text(encoding="utf-8"))
    rx = lambda words: re.compile("(?:%s)" % "|".join(words))
    out = {"order": list(raw["order"]), "unsorted": raw["unsorted"], "roots": dict(raw["roots"]),
           "folders": [(st, rx(w)) for st, w in raw["folders"].items()], "mixed": rx(raw["mixed"]),
           "outputs": rx(raw["outputs"]), "inputs": rx(raw["inputs"]),
           "tests": re.compile(raw["tests"], re.IGNORECASE), "tests_lane": raw["tests_lane"], "project": [],
           "input_names": re.compile(raw["input_names"], re.IGNORECASE), "by_type": dict(raw["by_type"])}
    try:
        mine = json.loads((folder / ".vc_meta" / "scan.json").read_text()).get("stage_rules") or {} if folder else {}
    except (OSError, ValueError, AttributeError):
        mine = {}
    for label, pats in mine.items() if isinstance(mine, dict) else []:
        try:
            out["project"].append((str(label), [re.compile(x) for x in (pats if isinstance(pats, list) else [pats])]))
        except (re.error, TypeError):
            pass
    out["order"] += [l for l, _ in out["project"] if l not in out["order"]] + [out["unsorted"]]
    out["sig"] = hashlib.md5((json.dumps(raw, sort_keys=True) + json.dumps(mine, sort_keys=True, default=str)).encode()).hexdigest()[:12]
    return out


def stage_of(rel: str, media_type: str | None, rules: dict) -> str:
    """Which stage a file belongs to, from what it is (see stage_rules.json and its owner page).

    1. the project's own stage_rules, if any
    2. a numbered stage folder at the top ('03 Production/...'): the folder is trusted
    3. the first folder on the path the rule knows: reference and research folders are Development, edit
       and audio folders are Post, agent run folders are Agents. A department folder such as motion-design
       is not a stage: its files fall through to the rules below, each by what it is
    4. inside a making folder (generation, blender, assets...) or an unknown one: video in a takes folder is
       Production, anything in a guides / starts / inputs folder is Pre-production, a generation folder's other
       video is Production and its images Pre-production, the rest of a making folder is Pre-production
    5. no folder says (older productions keep files loose): the file's own name, then its type. A video named
       guide / blocking / playblast is Pre-production; any other video is Production; an image is never footage,
       so Pre-production; audio is Post. Anything else is Unsorted, shown last."""
    for label, rxs in rules["project"]:
        if any(r.search(rel) for r in rxs):
            return label
    dirs = rel.split("/")[:-1]
    segs = [_seg(d) for d in dirs]
    if dirs and re.match(r"^\d{1,3}[\s._-]+", dirs[0]) and segs[0] in rules["roots"]:
        return rules["roots"][segs[0]]
    kind = None
    for sg in segs:
        kind = next((st for st, r in rules["folders"] if r.fullmatch(sg)), None) or ("mixed" if rules["mixed"].fullmatch(sg) else None)
        if kind:
            break
    if kind in ("Development", "Post", "Agents"):
        return kind
    video = media_type == "video"
    for sg in reversed(segs):
        if video and rules["outputs"].fullmatch(sg):
            return "Production"
        if rules["inputs"].fullmatch(sg):
            return "Pre-production"
    named_input = video and rules["input_names"].search(rel.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    if kind == "mixed":
        return "Production" if video and not named_input else "Pre-production"
    if kind:
        return kind
    return "Pre-production" if named_input else rules["by_type"].get(media_type or "", rules["unsorted"])


# A craft is a lens within a stage. Keep these display names independent of
# the generating model, client, and physical location of the working folder.
_CRAFT_RULES = {
    "Pre-production": [
        ("Blocking", r"blocking|blockouts?|previs|previz|playblasts?|blender"),
        ("Cast", r"cast|characters?|crefs?|casting"),
        ("Environments", r"envs?|environments?|sets?|locations?"),
        ("Props", r"props?|objects?"),
        ("Storyboards", r"storyboards?|boards?|animatics?"),
        ("Plates", r"plates?|start-?frames?|end-?frames?|first-?frames?|last-?frames?"),
        ("Guides", r"guides?|inputs?"),
        ("Art direction", r"art-direction|look-?(dev|frames?)?|srefs?|style"),
    ],
    "Development": [("Research", r"research|analysis"), ("Ideas", r"ideas?|ideation|briefs?")],
    "Production": [("Motion design", r"motion-design|motion-graphics"), ("Renders", r"blender|renders?")],
    "Post": [("Audio", r"audio|sound|vo|sfx|mix|music"), ("Upscales", r"upscal(e[ds]?)?|4k|8k"),
             ("Delivery", r"delivery|deliverables?|exports?|masters?"), ("Review", r"qa|qc|review|previews?")],
}
_CRAFT_PATTERNS = {stage: [(name, re.compile(r"(?:^|[-/])(?:" + rx + r")(?=$|[-/])"))
                           for name, rx in entries] for stage, entries in _CRAFT_RULES.items()}
_CRAFT_DEFAULT = {"Pre-production": "Design", "Development": "References", "Production": "Takes",
                  "Post": "Edit", "Agents": "Working files"}


def classify_asset(folder, file_path, media_type, rules):
    """The same derived stage and craft for a card, filter option and segment band.

    Resolve names lexically. Following a symlink could classify a local board
    by its archived Drive target and incur an unnecessary network round-trip.
    """
    path = Path(file_path)
    if path.is_absolute():
        try:
            path = path.relative_to(folder)
        except ValueError:
            path = Path(path.name)
    stage = stage_of(path.as_posix(), media_type, rules)
    if stage == "Post" and media_type == "audio":
        return stage, "Audio"
    # Prefer the nearest explicit subfolder over incidental words in a filename.
    patterns = _CRAFT_PATTERNS.get(stage, ())
    for part in (*reversed(path.parts[:-1]), path.stem):
        token = _seg(part)
        for name, rx in patterns:
            if rx.search(token):
                return stage, name
    return stage, _CRAFT_DEFAULT.get(stage, "Other")


def _stage_of(key: str) -> str:
    return key.partition(" · ")[0].partition(" / ")[0]


def _shift(doc: dict, y0: float, delta: float) -> None:
    for m in doc["nodes"]:
        if m.get("y", 0) >= y0 and not m.get("stage"):
            m["y"] += delta


def _compact_pack(tree, cards, order, rank):
    """Wrap cards, lanes and stations on boards opted into compact layout."""
    from math import ceil, sqrt

    def shelves(items, limit, gap_x, gap_y):
        x = y = height = width = 0
        for item in items:
            if x and x + item["w"] > limit:
                x, y, height = 0, y + height + gap_y, 0
            item["x"], item["y"] = x, y
            width = max(width, x + item["w"])
            height = max(height, item["h"])
            x += item["w"] + gap_x
        return width, y + height

    top = 0
    for stage in sorted(tree, key=lambda s: (order.index(s) if s in order else len(order), s)):
        stations = []
        for head, lanes_in_head in sorted(tree[stage].items()):
            boxes = sorted(lanes_in_head, key=lambda t: rank(t["key"]))
            for box in boxes:
                group = cards[box["key"]]
                group.sort(key=lambda c: (c["y"], c["x"]))
                count = len(group)
                cols = min(count, max(PER_ROW, ceil(sqrt(count))))
                box.update(cols=cols, count=count, w=cols*(CARD_W+GAP)-GAP+40,
                           h=ceil(count/cols)*(CARD_H+GAP)-GAP+44)
            area = sum((b["w"]+COL_GAP)*(b["h"]+LANE_GAP) for b in boxes)
            w, h = shelves(boxes, max(max(b["w"] for b in boxes), sqrt(area*1.6)), COL_GAP, LANE_GAP)
            stations.append(dict(w=w, h=h, boxes=boxes))
        # Keep the stage wide enough to fit beside its peers on a landscape screen.
        _, height = shelves(stations, 100*(CARD_W+GAP), COL_GAP+60, STATION_PAD+LANE_GAP)
        for station in stations:
            for box in station["boxes"]:
                box["x"] += station["x"]
                box["y"] += top + station["y"]
                for i, card in enumerate(cards[box["key"]]):
                    row, col = divmod(i, box["cols"])
                    card.update(x=box["x"]+20+col*(CARD_W+GAP), y=box["y"]+20+row*(CARD_H+GAP))
        top += height + STAGE_GAP + LANE_GAP


def _pack(doc: dict, order: list[str], rank, compact=False) -> None:
    """Lay the sections out as a tree: stages top to bottom, a stage's stations side by side, a station's lanes
    and sub-folders stacked inside it. A section's cards (their `box`) travel with it; notes and drafts stay put."""
    secs = [n for n in doc["nodes"] if n.get("type") == "section" and n.get("key") and " / " in n["key"]]
    cards: dict[str, list] = {}
    for n in doc["nodes"]:
        if n.get("box"):
            cards.setdefault(n["box"], []).append(n)
    tree: dict[str, dict[str, list]] = {}
    for t in secs:
        if cards.get(t["key"]):                            # a box is as tall as the cards it holds
            t["h"] = max(c["y"] + c.get("h", CARD_H) for c in cards[t["key"]]) - t["y"] + 24
        tree.setdefault(_stage_of(t["key"]), {}).setdefault(t["key"].partition(" · ")[0], []).append(t)
    if compact:
        return _compact_pack(tree, cards, order, rank)
    y = 0
    for stage in sorted(tree, key=lambda t: (order.index(t) if t in order else len(order), t)):
        x, bottom = 0, y
        for head in sorted(tree[stage]):
            ly, w = y, 0
            for t in sorted(tree[stage][head], key=lambda t: rank(t["key"])):
                dx, dy = x - t["x"], ly - t["y"]
                if dx or dy:
                    for m in [t] + cards.get(t["key"], []):
                        m["x"] += dx; m["y"] += dy
                ly += t["h"] + LANE_GAP
                w = max(w, t["w"])
            x += w + COL_GAP + 60
            bottom = max(bottom, ly)
        y = bottom + STAGE_GAP


def _fit_stages(doc: dict, order: list[str]) -> None:
    """A heading per stage and a frame per station, drawn around the sections they hold. Recomputed on every sync."""
    keep = {(n.get("stage"), n.get("station")): n for n in doc["nodes"] if n.get("stage") or n.get("station")}
    doc["nodes"][:] = [n for n in doc["nodes"] if not (n.get("stage") or n.get("station"))]
    boxes: dict[str, dict[str, list]] = {}
    for n in doc["nodes"]:
        if n.get("type") == "section" and n.get("key") and " / " in n["key"]:
            boxes.setdefault(_stage_of(n["key"]), {}).setdefault(n["key"].partition(" · ")[0], []).append(n)
    frames = []
    for st, heads in boxes.items():
        every = [t for b in heads.values() for t in b]
        x0, y0 = min(t["x"] for t in every) - 80, min(t["y"] for t in every) - STAGE_PAD
        frames.append({"id": keep.get((st, None), {}).get("id") or "n" + uuid.uuid4().hex[:10], "type": "section", "stage": st,
                       "title": st, "x": x0, "y": y0, "w": max(t["x"] + t["w"] for t in every) + 80 - x0,
                       "h": max(t["y"] + t["h"] for t in every) + 80 - y0})
        for head, b in heads.items():
            x0, y0 = min(t["x"] for t in b) - 30, min(t["y"] for t in b) - STATION_PAD
            frames.append({"id": keep.get((None, head), {}).get("id") or "n" + uuid.uuid4().hex[:10], "type": "section", "station": head,
                           "title": f"{re.sub(r'^[0-9]{1,3}[ ._-]+', '', head.partition(' / ')[2].replace('_', ' '))} · {sum(t.get('assets', 0) for t in b)} file{'' if sum(t.get('assets', 0) for t in b) == 1 else 's'}", "x": x0, "y": y0,
                           "w": max(t["x"] + t["w"] for t in b) + 30 - x0, "h": max(t["y"] + t["h"] for t in b) + 30 - y0})
    doc["nodes"][:0] = frames


def lanes(folder: Path) -> list[tuple[str, list]]:
    """What went in versus what was made, read from a station's own subfolders.

    <folder>/.vc_meta/scan.json  {"lanes": {"Inputs": ["^inputs/"], "Takes": ["^takes/"], ...}}  each value a list of
    regexes on the path below the station folder; first lane that matches wins. Without the key the house default
    applies (inputs/, takes/, review/). A file no lane claims sits in the station's own section."""
    try:
        raw = json.loads((folder / ".vc_meta" / "scan.json").read_text()).get("lanes")
    except (OSError, ValueError, AttributeError):
        raw = None
    out = []
    for label, pats in (raw if isinstance(raw, dict) else DEFAULT_LANES).items():
        rx = []
        for x in pats if isinstance(pats, list) else [pats]:
            try:
                rx.append(re.compile(str(x), re.IGNORECASE))
            except re.error:
                pass
        if rx and label != PICKS:
            out.append((str(label), rx))
    return out


def _grow(doc: dict, sec: dict, need: int) -> None:
    if need <= sec["h"]:
        return
    if " / " in sec.get("key", ""):      # a staged board is laid out again by _pack: just grow
        sec["h"] = need
        return
    delta, floor = need - sec["h"], sec["y"] + sec["h"]
    beside = [t for t in doc["nodes"] if t.get("type") == "section" and t is not sec and t["y"] < floor and not t.get("stage")]
    for m in doc["nodes"]:      # push down what sits below; leave the cards of taller sections in the same row
        if m is sec or m.get("stage") or m.get("station") or m.get("y", 0) < floor:
            continue
        if any(t["x"] <= m["x"] and m["x"] + m.get("w", 0) <= t["x"] + t["w"] and m["y"] + m.get("h", 0) <= t["y"] + t["h"] for t in beside):
            continue
        m["y"] += delta
    sec["h"] = need


def _slot(doc: dict, sec: dict, node: dict) -> None:
    """Move a card to the next free slot of a section, growing it and pushing lower nodes down."""
    cols, n = sec["cols"], sec.get("count", 0)
    _grow(doc, sec, (n // cols + 1) * (CARD_H + GAP) + 24)
    node["x"], node["y"] = sec["x"] + 20 + (n % cols) * (CARD_W + GAP), sec["y"] + 20 + (n // cols) * (CARD_H + GAP)
    sec["count"] = n + 1


def _place(doc: dict, sec: dict, item: dict) -> None:
    node = {"id": "n" + uuid.uuid4().hex[:10], "type": "asset", "asset_id": item["id"], "path": item["rel"],
            "x": 0, "y": 0, "w": CARD_W, "h": CARD_H, "lane": sec["key"], "box": sec["key"],
            **({"shot": item["shot_id"], "stack": [item["id"]]} if item.get("shot_id") else {}),
            **({"ver": item["ver"]} if doc.get("expand") and item.get("shot_id") and item.get("ver") else {})}
    _slot(doc, sec, node)
    doc["nodes"].append(node)


def _inside(n: dict, sec: dict) -> bool:
    return sec["x"] <= n["x"] and n["x"] + n.get("w", 0) <= sec["x"] + sec["w"] and sec["y"] <= n["y"] and n["y"] + n.get("h", 0) <= sec["y"] + sec["h"]


def _retitle(sec: dict, delta: int) -> None:
    name = sec["key"].partition(" / ")[2] or sec["key"]      # the stage heading already says the stage
    if " / " in sec["key"]:                                   # and the station frame says the station
        name = sec["key"].partition(" · ")[2] or "Extras"
    # titles read as plain words: "segment_2 · 1" -> "Segment 2 · 1 file"
    name = " · ".join((w[:1].upper() + w[1:]) for w in (re.sub(r"^\d{1,3}[\s._-]+", "", x.replace("_", " ")).strip() or x for x in name.split(" · ")))
    files = lambda n: f"{n} file" + ("" if n == 1 else "s")
    old = f"{name} · {files(sec.get('assets', 0))}"
    sec["assets"] = max(0, sec.get("assets", 0) + delta)
    if sec.get("title") in ("", old):
        sec["title"] = f"{name} · {files(sec['assets'])}"


def _sync_picks(doc: dict, status: dict) -> int:
    """A card whose pick (hero or accepted) is set in the Gallery moves to its station's Picks section; one that
    lost its pick goes back to Takes. Only cards still sitting in a section this module made are moved, so
    anything the director placed by hand stays put."""
    secs = [n for n in doc["nodes"] if n.get("type") == "section" and n.get("key")]
    homes = {n["key"]: n for n in secs}
    by_key = {n["key"]: n for n in secs}
    moved = 0
    for n in [x for x in doc["nodes"] if x.get("type") == "asset"]:
        home = homes.get(n.get("box")) if n.get("box") else next((t for t in secs if _inside(n, t)), None)
        if home is None:
            continue
        station, _, lane = home["key"].partition(" · ")
        ids = n.get("stack") or [n.get("asset_id")]
        picked = any(status.get(i) in RANK for i in ids)
        if picked and lane != PICKS:
            key = f"{station} · {PICKS}"
        elif not picked and lane == PICKS:
            key = f"{station} · Takes"
        else:
            continue
        dest = by_key.get(key) or (by_key.get(station) if not picked else None)
        if dest is None:                                   # the box it belongs in is made when first needed
            row = [t for t in secs if t["key"].partition(" · ")[0] == station]
            dest = {"id": "n" + uuid.uuid4().hex[:10], "type": "section", "key": key, "cols": PER_ROW, "count": 0, "assets": 0, "title": "",
                    "x": max(t["x"] + t["w"] for t in row) + COL_GAP - 40, "y": min(t["y"] for t in row),
                    "w": PER_ROW * CARD_W + (PER_ROW - 1) * GAP + 40, "h": CARD_H + GAP + 24}
            doc["nodes"].append(dest); secs.append(dest); by_key[key] = dest
        _slot(doc, dest, n)
        n["box"] = dest["key"]
        _retitle(home, -len(ids)); _retitle(dest, len(ids))
        moved += 1
    return moved


def _segment_layout(folder: Path, cid: str) -> bool:
    """Per-board opt-in. Stage/folder boards and one-off arrangements keep their existing behaviour."""
    try:
        boards = json.loads((folder / ".vc_meta" / "scan.json").read_text()).get("segment_boards")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(boards, list) and cid in boards


def _segment_bands(batches, cols, rules):
    """Pack each craft on its own rows, keeping stage order identical across segments."""
    from math import ceil
    grouped = {}
    for batch in batches:
        grouped.setdefault(batch[0]["classification"], []).append(batch)
    ranks = {stage: i for i, stage in enumerate(rules["order"])}
    bands, slots, top = [], [], 144
    for phase, craft in sorted(grouped, key=lambda k: (ranks.get(k[0], len(ranks)), k[1])):
        rows = grouped[(phase, craft)]
        height = 88 + ceil(len(rows)/cols)*(CARD_H+GAP)
        bands.append(dict(stage=phase, craft=craft, y=top, h=height,
                          count=len(rows), assets=sum(map(len, rows))))
        for j, batch in enumerate(rows):
            slots.append((batch, top+88+j//cols*(CARD_H+GAP), j%cols, len(bands)-1))
        top += height + 12
    return bands, slots, top


def _arrange_segments(folder, db_path, cid, doc, expand, scene_order, *, unified=False):
    """One section per Gallery segment. New main boards also show stages and crafts."""
    rules = stage_rules(folder) if unified else None
    from math import ceil, sqrt

    hidden = _hidden(folder)
    groups, homes, skipped = {}, {}, 0
    expanded = bool(doc.get("expand") if expand is None else expand)
    for a in _assets(db_path, folder):
        parent = a["rel"].rpartition("/")[0]
        if hidden(parent):
            skipped += 1
            continue
        if not unified and a["media_type"] == "audio":
            continue
        homes[str(a["id"])] = parent
        # An empty scene stays distinct from a segment literally named "Unassigned".
        key = a["scene"] or ""
        shot = a["id"] if expanded or not a["shot_id"] else a["shot_id"]
        if unified:
            a["classification"] = classify_asset(folder, a["rel"], a["media_type"], rules)
            shot = (a["classification"], shot)
        groups.setdefault(key, {}).setdefault(shot, []).append(a)

    saved = doc.get("segment_layout") or {}
    order = scene_order if isinstance(scene_order, list) else saved.get("order", [])
    order = list(dict.fromkeys(v for v in order if isinstance(v, str) and v and v in groups))
    names = order + sorted(set(groups) - set(order), key=lambda key: (not key, key))
    # A status change changes the cover, never the location. Ignore it in the layout fingerprint.
    fingerprint = [(k, [(a["id"], a["shot_id"], a["rel"]) for batch in groups[k].values() for a in batch]) for k in names]
    if unified:
        fingerprint = [2, rules["sig"], fingerprint,
                       [a["classification"] for k in names for batch in groups[k].values() for a in batch]]
    sig = hashlib.sha256(json.dumps([1, expanded, fingerprint]).encode()).hexdigest()
    info = {"order": order, "sig": sig}
    if unified:
        info["mode"] = "unified"
    if saved == info:
        return dict(added=0, moved=0, hidden_skipped=skipped, columns=[], rev=doc["rev"], nodes=len(doc["nodes"]))

    old, boxes, keep = {}, {}, []
    for n in doc["nodes"]:
        if n["type"] == "asset":
            for aid in n.get("stack") or [n["asset_id"]]:
                old[aid] = n
        elif n["type"] == "section" and (n.get("key") or n.get("stage") or n.get("station")):
            if "segment" in n:
                boxes[n["segment"]] = n
        else:
            keep.append(n)
    result, card_for_asset, used, columns = [], {}, set(), []
    old_endpoints = {n["id"]: n["asset_id"] for n in old.values()}

    def position(node, previous, x, y):
        # Retain the manual offset of a card from its last automatic slot, including across syncs.
        px, py = previous.get("slot", (previous.get("x", 0), previous.get("y", 0)))
        node.update(x=x+previous.get("x", 0)-px, y=y+previous.get("y", 0)-py, slot=[x, y])

    def sort_key(batch):
        a = batch[0]
        shot = a["shot_id"] or a["filename"]
        # E.g. the J01 variants from different passes sit together, without changing their shot IDs.
        code = re.search(r"(?:^|_)([A-Za-z]+\d{2,})[a-z]?$", shot)
        return (code[1] if code else shot, shot, a.get("ver") or "", a["id"])

    # Read left to right, wrapping whole sections. Equal column widths keep headings aligned.
    across = max(1, ceil(sqrt(len(names))))
    cols = min(10, max(PER_ROW, ceil(sqrt(max(map(len, groups.values()), default=1) * 1.3))))
    width = cols*(CARD_W+GAP)-GAP+40
    top = bottom = 0
    for i, name in enumerate(names):
        if i and not i % across:
            top = bottom + COL_GAP
        x = (i % across)*(width + COL_GAP)
        batches = sorted(groups[name].values(), key=sort_key)
        count = sum(map(len, batches))
        if unified:
            bands, slots, height = _segment_bands(batches, cols, rules)
        else:
            height = ceil(len(batches)/cols)*(CARD_H+GAP) + 160
            slots = [(batch, 150+j//cols*(CARD_H+GAP), j%cols, None) for j, batch in enumerate(batches)]
        key = "segment:"+name
        prev = boxes.get(name, {})
        label = name or "Unassigned"
        box = dict(id=prev.get("id") or "n"+uuid.uuid4().hex[:10], type="section", segment=name, key=key,
                   title=f"{label} · {count} file{'s' if count != 1 else ''}", w=width, h=height,
                   cols=cols, count=len(batches), assets=count)
        if unified:
            box["bands"] = bands
        position(box, prev, x, top)
        result.append(box)
        columns.append({"column": label, "count": count})
        bottom = max(bottom, top+height)
        for batch, dy, col, band in slots:
            a = batch[0]
            prev = old.get(a["id"], {})
            nid = prev.get("id")
            if not nid or nid in used:
                nid = "n"+uuid.uuid4().hex[:10]
            used.add(nid)
            node = dict(prev, id=nid, type="asset", asset_id=a["id"], path=a["rel"], lane=key, box=key,
                        w=prev.get("w", CARD_W), h=prev.get("h", CARD_H))
            for field in ("stack", "ver", "shot"):
                node.pop(field, None)
            if a["shot_id"]:
                node.update(shot=a["shot_id"], stack=[v["id"] for v in batch])
                if expanded and a["ver"]:
                    node["ver"] = a["ver"]
            if unified:
                node["phase"], node["craft"] = a["classification"]
                node["band"] = band
                node["lane"] = json.dumps([name, *a["classification"]])
            position(node, prev, x+20+col*(CARD_W+GAP), top+dy)
            result.append(node)
            for asset in batch:
                card_for_asset[asset["id"]] = nid
    # When two files share a card their display endpoints become identical.
    # Retain the actual file IDs so expanding the stack restores each wire.
    for edge in doc["edges"]:
        for end in ("from", "to"):
            anchor = end + "_asset_id"
            aid = edge.get(anchor, old_endpoints.get(edge[end]))
            if aid in card_for_asset:
                edge[anchor] = aid
                edge[end] = card_for_asset[aid]
    if not saved:
        doc["view"] = {}
    doc.update(nodes=result+keep, auto=True, compact=False, expand=expanded, homes=homes,
               segment_layout=info, layout=LAYOUT, rules="segments")
    out = write(folder, cid, doc, doc["rev"])
    return dict(added=len(set(map(int, homes))-set(old)), moved=1, hidden_skipped=skipped,
                columns=columns, rev=out["rev"], nodes=len(out["nodes"]))


def arrange(folder: Path, db_path: Path, cid: str, by: str = "auto", only_missing: bool = True,
            depth: int = 2, columns: list | None = None, expand: bool | None = None,
            scene_order: list | None = None) -> dict:
    """Place assets on the board in labelled sections. Never touches the assets themselves.

    by="auto" (the default, and what the page runs on open): the Gallery's own organisation decides.
      row      one per station = the folder (first `depth` path parts)
      section  the station's lanes, read from its subfolders (see lanes()): Inputs, Takes, Review boards,
               then Picks; split further by Segment (`scene`) where one is set
      card     one per shot: versions that share a `shot_id` share a card (its `stack`); the page shows the pick
               (hero, then accepted), else a video, else the newest
    A card whose pick is set moves to its station's Picks section (see _sync_picks).
    by="folder"/"scene"/"status" and `columns` (label + regex on the relative path) remain for one-off layouts.

    A section remembers its `key`: later runs add new assets to the section they belong to and push lower
    rows down, so cards the director moved stay where he put them. only_missing=False lays everything out
    again as new sections.
    """
    doc = read(folder, cid)
    if by in ("auto", "unified") and not columns:
        if _segment_layout(folder, cid):
            return _arrange_segments(folder, db_path, cid, doc, expand, scene_order)
        if by == "unified" or (doc.get("segment_layout") or {}).get("mode") == "unified":
            return _arrange_segments(folder, db_path, cid, doc, expand, scene_order, unified=True)
    hidden = _hidden(folder)
    doc["ver_rx"] = VER
    if expand is not None and bool(expand) != bool(doc.get("expand")):
        # compact = one card per shot; expanded = one card per version of a shot. Same files, laid out again:
        # the cards and sections this module made are dropped, notes and drafts stay.
        doc["expand"] = bool(expand)
        doc["nodes"] = [n for n in doc["nodes"] if not (n.get("type") == "asset" or (n.get("type") == "section" and (n.get("key") or n.get("stage") or n.get("station"))))]
    auto = by == "auto" and not columns
    rows = _assets(db_path, folder)
    relaid = False
    # where each file sat when its card was placed; a file moved to another folder since then means the board
    # no longer mirrors the folders, so it is laid out again ("slow to adapt")
    home = {a["id"]: a["rel"].rpartition("/")[0] for a in rows}
    had_homes = "homes" in doc
    if auto and doc.get("auto"):
        homes = doc.get("homes") or {}
        if any(homes[k] != home.get(int(k), homes[k]) for k in homes if k.isdigit()):
            doc["nodes"] = [n for n in doc["nodes"] if not (n.get("type") == "asset" or (n.get("type") == "section" and (n.get("key") or n.get("stage") or n.get("station"))))]
            relaid = True
    if auto and doc.get("auto") and not relaid:
        # lay it out again when the layout is an older one, or a card's folder has since been hidden
        off = {a["id"] for a in rows if hidden(a["rel"].rpartition("/")[0])}
        relaid = int(doc.get("layout") or 0) != LAYOUT or doc.get("rules") != stage_rules(folder)["sig"] or any(   # or the sorting rule changed

            n.get("type") == "asset" and ({n.get("asset_id"), *(n.get("stack") or [])} & off) for n in doc["nodes"])
        if relaid:
            doc["nodes"] = [n for n in doc["nodes"] if not (n.get("type") == "asset" or (n.get("type") == "section" and (n.get("key") or n.get("stage") or n.get("station"))))]
    ex = bool(doc.get("expand"))
    skey = (lambda k, a: (k, a["shot_id"], a.get("ver"), a["id"])) if ex else (lambda k, a: (k, a["shot_id"]))
    nodes = doc["nodes"]
    on_board = set()
    for n in nodes:
        if n.get("type") == "asset":
            on_board.add(n.get("asset_id"))
            on_board.update(n.get("stack") or [])
    if not only_missing:
        on_board = set()
    secs = {n["key"]: n for n in nodes if n.get("type") == "section" and n.get("key") and only_missing}
    # versions stack inside their own lane: an input or a review board named LF01 is not a version of the LF01 take
    shots = {((n.get("lane"), n.get("shot"), n.get("ver"), n.get("asset_id")) if ex else (n.get("lane"), n.get("shot"))): n
             for n in nodes if n.get("type") == "asset" and n.get("shot") and only_missing}
    pats = [(c["label"], re.compile(c["match"])) for c in (columns or [])]
    order: list[str] = [c["label"] for c in (columns or [])]
    lane_rx = lanes(folder) if by == "auto" and not pats else []
    lane_pos = {label: i + 1 for i, (label, _) in enumerate(lane_rx)}
    rules = stage_rules(folder) if auto else None
    stage_order = rules["order"] if auto else []
    if auto:
        lane_pos[rules["tests_lane"]] = lane_pos.get("Takes", 50) - 0.5      # tests sit just above the real takes
    groups: dict[str, list[dict]] = {}
    status: dict[int, str] = {}
    skipped = added = 0
    stations: dict[str, str] = {}          # each stage's first station, so loose files join it as a lane
    if auto:
        for a in rows:
            pp = a["rel"].split("/")
            if len(pp) > 1 and not hidden(a["rel"].rpartition("/")[0]) and a.get("media_type") != "audio":
                st, head = stage_of(a["rel"], a.get("media_type"), rules), "/".join(pp[:-1][1:depth]) or pp[0]
                stations[st] = min(stations.get(st, head), head)
    for a in rows:
        status[a["id"]] = a.get("status")
        parent = a["rel"].rpartition("/")[0]
        if hidden(parent):
            skipped += 1
            continue
        if a["id"] in on_board or a.get("media_type") == "audio":
            continue
        if pats:
            key = next((lab for lab, rx in pats if rx.search(a["rel"])), "Not placed")
        elif by in ("auto", "folder"):
            parts = a["rel"].split("/")
            key = "/".join(parts[:-1][:depth]) or "(top folder)"
            if auto and len(parts) > 1:        # "Production / generation": the stage, then the station folder below its top folder
                stage = stage_of(a["rel"], a.get("media_type"), rules)
                key = stage + " / " + ("/".join(parts[:-1][1:depth]) or parts[0])
            elif auto:                         # loose in the project folder: its stage from what it is, packed with the rest
                stage = stage_of(a["rel"], a.get("media_type"), rules)
                key = stage + " / " + (stations[stage] + " · " + LOOSE if stage in stations else LOOSE)
            if by == "auto":
                sub = "/".join(parts[depth:]) if len(parts) > depth else ""
                lane = next((label for label, rxs in lane_rx if any(rx.search(sub) for rx in rxs)), None)
                if TESTS_OWN_BOX and auto and len(parts) > 1 and stage == "Production" and rules["tests"].search(sub or parts[-1]):
                    lane = rules["tests_lane"]      # scouts, probes and failed takes: footage, kept apart from the real takes
                if not lane and auto and len(parts) - 1 > depth:     # no lane claims it: its own sub-folder is the group
                    lane = parts[depth]
                if lane:
                    key += " · " + lane
                if a.get("scene"):
                    key += " · " + a["scene"]
        else:
            key = a.get(by) or f"(no {by})"
        if a.get("shot_id") and skey(key, a) in shots:      # a new version of a shot already on the board
            shots[skey(key, a)].setdefault("stack", []).append(a["id"])
            added += 1
            continue
        groups.setdefault(key, []).append(a)

    def rank(k):
        st, _, rest = k.partition(" · ")
        stg = _stage_of(k)
        return (stage_order.index(stg) if stg in stage_order else len(stage_order), st, lane_pos.get(rest.partition(" · ")[0], 0 if not rest else 99 if rest.startswith(PICKS) else 50), rest)
    keys = [k for k in order if k in groups] + sorted((k for k in groups if k not in order and k != "Not placed"), key=rank)
    if "Not placed" in groups and "Not placed" not in keys:
        keys.append("Not placed")
    summary = []
    y = max([n.get("y", 0) + n.get("h", CARD_H) for n in nodes], default=-200) + 200
    x, row_h, last = 0, 0, None
    for k in keys:
        items = groups[k]
        sec = secs.get(k)
        if sec is None:
            head = k.partition(" · ")[0] if (pats or by == "auto") else k.split("/")[0]
            n_cards = len({skey(k, a) if a.get("shot_id") else a["id"] for a in items})
            cols = min(8 if auto else 12, max(min(PER_ROW, n_cards), int((n_cards * 1.6) ** 0.5)))
            w = cols * CARD_W + (cols - 1) * GAP
            rows = -(-n_cards // cols)
            h = rows * (CARD_H + GAP) + 24
            keyed = [t for t in nodes if t.get("type") == "section" and t.get("key")]
            row = [t for t in keyed if t["key"].partition(" · ")[0] == head] if auto else []
            if auto:                                 # _pack gives it its place in the tree
                sx, sy = -20, max([t.get("y", 0) + t.get("h", CARD_H) for t in nodes], default=0) + STAGE_GAP
            else:
                if last is not None and head != last:
                    x, y, row_h = 0, y + row_h + 220, 0
                sx, sy = x - 20, y - 20
                x += w + COL_GAP
                row_h = max(row_h, h)
            last = head
            sec = {"id": "n" + uuid.uuid4().hex[:10], "type": "section", "x": sx, "y": sy, "w": w + 40,
                   "h": h, "key": k, "cols": cols, "count": 0, "assets": 0, "title": ""}
            nodes.append(sec)
            secs[k] = sec
        for a in sorted(items, key=lambda a: (a.get("shot_id") or "~", a.get("ver") or "", a["id"])) if ex else items:
            if a.get("shot_id") and skey(k, a) in shots:
                shots[skey(k, a)].setdefault("stack", []).append(a["id"])
            else:
                _place(doc, sec, a)
                if a.get("shot_id"):
                    shots[skey(k, a)] = nodes[-1]
        _retitle(sec, len(items))
        added += len(items)
        summary.append({"column": k, "count": len(items)})
    moved = _sync_picks(doc, status) if PICKS_OWN_BOX and by == "auto" and not pats else 0
    if by == "auto" and not pats:
        added += 1 if (relaid or int(doc.get("layout") or 0) != LAYOUT) and not added else 0     # a re-laid board is a change to save
        doc["auto"], doc["layout"], doc["rules"] = True, LAYOUT, stage_rules(folder)["sig"]
        placed = set()
        for n in doc["nodes"]:
            if n.get("type") == "asset":
                placed.add(n.get("asset_id")); placed.update(n.get("stack") or [])
        doc["homes"] = {str(i): home[i] for i in placed if i in home}
        added += 1 if not had_homes and not added else 0       # first time: save where the cards' files sit
        used = {n.get("box") for n in doc["nodes"] if n.get("type") == "asset"}
        doc["nodes"][:] = [n for n in doc["nodes"] if not (n.get("type") == "section" and n.get("key") and " / " in n["key"] and n["key"] not in used)]   # no empty boxes
        try:
            boards = json.loads((folder / ".vc_meta" / "scan.json").read_text()).get("compact_boards")
        except (OSError, ValueError, AttributeError):
            boards = None
        compact = isinstance(boards, list) and cid in boards
        if compact and not doc.get("compact"):
            doc["view"] = {}
            moved += 1
        doc["compact"] = compact
        _pack(doc, stage_order, rank, compact)
        _fit_stages(doc, stage_order)
    if not added and not moved and doc.get("rev"):
        return {"added": 0, "moved": 0, "hidden_skipped": skipped, "columns": [], "rev": doc.get("rev", 0), "nodes": len(nodes)}
    saved = write(folder, cid, doc)
    return {"added": added, "moved": moved, "hidden_skipped": skipped, "columns": summary, "rev": saved["rev"], "nodes": len(saved["nodes"])}


def plan(folder: Path, db_path: Path, columns: list) -> dict:
    """Dry run of arrange(columns=...): counts per column and the unplaced paths, nothing written."""
    hidden, pats = _hidden(folder), [(c["label"], re.compile(c["match"])) for c in columns]
    counts, unplaced, skipped = {c["label"]: 0 for c in columns}, [], 0
    for a in _assets(db_path, folder):
        parent = a["rel"].rpartition("/")[0]
        if hidden(parent):
            skipped += 1
            continue
        lab = next((l for l, rx in pats if rx.search(a["rel"])), None)
        if lab:
            counts[lab] += 1
        else:
            unplaced.append(a["rel"])
    return {"counts": counts, "unplaced": unplaced, "hidden_skipped": skipped}


# ---- HTTP (state = the server's STATE; dispatch hooks in vc_gallery_serve) ----

def _cid(path: str, tail: str = "") -> str | None:
    rest = path[len("/api/canvas/"):]
    if tail:
        if not rest.endswith("/" + tail):
            return None
        rest = rest[:-len(tail) - 1]
    return rest if ID.match(rest) else None


def handle_get(handler, path: str, state) -> bool:
    if path == "/canvas":
        handler._send_file(PAGE, no_cache=True)
        return True
    if not path.startswith("/api/canvas"):
        return False
    # Snapshot all project-dependent inputs together. Thumbnail I/O and HTTP
    # response writes do not need the project lock.
    with state._lock:
        if _wrong_folder(handler, state):
            return True
        folder = state.folder
        if folder is None:
            handler._send_error_json(409, "no working folder set")
            return True
        if path == "/api/canvas/assets/index":
            cache = state.thumb_dir
            rows = state.conn().execute(
                "SELECT id,filename,file_path,media_type,status,scene,shot_id,thumb_path,"
                "first_seen_at,file_modified_at FROM assets ORDER BY id").fetchall()
    if path == "/api/canvas/assets/index":
        try:
            atlas = json.loads((cache / "canvas-atlas.json").read_text())
        except (OSError, ValueError):
            atlas = {}
        items = []
        for row in rows:
            a = dict(row)
            thumb = a.pop("thumb_path") or hashlib.sha1(a["file_path"].encode()).hexdigest()+".jpg"
            a["thumb_url"], a["media_url"] = "/thumb/"+thumb, f"/media/{a['id']}"
            tile = atlas.get(str(a["id"]))
            if tile and tile[0] == thumb:
                try:
                    if (cache/thumb).stat().st_mtime_ns == tile[1] and (cache/tile[3]).is_file():
                        a["tile"] = tile[2:]
                except OSError:
                    pass
            items.append(a)
        handler._send_json(200, {"items": items})
        return True
    if path == "/api/canvas":
        handler._send_json(200, {"folder": str(folder), "canvases": listing(folder)})
        return True
    cid = _cid(path)
    if not cid:
        handler._send_error_json(404, "no such board")
        return True
    try:
        handler._send_json(200, read(folder, cid))
    except ValueError:
        handler._send_error_json(500, "board file is damaged")
    return True


def _wrong_folder(handler, state):
    # Preserve the unscoped command-line API. The Gallery sends its opening
    # path on every board mutation, including saves triggered on unload.
    expected = handler.headers.get("X-Gallery-Folder")
    if expected is not None and unquote(expected) != str(state.folder):
        handler._send_error_json(409, "Gallery project changed. Reload before editing this board.")
        return True
    return False


def handle_post(handler, path: str, state) -> bool:
    if not path.startswith("/api/canvas/"):
        return False
    if state.folder is None:
        handler._send_error_json(409, "no working folder set")
        return True
    if int(handler.headers.get("Content-Length") or 0) > MAX_BYTES:
        handler._send_error_json(413, "board too large")
        return True
    body = handler._read_json_body()
    # Serialize revision checks and writes with set_folder, but never wait
    # for an incoming request body while holding the project lock.
    with state._lock:
        if _wrong_folder(handler, state):
            return True
        return _post_board(handler, path, state, body)


def _post_board(handler, path, state, body):
    cid = _cid(path, "arrange")
    if cid:
        try:
            by = body.get("by") or "auto"
            if body.get("create_only") and (read(state.folder, cid).get("rev") or
                                             (_dir(state.folder) / f"{cid}.json").exists()):
                raise RuntimeError("stale")
            # Only the Gallery's first automatic layout opts in. Preserve older
            # boards, including intentionally blank manual ones, on sync.
            if by == "auto" and cid == "main" and not body.get("columns"):
                doc = read(state.folder, cid)
                if not doc.get("rev") and not doc.get("nodes"):
                    try:
                        compact = json.loads((state.folder / ".vc_meta/scan.json").read_text()).get("compact_boards")
                    except (OSError, ValueError, AttributeError):
                        compact = None
                    if not isinstance(compact, list) or cid not in compact:
                        by = "unified"
            handler._send_json(200, arrange(state.folder, state.db_path, cid, by,
                                            body.get("only_missing", True) is not False, int(body.get("depth") or 2),
                                            body.get("columns"), body.get("expand"), body.get("scene_order")))
        except RuntimeError as e:
            if str(e) != "stale":
                raise
            handler._send_error_json(409, "board changed while arranging; sync again")
        except (re.error, KeyError, TypeError, ValueError) as e:
            handler._send_error_json(400, f"bad arrange request: {e}")
        return True
    cid = _cid(path)
    if not cid:
        handler._send_error_json(404, "no such board")
        return True
    try:
        handler._send_json(200, write(state.folder, cid, body, body.get("rev")))
    except RuntimeError:
        handler._send_error_json(409, "this board was saved somewhere else since you opened it; reload")
    return True


def handle_delete(handler, path: str, state) -> bool:
    if not path.startswith("/api/canvas/"):
        return False
    cid = _cid(path)
    with state._lock:
        if _wrong_folder(handler, state):
            return True
        if state.folder is None or not cid or not trash(state.folder, cid):
            handler._send_error_json(404, "no such board")
            return True
    handler._send_json(200, {"ok": True})
    return True
