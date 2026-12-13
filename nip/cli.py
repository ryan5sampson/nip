"""NIP command line: ingest, watch, reparse, retranscribe, report, list, finalize."""
import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date
from pathlib import Path

from nip.commands import apply_cut_edits, apply_overrides, build_edit, clip_name, drop_loops, kept_pieces, kept_ranges, made_up, norm, respell, timeline, unmarked

HOME = Path(os.environ.get("NIP_HOME", Path.home() / "NIP")).expanduser()  # this computer's own: its settings, caches and footage mid-transcribing
SETTINGS = json.loads((HOME / "settings.json").read_text()) if (HOME / "settings.json").exists() else {}
CONFIGURED = bool(os.environ.get("NIP_WORK") or SETTINGS.get("workspace"))
WORK = Path(os.environ.get("NIP_WORK") or SETTINGS.get("workspace") or HOME).expanduser()  # the shared folder: everything that matters lives here, so sharing it shares the lot
INBOX, STAGING = HOME / "inbox", HOME / "transcribing"  # footage on this computer, on its way to the workspace
DATA, BRAND = WORK / "App Data", WORK / "Brand"  # what only the app touches sits out of the way; what the user opens sits at the top
LIBRARY = DATA / "Projects"
FINAL = WORK / "Library"  # kept clips, as their own files
SHELVES = ("Unused", "Used")  # the library's two folders; a bundle's folder sits in one, moved by the app or by hand in Drive
EXPORTS = HANDOFFS = WORK / "Exports"  # everything headed to CapCut: picked clips and NIP's edits, a folder each
DRIVE_INBOX = WORK / "Inbox" if CONFIGURED else None  # footage added to the shared folder, from a phone or anywhere
VIDEOS = WORK / "Videos"  # finished videos, a folder each
PHOTOS = WORK / "Photos"  # photos from the inbox, a named folder each
DRAFTS = DATA / "Drafts"  # not on the shelf until the user has read the captions
VIDEO_SHELVES = ("Drafts", "Unposted", "Posted")
STYLE, CAPTION_EDITS = BRAND / "Caption Style.md", DATA / "Caption Edits.json"  # how captions should sound, and what the user changed in drafts
MUSIC, LOOK = BRAND / "Music", BRAND / "Video Look.json"  # tracks for finished videos, and how their text looks
FINISHER = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"  # shortcut: Homebrew's path only, the plain ffmpeg can't draw text; look it up on PATH if it's ever installed elsewhere
LOOK_START = {  # captions and the hook title, sized for a 1080 x 1920 frame; Brand/Video Look.json overrides any of these
    "font": "Avenir Next Heavy", "bold": False, "uppercase": False,
    "size": 100, "color": "#FFFFFF", "highlight": "#C6F432", "pop": True,  # the word being said, in the brand's green, a touch bigger as it lands
    "outline": "#000000", "outline_size": 6, "shadow": 2,
    "position": 0.65, "side_margin": 110,  # bottom of the text at 65% down, clear of the apps' buttons, name and caption below and on the right
    "words_at_once": 3, "hook_size": 92, "hook_top": 300, "hook_seconds": 3, "music_volume": 0.2,
    "cover_size": 140, "cover_center": 0.4}  # the cover title: big, in the middle 3:4 the profile grids show
LOOK_HELP = {  # written into the file beside the settings, so it explains itself
    "font": "Any font on this Mac, or one you put in Brand/Fonts. Bold, simple sans-serif fonts read best on a phone.",
    "bold": "true to make the font bolder; leave false for a font that's already heavy, like Avenir Next Heavy.",
    "uppercase": "true for ALL CAPS captions.",
    "size": "Caption text height in pixels on a 1080 x 1920 video. 80 to 110 reads well on a phone.",
    "color / highlight": "The text, and the word being said. Hex colors, like #FFFFFF.",
    "pop": "true makes the word being said grow a little as it's spoken.",
    "outline / outline_size / shadow": "The dark edge that keeps text readable on any background, and a soft shadow under it.",
    "position": "How far down the bottom of the captions sits, from 0 (top) to 1 (bottom). Above 0.75 risks hiding behind the apps' captions and buttons.",
    "side_margin": "Space kept clear on each side, in pixels. TikTok's buttons take about 120 on the right.",
    "words_at_once": "How many words show at a time. 2 to 4 keeps it to one line.",
    "hook_size / hook_top / hook_seconds": "The title at the start: its size, how far from the top (TikTok and Instagram cover about the top 200), and how long it shows.",
    "music_volume": "Music loudness under your voice, from 0 to 1. It also dips while you talk.",
    "cover_size / cover_center": "The cover's title: its size, and how far down its middle sits, from 0 (top) to 1 (bottom). Profile grids show only the middle of a cover, about 0.12 to 0.88, and the apps' buttons cover the bottom, so 0.35 to 0.5 is safe. Three to six words read best."}
INDEX = HOME / "clips-index.json"  # every clip's info, kept here so search works with the library offline
SNAP = 0.5  # a sliver of cut this short between a kept range and the footage beside it isn't meant to be there
VOCABULARY = BRAND / "Vocabulary.txt"
VOCABULARY_START = """# Words Footage Flow should spell your way. One per line.
# A word on its own helps the transcription hear it, and fixes its spelling and capitals.
# "what it hears = how it's spelled" fixes a mistake. Changes show as soon as you reload the page.
"""
UNREADABLE = DATA / "Unreadable"  # inbox files ffmpeg can't read are set aside here
VIDEO = {".mov", ".mp4", ".m4v"}
MODEL = "mlx-community/whisper-large-v3-turbo"
PROMPT = "NIP. Take one. Take two. Scratch that. Reset. NIP, this is"
TRASH = Path.home() / ".Trash"
STAGES = ("inbox", "processing", "completed")  # footage moves through these; any can be deleted to the Trash. Completed means its clips are in the library
SHORT_SIDE = 1080  # Reels, TikTok and Shorts all play 1080x1920; more is wasted on them
HW = ["-hwaccel", "videotoolbox"] if sys.platform == "darwin" else []  # 4K HDR in software took minutes a clip, not seconds


def load(p):
    return json.loads(p.read_text())


def save(p, data):
    tmp = p.with_name(f".{p.name}.{time.time_ns()}")  # swapped in whole: a crash can't leave half a file, and nobody reads one
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, p)


def decisions(clip):
    """Voice decisions with the user's hand edits on top (all kept through reparse)."""
    e = apply_overrides(clip["edit"], clip.get("overrides", {}))
    e["labels"] = clip.get("labels", [])  # descriptions the user gave stretches of footage; Reset keeps them
    merged = clip.get("my_merges", [])
    e["splits"] = sorted([{"t": m["t"], "why": "divider"} for m in e["markers"] if m.get("label") == "divider"
                          and not any(abs(m["t"] - t) < 0.01 for t in merged)]
                         + [{"t": t, "why": "split by you"} for t in clip.get("my_splits", [])], key=lambda s: s["t"])
    return apply_cut_edits(e, clip.get("restored_cuts", []), clip.get("my_cuts", []), clip.get("my_keeps", []), clip.get("my_restores", []))


HAND = ("overrides", "restored_cuts", "my_cuts", "my_keeps", "my_splits", "my_restores", "my_merges")  # the user's hand edits on a clip, on top of the voice edit
UNDOABLE = HAND + ("labels",)


def remember(clip):
    """Before a hand edit: save the clip's edits for Undo (the last 100), and forget what Redo had."""
    clip["undo"] = (clip.get("undo", []) + [{k: copy.deepcopy(clip[k]) for k in UNDOABLE if k in clip}])[-100:]
    clip["redo"] = []


def step(clip, back):
    """Undo (back) or redo the last hand edit on this clip."""
    src, dst = ("undo", "redo") if back else ("redo", "undo")
    if not clip.get(src):
        raise ValueError(f"nothing to {src}")
    state = clip[src].pop()
    clip[dst] = clip.get(dst, []) + [{k: copy.deepcopy(clip[k]) for k in UNDOABLE if k in clip}]
    for k in UNDOABLE:
        clip.pop(k, None)
    clip.update(state)


def clean_override(body, duration):
    """Validate a hand edit to a take; raises ValueError on anything unexpected."""
    out = {}
    if "keep" in body:
        if not isinstance(body["keep"], bool):
            raise ValueError("keep must be true or false")
        out["keep"] = body["keep"]
    for k in ("start", "end"):
        if k in body:
            v = body[k]
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= duration:
                raise ValueError(f"{k} must be a time inside the video")
            out[k] = round(float(v), 2)
    if "name" in body:
        if not isinstance(body["name"], str) or len(body["name"]) > 80:
            raise ValueError("name must be text, 80 characters at most")
        out["name"] = body["name"].strip()
    return out


def override_take(clip, at, body):
    """Change one take (found by its original start, `at`) with the validated fields in body."""
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        raise ValueError("at must be the take's original start time")
    t = next((t for t in decisions(clip)["takes"] if abs(t["at"] - at) < 0.01), None)
    if t is None:
        raise ValueError(f"no take starts at {at}")
    overrides = clip.setdefault("overrides", {})
    key = str(round(float(t["at"]), 2))
    o = {**overrides.get(key, {}), **clean_override(body, clip["duration"])}
    if o.get("start", t["start"]) >= o.get("end", t["end"]):
        raise ValueError("a take must start before it ends")
    overrides[key] = o


def is_range(clip, start, end):
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (start, end)) and 0 <= start < end <= clip["duration"]


def add_cut(clip, start, end, layer="my_cuts"):  # layer "my_keeps" marks it keep instead
    if not is_range(clip, start, end):
        raise ValueError("a range must end after it starts, inside the video")
    if layer == "my_keeps":
        start, end = snap(clip, start, end)
    r = {"start": round(float(start), 2), "end": round(float(end), 2)}
    clip.setdefault(layer, []).append(r)
    if layer == "my_keeps":  # keeping footage brings it back if it was cut
        clip.setdefault("my_restores", []).append(dict(r))
    elif layer == "my_cuts" and clip.get("my_restores"):  # and the newest mark wins: cutting it takes it out again
        clip["my_restores"] = [{"start": a, "end": b} for x in clip["my_restores"] for a, b in kept_ranges(x, [r])]


def snap(clip, a, b):
    """Stretch a range that ends in cut footage over a sliver left between it and the footage beside it. Selections stop
    at words and cuts rarely do, so "up to the clip" falls just short. A whole word in the sliver stays cut: it wasn't selected."""
    pieces = kept_pieces(decisions(clip))
    cut_at = lambda t: not any(p - 0.01 <= t <= q + 0.01 for p, q in pieces)
    whole_word = lambda x, y: any(x <= w["start"] and w["end"] <= y for w in clip["words"])
    start, end = a, b
    for p, q in pieces:
        if cut_at(a) and 0 < a - q < SNAP and not whole_word(q, a):
            start = q
        if cut_at(b) and 0 < p - b < SNAP and not whole_word(b, p):
            end = p
    return start, end


def merge(clip, start, end, name=""):
    """Make start..end one clip: bring back anything cut inside it and remove the splits and spoken dividers between.
    It's keep if any of it was, and takes name."""
    spans = [s for s in timeline(decisions(clip), clip["duration"]) if not s["gap"] and s["a"] < end - 0.05 and s["b"] > start + 0.05]
    add_cut(clip, start, end, "my_keeps" if any(s["keep"] for s in spans) else "my_restores")
    inside = lambda t: start + 0.05 < t < end - 0.05
    clip["my_merges"] = clip.get("my_merges", []) + [s["t"] for s in decisions(clip)["splits"] if s["why"] == "divider" and inside(s["t"])]
    clip["my_splits"] = [t for t in clip.get("my_splits", []) if not inside(t)]
    if name:
        set_label(clip, start, end, name)


def set_label(clip, start, end, text):
    """Describe a stretch of footage; replaces any label already on it, and empty text removes it."""
    if not is_range(clip, start, end) or not isinstance(text, str) or len(text) > 200:
        raise ValueError("a label needs a range inside the video and text of 200 characters at most")
    clip["labels"] = [l for l in clip.get("labels", []) if not start <= (l["start"] + l["end"]) / 2 <= end]
    if text.strip():
        clip["labels"].append({"start": round(float(start), 2), "end": round(float(end), 2), "text": text.strip()})


def restore_cut(clip, start):
    if not any(isinstance(start, (int, float)) and abs(c["start"] - start) < 0.01 for c in clip["edit"]["cuts"]):
        raise ValueError(f"no voice cut starts at {start}")
    clip.setdefault("restored_cuts", []).append(round(float(start), 2))


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def file_format(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["format"]


def probe(path):
    fmt = file_format(path)
    return float(fmt["duration"]), fmt.get("tags", {}).get("creation_time", "")


def camera(path):
    """The tag for what filmed this, as a list; empty for anything else, like a screen recording."""
    model = file_format(path).get("tags", {}).get("com.apple.quicktime.model", "").lower()
    return ["iphone"] if "iphone" in model else ["meta glasses"] if "meta" in model or "ray-ban" in model else []


def vocabulary():
    """The user's words: (how each is written, for Whisper's prompt; the spellings for respell)."""
    written, spellings = [], {}
    for line in (VOCABULARY.read_text() if VOCABULARY.exists() else VOCABULARY_START).splitlines():
        heard, _, right = line.split("#")[0].rpartition("=")
        if right := right.strip():
            written += [right] if right not in written else []
            spellings |= {norm(s): right for s in (heard, right) if norm(s)}
    return written, spellings


def readable(path):
    try:
        return probe(path)[0] > 0
    except (subprocess.CalledProcessError, KeyError, ValueError):
        return False


WHISPER = threading.Lock()  # the inbox and captions both transcribe; the model runs one at a time


def transcribe(path):
    try:
        import mlx_whisper
    except ImportError:
        raise RuntimeError("mlx-whisper isn't installed. It needs an Apple Silicon Mac: pip install -e .")  # not sys.exit: it would silently end the app's inbox thread
    with WHISPER:
        r = mlx_whisper.transcribe(str(path), path_or_hf_repo=MODEL, word_timestamps=True,  # the prompt biases it to the user's words
                                   initial_prompt=f"{', '.join(vocabulary()[0])}. {PROMPT}", condition_on_previous_text=False)
    words, noise = [], []
    for s in r["segments"]:
        seg = [{"w": w["word"].strip(), "start": round(w["start"], 2), "end": round(w["end"], 2), "p": round(w["probability"], 2)}
               for w in s.get("words", [])]
        (noise if made_up(seg) else words).extend(seg)
    words, loops = drop_loops(words)
    return words, sorted(noise + loops, key=lambda w: w["start"])  # (speech, what Whisper made up from silence or noise)


def settled(p):
    # AirDrop and Drive sync write files gradually; wait until a file stops changing.
    return time.time() - p.stat().st_mtime > 10


def ingest():
    batches = {}  # project folder name -> videos
    for p in sorted(INBOX.iterdir()):
        if p.is_dir():
            vids = [v for v in sorted(p.iterdir()) if v.suffix.lower() in VIDEO]
            if vids and all(settled(v) for v in vids):
                batches[p.name] = vids
        elif p.suffix.lower() in VIDEO and settled(p):  # each loose video is its own project until bundled
            batches[f"{date.today()}_{slug(p.stem)}"] = [p]
    for name, vids in batches.items():
        if bad := [v for v in vids if not readable(v)]:  # e.g. an AirDrop that never finished; the rest still process
            UNREADABLE.mkdir(parents=True, exist_ok=True)
            for v in bad:
                dest = UNREADABLE / v.name
                shutil.move(v, dest.with_stem(f"{dest.stem} {time.time_ns()}") if dest.exists() else dest)
                print(f"inbox: {v.name} isn't a video ffmpeg can read; moved to {UNREADABLE}")
            continue
        process(new_project(name), vids)
        if vids[0].parent != INBOX and not any(vids[0].parent.iterdir()):
            vids[0].parent.rmdir()


def fetch():
    """Bring what's in the Inbox folder on Drive into the local inbox. Each video is copied whole first, and only then deleted from Drive."""
    if not FINAL.parent.is_dir():  # Drive isn't running; creating folders here would only confuse it
        return
    DRIVE_INBOX.mkdir(exist_ok=True)
    tmp = HOME / ".fetching"  # not in the inbox: it would start on a folder still copying
    for p in sorted(DRIVE_INBOX.glob("[!.]*")):
        vids = [v for v in sorted(p.iterdir()) if v.suffix.lower() in VIDEO] if p.is_dir() else [p] * (p.suffix.lower() in VIDEO)
        if not vids or not all(settled(v) for v in vids):
            continue
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for v in vids:
            shutil.copy2(v, tmp)
            if (tmp / v.name).stat().st_size != v.stat().st_size:
                raise OSError(f"{v.name} didn't copy whole, so it stays on Drive")
        move_free(tmp, INBOX, p.name) if p.is_dir() else move_free(tmp / p.name, INBOX)
        for v in vids:
            v.unlink()
        if p.is_dir() and not any(p.iterdir()):
            p.rmdir()
        shutil.rmtree(tmp, ignore_errors=True)


def rescue():
    """Footage whose transcribing here was interrupted (the app quit, or Whisper crashed) goes back to the inbox. Only this computer's own
    staging is looked at: a project in the shared folder with no project.json yet could be another computer's."""
    for p in STAGING.iterdir() if STAGING.exists() else []:
        if (p / "project.json").exists():  # transcribed, but the copy to the workspace failed
            publish(p)
        elif (p / "raw").is_dir():
            for v in (p / "raw").iterdir():
                if v.suffix.lower() in VIDEO:
                    move_free(v, INBOX)
            shutil.rmtree(p)  # only what NIP made is left


def new_project(name):
    proj = free_path(name, STAGING)
    (proj / "raw").mkdir(parents=True)
    return proj


def free_path(name, root=None):
    root = root or LIBRARY
    p, n = root / name, 2
    while p.exists():
        p, n = root / f"{name}-{n}", n + 1
    return p


def publish(proj):
    """A transcribed project goes into the shared folder whole: built beside it and renamed in, so no other computer sees half of one."""
    info = load(proj / "project.json")
    dest = free_path(f"{proj.name}_{slug(info['description'])}" if info["description"] else proj.name)
    tmp = LIBRARY.parent / ".building" / proj.name
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.parent.mkdir(exist_ok=True)
    shutil.copytree(proj, tmp, copy_function=shutil.copyfile)  # not copy2: Drive's own file ids must not come along
    tmp.rename(dest)
    shutil.rmtree(proj)
    return dest


def process(proj, vids):
    info = {"description": None, "tags": [], "clips": [], "stage": "inbox"}
    clips = []
    for v in vids:
        dest = proj / "raw" / v.name
        shutil.move(v, dest)
        duration, created = probe(dest)
        clips.append((created or dest.name, dest, duration))
    for created, dest, duration in sorted(clips):  # filming order
        print(f"transcribing {dest.name} ({duration / 60:.1f} min)")
        words, noise = transcribe(dest)
        clip = {"source": dest.name, "duration": duration, "created": created, "words": words, "noise": noise}
        clip["edit"] = build_edit(clip["words"], duration)
        save(proj / f"{dest.stem}.nip.json", clip)
        info["clips"].append(dest.stem)
        info["description"] = info["description"] or clip["edit"]["description"]
        info["tags"] += clip["edit"]["tags"]
    save(proj / "project.json", info)
    report(publish(proj))


def bundle(projs, title):
    """Move several projects' videos, edits and Claude edits into one new project named after title."""
    infos = [load(p / "project.json") for p in projs]
    stems = [s for i in infos for s in i["clips"]]
    if len(projs) < 2 or len(set(stems)) < len(stems) or not slug(title):
        raise ValueError("bundle two or more projects with different video names, and give the bundle a name")
    stages = {stage_of(i) for i in infos}
    if stages - {"inbox", "processing"}:
        raise ValueError("only footage in the inbox or processing can be bundled")

    def filmed(p, stem):  # clips from before NIP stored "created" are probed for it
        c = load(p / f"{stem}.nip.json")
        return c.get("created") or probe(p / "raw" / c["source"])[1] or c["source"]
    order = sorted((filmed(p, s), s) for p, i in zip(projs, infos) for s in i["clips"])
    dest = free_path(f"{min(p.name[:10] for p in projs)}_{slug(title)}")
    (dest / "raw").mkdir(parents=True)
    info = {"description": next((i["description"] for i in infos if i["description"]), None), "my_description": title.strip(),
            "tags": sorted({t for i in infos for t in i["tags"]}),
            "my_tags": sorted({t for i in infos for t in i.get("my_tags", i["tags"])}), "clips": [s for _, s in order],
            "stories": [], "stage": "processing" if "processing" in stages else "inbox"}
    for p, i in zip(projs, infos):
        for s in i.get("stories", []):
            info["stories"].append({**s, "id": len(info["stories"]) + 1})
        for stem in i["clips"]:
            clip = load(p / f"{stem}.nip.json")
            shutil.move(p / "raw" / clip["source"], dest / "raw" / clip["source"])
            shutil.move(p / f"{stem}.nip.json", dest / f"{stem}.nip.json")
    save(dest / "project.json", info)
    for p in projs:  # only what NIP made is left; rmdir refuses anything else, so nothing unknown is deleted
        (p / "project.json").unlink()
        (p / "thumb.jpg").unlink(missing_ok=True)
        (p / "raw").rmdir()
        p.rmdir()
    return dest


def unbundle(proj, stem):
    """Take one video out of a bundle into its own project, its edits with it; the reverse of bundle() for one video."""
    info = load(proj / "project.json")
    if stem not in info["clips"] or len(info["clips"]) < 2:
        raise ValueError("only a video in a bundle of two or more can be taken out")
    if stage_of(info) not in ("inbox", "processing"):
        raise ValueError("only footage in the inbox or processing can be taken apart")
    if any(p["stem"] == stem for s in info.get("stories", []) for p in s["pieces"]):
        raise ValueError("a video edit in this bundle uses that video; delete the edit first")
    clip = load(proj / f"{stem}.nip.json")
    desc = clip["edit"]["description"]
    dest = free_path(f"{proj.name[:10]}_{slug(desc or stem)}")
    (dest / "raw").mkdir(parents=True)
    shutil.move(proj / "raw" / clip["source"], dest / "raw" / clip["source"])
    shutil.move(proj / f"{stem}.nip.json", dest / f"{stem}.nip.json")
    save(dest / "project.json", {"description": desc, "tags": clip["edit"]["tags"], "clips": [stem], "stories": [], "stage": stage_of(info)})
    info["clips"].remove(stem)
    save(proj / "project.json", info)
    (proj / "thumb.jpg").unlink(missing_ok=True)  # it may show the video that left
    return dest


def stage_of(info):
    stage = info.get("stage", "inbox")
    if stage in STAGES:
        return stage
    return "completed" if info.get("finalized") else "processing"  # the old Processed and Exported, from before Complete saved the clips


def set_stage(proj, stage):
    """Move footage out of Completed, or between the stages before it; only finalize() completes it."""
    info = load(proj / "project.json")
    info["stage"] = stage
    info.pop("finalized", None)  # its clips in the library may no longer match
    info.pop("unsaved", None)
    save(proj / "project.json", info)


def clear(proj):
    """Delete a project's footage and edits, and its clips from the library; its exports stay."""
    folder = load(proj / "project.json").get("library_folder") or proj.name
    discard(proj, proj.name)
    delete_bundle(folder)


def move_free(src, folder, name=None):
    """Move src into folder as name (default: its own name), numbering it rather than overwriting anything there."""
    name = Path(name or src.name)
    dest, n = folder / name, 2
    while dest.exists():
        dest, n = folder / f"{name.stem} {n}{name.suffix}", n + 1
    folder.mkdir(parents=True, exist_ok=True)
    shutil.move(src, dest)
    return dest


def reparse(proj):
    """Re-run command detection on saved transcripts (after tuning commands.py), no re-transcribing."""
    info = load(proj / "project.json")
    info["description"], info["tags"] = None, []
    for stem in info["clips"]:
        p = proj / f"{stem}.nip.json"
        clip = load(p)
        clip["words"], loops = drop_loops(clip["words"])
        clip["noise"] = sorted(clip.get("noise", []) + loops, key=lambda w: w["start"])
        clip["edit"] = build_edit(clip["words"], clip["duration"])
        save(p, clip)
        info["description"] = info["description"] or clip["edit"]["description"]
        info["tags"] += clip["edit"]["tags"]
    save(proj / "project.json", info)
    report(proj)


def retranscribe(proj):
    """Transcribe a project's videos again (with the made-up-words check) and redo the voice edit; hand edits stay."""
    for stem in load(proj / "project.json")["clips"]:
        p = proj / f"{stem}.nip.json"
        clip = load(p)
        shutil.copy(p, p.with_suffix(".json.bak"))  # the old transcript, in case
        print(f"transcribing {clip['source']}")
        clip["words"], clip["noise"] = transcribe(proj / "raw" / clip["source"])
        save(p, clip)
    reparse(proj)


def mmss(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"


def report(proj):
    info = load(proj / "project.json")
    desc, tags = info.get("my_description") or info["description"], info.get("my_tags", info["tags"])
    print(f"\n{proj.name}\n  {desc or '(no description)'}  tags: {tags}")
    for stem in info["clips"]:
        e = decisions(load(proj / f"{stem}.nip.json"))
        print(f"\n  {stem}")
        for t in e["takes"]:
            label = f"take {t['take']}" if t["group"] else "untaken"
            mark = "KEEP" if t["keep"] else "drop"
            where = f'"{t["name"]}"' if t.get("name") else f"section {t['group']}"
            print(f"    {mark}  {mmss(t['start'])}-{mmss(t['end'])}  {where} {label} ({t['why']}{', edited' if t.get('edited') else ''})")
        for m in e["markers"]:
            span = f"{mmss(m['t'])}-{mmss(m['end'])}" if "end" in m else mmss(m["t"])
            print(f"    mark  {span}  {m['label']}")
        for n in e.get("notes", []):
            print(f"    note  {mmss(n['t'])}  {n['text']}")
        for c in e["cuts"]:
            if c["why"] in ("nip cut that", "nip cut"):
                print(f"    cut   {mmss(c['start'])}-{mmss(c['end'])}  ({c['why']})")
        for n in e["pending"]:
            print(f"    ????  {mmss(n['t'])}  \"{n['text']}\" (not understood yet)")


def encoder():
    # an editing copy for CapCut, which makes the final ~10 Mbps platform encode, so leave headroom above that
    if sys.platform == "darwin":  # hardware HEVC keeps iPhone 10-bit/HDR footage intact and is fast
        return ["-c:v", "hevc_videotoolbox", "-b:v", "16M", "-tag:v", "hvc1"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]


def cut(src, start, pieces, out):
    """Encode the given (start, end) pieces of src, in order, into one file."""
    parts = []
    for i, (a, b) in enumerate(pieces):
        a, b = a - start, b - start
        parts.append(f"[0:v]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[v{i}];"
                     f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS[a{i}];")
    graph = "".join(parts) + "".join(f"[v{i}][a{i}]" for i in range(len(pieces)))
    graph += f"concat=n={len(pieces)}:v=1:a=1[vc][a];"
    s = SHORT_SIDE  # scale the short side down to s, whichever way the footage is held; never upscale
    graph += f"[vc]scale=w='if(lt(iw,ih),min({s},iw),-2)':h='if(lt(iw,ih),-2,min({s},ih))'[v]"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *HW, "-ss", f"{start:.3f}", "-to", f"{pieces[-1][1]:.3f}",
                    "-i", str(src), "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    *encoder(), "-c:a", "aac", "-b:a", "192k", str(out)], check=True)


def copy_clip(src, a, b, out):
    """Copy a..b of src to its own file without re-encoding, then check it. Stream copy measured the same size as a
    re-encode, with no quality loss, and keeps the footage's location and date."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{a:.3f}", "-i", str(src), "-t", f"{b - a:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
                    "-c", "copy", "-map_metadata", "0", "-movflags", "use_metadata_tags", str(out)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(out), "-map", "0", "-c", "copy", "-f", "null", "-"], check=True)
    if probe(out)[0] < b - a - 0.2:
        raise ValueError(f"{out.name} came out shorter than the clip")


def preview(clip, name):
    """A thumbnail and a small video, so browsing never has to fetch the full clip from Drive (measured about 4% of its size)."""
    side = "scale='if(lt(iw,ih),{0},-2)':'if(lt(iw,ih),-2,{0})'"
    run = ["ffmpeg", "-v", "error", "-y", *HW, "-i", str(clip)]
    subprocess.run(run + ["-vf", side.format(540), "-c:v", *(["h264_videotoolbox", "-b:v", "1500k"] if sys.platform == "darwin" else ["libx264", "-crf", "28"]),
                          "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(name.with_suffix(".preview.mp4"))], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{probe(clip)[0] / 2:.2f}", "-i", str(clip), "-frames:v", "1",
                    "-vf", side.format(360), str(name.with_suffix(".jpg"))], check=True)


def file_name(text):
    return re.sub(r'[^\w ,.()&+-]', '', text).strip(' .')[:80]


def library_path(folder):
    """Where a bundle's folder is in the library, or would go."""
    return next((FINAL / s / folder for s in SHELVES if (FINAL / s / folder).exists()), FINAL / SHELVES[0] / folder)


def set_used(folder, used):
    src, dest = library_path(folder), FINAL / SHELVES[used] / folder
    if not src.exists():
        raise ValueError(f"“{folder}” isn't in the library anymore")
    if src != dest:
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)


def discard(path, name=None):
    """Delete from the library. On Drive that goes to Drive's own trash; moving to this Mac's would download it all first."""
    shutil.rmtree(path) if "CloudStorage" in str(FINAL) else move_free(path, TRASH, name)


def delete_bundle(folder):
    path = library_path(folder)
    if (path / "_info").is_dir():  # only a bundle: a blank or ".." name resolves to the shelf or the library itself
        discard(path)


def library_folder(proj, info):
    """The bundle's name, then the date it was filmed. Unnamed footage keeps its project name; a same-named bundle gets a number, never another's folder."""
    name = file_name(info.get("my_description") or info.get("description") or "")
    base = f"{name} ({proj.name[:10]})" if name else proj.name
    folder, n = base, 2
    while library_path(folder).exists() and folder != info.get("library_folder", proj.name):
        folder, n = f"{base} {n}", n + 1
    return folder


def sort_clips(infos, sort):
    """Label a bundle's clips as chosen when completing it: reusable or a one-off, plus tags, added to any they have.
    Clips from a video sorted by voice while filming are left as they are."""
    from nip import brief  # here, not at the top: brief imports cli
    files = [f for f in sorted(infos.glob("*.json")) if not load(f).get("spoken")]
    if not files:
        return
    clips = [load(f) for f in files]
    if sort["mode"] in ("talking", "action"):
        answers = [{"reusable": sort["mode"] == "action", "tags": sort["tags"] if sort["mode"] == "action" else ["talking head"]}] * len(clips)
    else:
        answers = brief.sort_clips(clips, brief.SORT_MIXED if sort["mode"] == "mixed" else sort["text"])
    for f, c, a in zip(files, clips, answers):
        save(f, {**c, "reusable": a["reusable"], "tags": list(dict.fromkeys([t for t in c["tags"] if t != "talking head"] + a["tags"]))})  # that one's from an earlier sort; this answer says again if it still fits


def finalize(proj, progress=lambda step, part: None, sort=None):
    """Complete a project: write each kept clip of a fully decided project as its own file. _info beside them holds each clip's .json (name, tags,
    transcript with times from the start of the clip), thumbnail and preview, so editors just see the clips. It's built and
    checked locally and copied over whole, so Drive never uploads half a result. The originals aren't touched.
    progress gets what's happening and how much of it is done, from 0 to 1. Without sort, clips keep the labels they had."""
    info = load(proj / "project.json")
    clips = [load(proj / f"{stem}.nip.json") for stem in info["clips"]]
    left = sum(len(unmarked(decisions(c))) for c in clips)
    if left:
        raise ValueError(f"{left} stretches aren't marked cut or keep yet. Open it and press Mark Complete to settle them.")
    for s in SHELVES:
        (FINAL / s).mkdir(parents=True, exist_ok=True)
    folder = library_folder(proj, info)
    out, tmp, old = HOME / ".finalizing" / proj.name, FINAL / f".{proj.name}.building", library_path(info.get("library_folder", proj.name))
    dest = old.parent / folder  # completing it again leaves it on the same shelf
    shutil.rmtree(out, ignore_errors=True)
    (out / "_info").mkdir(parents=True)
    spellings, n, skipped = vocabulary()[1], 0, 0
    total = sum(not s["gap"] for c in clips for s in timeline(decisions(c), c["duration"]))
    before = [load(f) for f in old.glob("_info/*.json")]  # tags added to clips outlive finalizing again
    try:
        for c in clips:
            e, source, spoken = decisions(c), Path(c["source"]), c["edit"].get("reusable")
            filmed_on = camera(proj / "raw" / source)
            words = respell(c["words"], spellings)
            for s in timeline(e, c["duration"]):
                name = clip_name(s, e)
                if s["gap"]:
                    continue
                if s["b"] - s["a"] < 0.5 and not name:  # a sliver between marks, not a clip anyone chose
                    skipped += 1
                    continue
                n += 1
                progress(f"Cutting clip {n} of {total}", (n - 1) / total / 2)
                was = next((o for o in before if o["source"] == source.name
                            and min(o["source_end"], s["b"]) - max(o["source_start"], s["a"]) > (s["b"] - s["a"]) / 2), None)
                f = out / f"{n:02d} {file_name(name or source.stem)}{source.suffix}"
                copy_clip(proj / "raw" / source, s["a"], s["b"], f)
                preview(f, out / "_info" / f.name)
                save((out / "_info" / f.name).with_suffix(".json"), {
                    "name": name, "tags": list(dict.fromkeys((was["tags"] if was else info.get("my_tags", info["tags"])) + c["edit"].get("video_tags", []) + filmed_on)),
                    "reusable": spoken if not was or was.get("reusable") is None else was["reusable"], "spoken": spoken is not None, "bundle": info.get("my_description") or info["description"],
                    "project": proj.name, "source": source.name, "source_start": s["a"], "source_end": s["b"],
                    "duration": round(s["b"] - s["a"], 2), "filmed": c.get("created", ""),
                    "words": [{**w, "start": round(max(w["start"] - s["a"], 0), 2), "end": round(w["end"] - s["a"], 2)}
                              for w in words if s["a"] <= (w["start"] + w["end"]) / 2 < s["b"]]})
        if not n:
            raise ValueError("nothing is kept in this project")
        if sort:
            progress("Sorting clips", .5)
            sort_clips(out / "_info", sort)
        shutil.rmtree(tmp, ignore_errors=True)
        size, copied = sum(f.stat().st_size for f in out.rglob("*") if f.is_file()), 0

        def copy(src, dst):
            nonlocal copied
            progress("Saving to the library", .5 + copied / size / 2)
            copied += Path(src).stat().st_size
            return shutil.copy2(src, dst)
        shutil.copytree(out, tmp, copy_function=copy)
    except Exception:  # never leave half a result
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(out, ignore_errors=True)
    spare = FINAL / f".{proj.name}.old"  # the old clips stay until the new ones are in place
    shutil.rmtree(spare, ignore_errors=True)
    if old.exists():
        old.rename(spare)
    try:
        tmp.rename(dest)
    except OSError:
        if spare.exists():
            spare.rename(old)
        raise
    if spare.exists():
        discard(spare, old.name)
    info["finalized"], info["stage"], info["library_folder"] = {"at": time.time(), "folder": str(dest), "clips": n}, "completed", folder
    info.pop("unsaved", None)
    save(proj / "project.json", info)
    for stem, c in zip(info["clips"], clips):  # what was cut is gone now, so undo can't bring it back
        for k in ("undo", "redo", "undo_notes"):
            c.pop(k, None)
        save(proj / f"{stem}.nip.json", c)
    (proj / "thumb.jpg").unlink(missing_ok=True)  # it may show footage that's now cut
    print(f"finalized {n} clips to {dest}" + (f" ({skipped} slivers under half a second left out)" if skipped else ""))
    return {"folder": str(dest), "clips": n, "skipped": skipped, "bytes": sum(f.stat().st_size for f in dest.iterdir() if f.is_file())}


def handoff(name, files):
    """Copy chosen library clips, numbered in the order picked, into a folder of their own for one video. It's built
    beside its final name, so nobody working from the folder sees half of it."""
    name = file_name(name)
    if not name or not files:
        raise ValueError("name the video and pick at least one clip")
    tmp = HANDOFFS / f".{name}.building"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        for i, f in enumerate(files, 1):
            shutil.copyfile(f, tmp / f"{i:02d} {re.sub(r'^[0-9]+ ', '', f.name)}")  # not copy2: Drive's own file ids must not come along
        return move_free(tmp, HANDOFFS, name)
    except Exception:  # never leave half a result
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def export_story(proj, story):
    """Export a Claude edit: its pieces, in order, as one video."""
    out = EXPORTS / proj.name
    out.mkdir(parents=True, exist_ok=True)
    srcs = {stem: proj / "raw" / load(proj / f"{stem}.nip.json")["source"] for stem in load(proj / "project.json")["clips"]}
    runs = []  # consecutive pieces from one video going forward in time encode in one pass
    for p in story["pieces"]:
        if runs and runs[-1][0] == p["stem"] and p["start"] >= runs[-1][1][-1][1]:
            runs[-1][1].append((p["start"], p["end"]))
        else:
            runs.append((p["stem"], [(p["start"], p["end"])]))
    final = out / f"story_{slug(story['title']) or 'edit'}.mp4"
    parts = [out / f".part{i}.mp4" for i in range(len(runs))] if len(runs) > 1 else [final]
    for (stem, pieces), part in zip(runs, parts):
        cut(srcs[stem], pieces[0][0], pieces, part)
    if len(runs) > 1:  # same encoder settings for every part, so stream-copy joining is safe
        lst = out / ".list.txt"
        lst.write_text("".join(f"file '{f.name}'\n" for f in parts))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-c", "copy", str(final)], check=True)
        for f in [lst, *parts]:
            f.unlink()
    print(f"done: {final}")
    return final


def video_root(shelf):
    return DRAFTS if shelf == "Drafts" else VIDEOS / shelf


def video_id(p):
    return f"{next(s for s in VIDEO_SHELVES if video_root(s) == p.parent)}/{p.name}"


def video_path(vid):
    shelf, _, name = str(vid).partition("/")
    if shelf not in VIDEO_SHELVES or not name or name != Path(name).name or name.startswith("."):
        raise ValueError("that isn't one of your videos")
    p = video_root(shelf) / name
    if not p.exists():
        raise ValueError("that video isn't there anymore")
    return p


def video_file(p):
    return p if p.is_file() else next((f for f in sorted(p.iterdir()) if f.suffix.lower() in VIDEO), None)


IMAGES = {".jpg", ".jpeg", ".png", ".heic", ".webp"}


def inboxes():
    return {"local": INBOX, **({"drive": DRIVE_INBOX} if DRIVE_INBOX and DRIVE_INBOX.is_dir() else {})}


def photo_groups():
    """Photos waiting in either inbox: the loose ones together, and each folder on its own. Videos beside them go on as before."""
    out = []
    for root, inbox in inboxes().items():
        for folder in [None, *sorted(d for d in inbox.glob("[!.]*") if d.is_dir())] if inbox.is_dir() else []:
            files = sorted(f.name for f in (folder or inbox).iterdir() if f.suffix.lower() in IMAGES and not f.name.startswith(".") and settled(f))
            if files:
                out.append({"id": f"{root}/{folder.name if folder else ''}", "name": folder.name if folder else "", "files": files})
    return out


def photo_dir(group):
    root, _, folder = str(group).partition("/")
    inbox = inboxes().get(root)
    if not inbox or folder != Path(folder).name or folder.startswith("."):
        raise ValueError("those photos aren't in the inbox")
    return inbox / folder if folder else inbox


def to_jpeg(f, out):
    """An iPhone HEIC as a JPEG, which every app and site opens; sips keeps its orientation, date and location. False if it can't be done here.
    shortcut: only macOS's sips converts (ffmpeg can save one tile of an iPhone HEIC as if it were the photo); add pillow-heif for the mini PC."""
    if not shutil.which("sips"):
        return False
    r = subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "92", str(f), "--out", str(out)], capture_output=True)
    if r.returncode or not out.is_file() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        return False
    return True


def save_photos(group, name):
    """Copy a group's photos into their own folder in Photos, HEIC as JPEG; only once every copy is whole do they leave the inbox."""
    src, title = photo_dir(group), file_name(str(name))
    if not title:
        raise ValueError("give the photos a name")
    files = [f for f in sorted(src.iterdir()) if f.suffix.lower() in IMAGES and not f.name.startswith(".") and settled(f)] if src.is_dir() else []
    if not files:
        raise ValueError("those photos aren't in the inbox anymore")
    tmp = PHOTOS / f".{title}.building"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    names = {f.name.lower() for f in files}
    try:
        for f in files:
            jpg = tmp / f"{f.stem}.jpg"
            if f.suffix.lower() == ".heic" and jpg.name.lower() not in names and to_jpeg(f, jpg):
                continue  # a same-named JPEG in the batch would collide, so that HEIC stays as it is
            shutil.copyfile(f, tmp / f.name)  # not copy2: Drive's own file ids must not come along
            if (tmp / f.name).stat().st_size != f.stat().st_size:
                raise OSError(f"{f.name} didn't copy whole, so the photos stay in the inbox")
        dest = move_free(tmp, PHOTOS, f"{title} ({date.today()})")
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    for f in files:
        f.unlink()
    if src not in inboxes().values() and not any(src.iterdir()):
        src.rmdir()
    return {"folder": dest.name, "count": len(files)}


def video_cover(p):
    """The cover the user made for a video, kept beside it, like CapCut's "<name>-Cover.jpg". One named cover wins over any other image."""
    if not p.is_dir():
        return None
    images = [f for f in sorted(p.iterdir()) if f.suffix.lower() in IMAGES and not f.name.startswith(".")]
    return next((f for f in images if "cover" in f.stem.lower()), images[0] if images else None)


def video_info(p):
    f = p / "_info" / "video.json"
    return load(f) if p.is_dir() and f.exists() else {}


def videos():
    """Every finished video. A video dropped straight into Unposted in Drive counts, with or without a folder of its own."""
    if FINAL.parent.is_dir():
        for s in VIDEO_SHELVES[1:]:
            (VIDEOS / s).mkdir(parents=True, exist_ok=True)
    out = []
    for shelf in VIDEO_SHELVES:
        for p in sorted(video_root(shelf).glob("[!.]*")):
            f = video_file(p) if p.is_dir() or p.suffix.lower() in VIDEO else None
            if not f:
                continue
            try:  # one file Drive hasn't finished syncing mustn't hide the rest
                info = video_info(p)
            except (OSError, ValueError) as e:
                print(f"videos: skipped {p.name}: {e}")
                info = {}
            out.append({"id": f"{shelf}/{p.name}", "shelf": shelf, "file": f.name, "title": info.get("title") or (p.name if p.is_dir() else p.stem),
                        "captions": info.get("captions", {}), "sources": info.get("sources", []), "reviewed": bool(info.get("reviewed")),
                        "said": info.get("said", ""), "cover": bool(video_cover(p)), "posts": info.get("posts", {}), "stats": info.get("stats", {}), "when": f.stat().st_mtime})
    return sorted(out, key=lambda v: v["when"], reverse=True)


def own_folder(p):
    """A loose video gets a folder, so its captions can sit beside it."""
    if p.is_dir():
        return p
    folder, n = p.parent / p.stem, 2
    while folder.exists():
        folder, n = p.parent / f"{p.stem} {n}", n + 1
    folder.mkdir()
    p.rename(folder / p.name)
    return folder


def update_video(p, **changes):
    info = {**video_info(p), **changes}
    (p / "_info").mkdir(exist_ok=True)
    save(p / "_info" / "video.json", info)
    caps = info.get("captions") or {}
    if caps:  # for anyone working from the folder in Drive
        (p / "Captions.txt").write_text(f"{info.get('title') or p.name}\n\nINSTAGRAM\n{caps.get('instagram', '')}\n\nTIKTOK\n{caps.get('tiktok', '')}\n")
    return info


def new_draft(title, src, sources=(), move=False):
    """A finished video waiting for review, in a folder here on this Mac."""
    name = file_name(title) or "Video"
    p, n = DRAFTS / name, 2
    while p.exists():
        p, n = DRAFTS / f"{name} {n}", n + 1
    p.mkdir(parents=True)
    dest = p / f"{name}{Path(src).suffix}"
    shutil.move(src, dest) if move else shutil.copyfile(src, dest)
    for f in Path(src).parent.glob(f"{Path(src).stem}*"):  # CapCut puts its cover beside the video: "<name>-Cover.jpg"
        if f.suffix.lower() in IMAGES:
            shutil.copyfile(f, p / f"{name}-Cover{f.suffix.lower()}")
    update_video(p, title=title, sources=list(sources))
    return p


def caption_video(p, note="", progress=lambda step, part: None):
    """Draft a video's captions from what's said in it. They wait for the user to read them."""
    from nip import brief  # here, not at the top: brief imports cli
    p = own_folder(p)
    info = video_info(p)
    if "said" not in info:
        progress("Transcribing", .3)
        info = update_video(p, said=" ".join(w["w"] for w in transcribe(video_file(p))[0]))
    progress("Writing captions", .7)
    caps = brief.captions(info.get("title") or p.name, info["said"], info.get("sources", []), note, info.get("captions"))
    update_video(p, captions=caps, drafted=caps, reviewed=False)
    return {"id": video_id(p)}


def save_video(vid, title, captions, sources):
    """The user has read it. What they changed teaches later drafts, and a draft goes to Unposted on Drive, whole or not at all."""
    p = own_folder(video_path(vid))
    drafted = video_info(p).get("drafted") or {}
    changed = [{"platform": k, "drafted": drafted[k], "final": captions.get(k, "")} for k in drafted if drafted[k] != captions.get(k, "")]
    if changed:
        was = load(CAPTION_EDITS) if CAPTION_EDITS.exists() else []
        save(CAPTION_EDITS, (was + changed)[-50:])
    update_video(p, title=title, captions=captions, sources=sources, reviewed=True, drafted=captions)
    if p.parent != DRAFTS:
        return video_id(p)
    root, name = VIDEOS / "Unposted", file_name(title) or p.name
    f = video_file(p)
    f.rename(p / f"{name}{f.suffix}")
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".{p.name}.building"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        shutil.copytree(p, tmp, copy_function=shutil.copyfile)  # not copy2: Drive's own file ids must not come along
        dest = move_free(tmp, root, f"{name} ({date.today()})")
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    shutil.rmtree(p)
    return video_id(dest)


def move_video(vid, shelf):
    if shelf not in VIDEO_SHELVES[1:]:
        raise ValueError("a video is Unposted or Posted")
    p = own_folder(video_path(vid))
    if p.parent == DRAFTS:
        raise ValueError("Save this draft first")
    return video_id(p) if p.parent == VIDEOS / shelf else video_id(move_free(p, VIDEOS / shelf))


def delete_video(vid):
    p = own_folder(video_path(vid))
    shutil.rmtree(p) if p.parent == DRAFTS else discard(p)


def video_look():
    """How a finished video's text looks, from Brand/Video Look.json, made with the defaults the first time so it can be changed."""
    if not LOOK.exists():
        LOOK.parent.mkdir(parents=True, exist_ok=True)
        save(LOOK, {**LOOK_START, "what each setting does": LOOK_HELP})
    return {**LOOK_START, **load(LOOK)}


def story_words(proj, story):
    """What's said in an edit, in its own time: each piece's words, moved to where the piece plays."""
    spellings, at, out = vocabulary()[1], 0.0, []
    for p in story["pieces"]:
        words = respell(load(proj / f"{p['stem']}.nip.json")["words"], spellings)
        out += [{"w": w["w"], "start": round(w["start"] - p["start"] + at, 2), "end": round(w["end"] - p["start"] + at, 2)}
                for w in words if p["start"] - .05 <= w["start"] and w["end"] <= p["end"] + .05]
        at += p["end"] - p["start"]
    return out


def ass_color(hex_color):
    h = hex_color.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}&".upper()  # ASS writes colors blue, green, red


def ass_text(s, look):
    return (s.upper() if look.get("uppercase") else s).replace("\\", "").replace("{", "(").replace("}", ")")


def cover_image(proj, stem, at, text, out, width=1080, y=None):
    """A cover: a frame of the footage with its title drawn big in the Text Look, where the apps' grids and buttons leave it whole."""
    if not Path(FINISHER).exists():
        raise RuntimeError("Making covers needs the fuller ffmpeg: run `brew install ffmpeg-full`, then try again")
    look, src = video_look(), proj / "raw" / load(proj / f"{stem}.nip.json")["source"]
    vf = f"scale={width}:-2"
    with tempfile.NamedTemporaryFile("w", suffix=".ass", dir=HOME, delete=False) as ass:  # previews can be drawn at the same time
        ass.write("\n".join(["[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 0", "",
                              "[V4+ Styles]", "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV",
                              f"Style: Cover,{look['font']},{look['cover_size']},{ass_color(look['color'])},{ass_color(look['outline'])},&H80000000&,{-1 if look['bold'] else 0},1,{look['outline_size'] * 1.5},{look['shadow'] * 2},5,{look['side_margin']},{look['side_margin']},0", "",
                              "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
                              f"Dialogue: 0,0:00:00.00,0:01:00.00,Cover,,0,0,0,,{{\\pos(540,{round(1920 * (look['cover_center'] if y is None else y))})}}{ass_text(text.strip(), look)}", ""]))
    try:
        if text.strip():
            vf += f",subtitles=filename='{ass.name}'" + (f":fontsdir='{BRAND / 'Fonts'}'" if (BRAND / "Fonts").is_dir() else "")
        subprocess.run([FINISHER, "-v", "error", "-y", "-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", "-vf", vf, "-q:v", "2", str(out)], check=True)
    finally:
        os.unlink(ass.name)
    return out


def pick_cover(proj, story, n=10):
    """A frame for an automatic cover: a moment you're talking (your face is likely on camera), the sharpest of those, leaning to the opening (the hook)."""
    # shortcut: JPEG size stands in for sharpness (a blurry frame compresses smaller); upgrade to a face and expression check if picks look off
    from concurrent.futures import ThreadPoolExecutor
    length, said = sum(p["end"] - p["start"] for p in story["pieces"]), story_words(proj, story)
    srcs = {p["stem"]: proj / "raw" / load(proj / f"{p['stem']}.nip.json")["source"] for p in story["pieces"]}
    picks = []
    for k in range(n):
        t, at = length * (k + .5) / n, 0.0
        for p in story["pieces"]:
            if t < at + p["end"] - p["start"] or p is story["pieces"][-1]:
                picks.append((t, p["stem"], min(p["start"] + t - at, p["end"] - .05)))
                break
            at += p["end"] - p["start"]
    with tempfile.TemporaryDirectory(dir=HOME) as d:
        def score(k):
            t, stem, src_t = picks[k]
            f = Path(d) / f"{k}.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{src_t:.3f}", "-i", str(srcs[stem]), "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "3", str(f)], check=True)
            return f.stat().st_size * (1.2 if t < length / 3 else 1) * (2.5 if any(w["start"] - .2 <= t <= w["end"] + .3 for w in said) else 1)  # a busy scene compresses big too: talking must outweigh it
        with ThreadPoolExecutor(4) as pool:
            scores = list(pool.map(score, range(len(picks))))
    _, stem, src_t = picks[scores.index(max(scores))]
    return {"stem": stem, "at": round(src_t, 3)}


def caption_ass(words, look, hook="", duration=0.0):
    """Subtitles for burning in: a few words at a time, the one being said in the highlight color, and a hook title up top."""
    t = lambda s: f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{s % 60:05.2f}"
    clean = lambda s: ass_text(s, look)
    lines = ["[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 0", "",
             "[V4+ Styles]", "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV",
             f"Style: Words,{look['font']},{look['size']},{ass_color(look['color'])},{ass_color(look['outline'])},&H80000000&,{-1 if look['bold'] else 0},1,{look['outline_size']},{look['shadow']},2,{look['side_margin']},{look['side_margin']},{round(1920 * (1 - look['position']))}",
             f"Style: Hook,{look['font']},{look['hook_size']},{ass_color(look['color'])},{ass_color(look['outline'])},&H80000000&,{-1 if look['bold'] else 0},1,{look['outline_size']},{look['shadow']},8,{look['side_margin']},{look['side_margin']},{look['hook_top']}", "",
             "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    if hook.strip():
        lines.append(f"Dialogue: 0,{t(0)},{t(min(look['hook_seconds'], duration or look['hook_seconds']))},Hook,,0,0,0,,{clean(hook.strip())}")
    chunks, n = [], max(1, int(look["words_at_once"]))
    for w in words:  # a new line after n words, a pause, or the end of a sentence
        if not chunks or len(chunks[-1]) >= n or w["start"] - chunks[-1][-1]["end"] > .6 or chunks[-1][-1]["w"].endswith((".", "?", "!")):
            chunks.append([])
        chunks[-1].append(w)
    hi, base = ass_color(look["highlight"]), ass_color(look["color"])
    for k, chunk in enumerate(chunks):
        last = min(chunk[-1]["end"] + .3, chunks[k + 1][0]["start"]) if k + 1 < len(chunks) else chunk[-1]["end"] + .3
        for i, w in enumerate(chunk):
            end = chunk[i + 1]["start"] if i + 1 < len(chunk) else last
            pop = "\\fscx115\\fscy115\\t(0,120,\\fscx105\\fscy105)" if look.get("pop") else ""  # lands big, settles a little bigger than the rest
            reset = "\\fscx100\\fscy100" if look.get("pop") else ""
            text = " ".join(f"{{\\c{hi}{pop}}}{clean(x['w'])}{{\\c{base}{reset}}}" if j == i else clean(x["w"]) for j, x in enumerate(chunk))
            lines.append(f"Dialogue: 1,{t(w['start'])},{t(max(end, w['start'] + .05))},Words,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"


def finish(video, words, out, hook="", music=None, captions=True, music_volume=None):
    """A finished video: captions and a hook title drawn on, music under the voice, and the loudness evened out for the platforms."""
    if not Path(FINISHER).exists():
        raise RuntimeError("Finishing videos needs the fuller ffmpeg: run `brew install ffmpeg-full`, then try again")
    look, duration = video_look(), probe(video)[0]
    tmp = HOME / ".finishing"
    tmp.mkdir(parents=True, exist_ok=True)
    ass = tmp / "captions.ass"
    ass.write_text(caption_ass(words if captions else [], look, hook, duration))
    fonts = f":fontsdir='{BRAND / 'Fonts'}'" if (BRAND / "Fonts").is_dir() else ""
    graph = f"[0:v]subtitles=filename='{ass}'{fonts}[v];"
    if music:
        graph += (f"[1:a]volume={look['music_volume'] if music_volume is None else music_volume},afade=t=out:st={max(duration - 2, 0):.2f}:d=2[m];"
                  "[m][0:a]sidechaincompress=threshold=0.04:ratio=6:attack=20:release=500[duck];"  # the music dips while there's talking
                  "[0:a][duck]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5[a]")
    else:
        graph += "[0:a]loudnorm=I=-14:TP=-1.5[a]"
    subprocess.run([FINISHER, "-v", "error", "-y", "-i", str(video), *(["-stream_loop", "-1", "-i", str(music)] if music else []),
                    "-filter_complex", graph, "-map", "[v]", "-map", "[a]", *encoder(), "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.3f}", str(out)], check=True)
    meter = subprocess.run([FINISHER, "-hide_banner", "-i", str(out), "-map", "0:a", "-af", "ebur128", "-f", "null", "-"], capture_output=True, text=True).stderr
    level = float(re.findall(r"I:\s+(-?[\d.]+) LUFS", meter)[-1])
    if abs(level + 14) > 1:  # one loudnorm pass on a short video lands a few LU off: measure, then a gain and a limiter close the gap
        fixed = out.with_name(f".{out.name}")
        subprocess.run([FINISHER, "-v", "error", "-y", "-i", str(out), "-c:v", "copy", "-af", f"volume={-14 - level:.2f}dB,alimiter=limit=0.85",
                        "-c:a", "aac", "-b:a", "192k", str(fixed)], check=True)
        os.replace(fixed, out)
    return out


def find(name):
    if name and (LIBRARY / name / "project.json").exists():  # exact name beats "newest containing it"
        return LIBRARY / name
    hits = sorted(p for p in LIBRARY.glob(f"*{name}*") if (p / "project.json").exists()) if name else []
    if not hits:
        hits = sorted((p for p in LIBRARY.iterdir() if (p / "project.json").exists()),
                      key=lambda p: p.stat().st_mtime)
    if not hits:
        sys.exit("no projects yet")
    return hits[-1]


def main():
    ap = argparse.ArgumentParser(prog="nip")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("ingest", help="process everything waiting in the inbox once")
    sub.add_parser("watch", help="keep checking the inbox")
    sub.add_parser("list", help="list projects")
    sub.add_parser("view", help="open Footage Flow in your browser and keep processing the inbox (the default)")
    for c in ("report", "reparse", "retranscribe", "finalize"):
        p = sub.add_parser(c)
        p.add_argument("project", nargs="?", default="", help="part of the folder name (default: newest)")
    a = ap.parse_args()
    for d in (INBOX, LIBRARY, EXPORTS):
        d.mkdir(parents=True, exist_ok=True)

    if a.cmd == "ingest":
        ingest()
    elif a.cmd == "watch":
        print(f"watching {INBOX}")
        while True:
            ingest()
            time.sleep(10)
    elif a.cmd in ("view", None):
        from nip.view import serve  # here, not at the top: view imports cli
        serve()
    elif a.cmd == "list":
        for p in sorted(LIBRARY.iterdir()):
            if (p / "project.json").exists():
                i = load(p / "project.json")
                print(f"{p.name:50} {len(i['clips'])} clips  {', '.join(i['tags'])}")
    else:
        proj = find(a.project)
        {"report": report, "reparse": reparse, "retranscribe": retranscribe, "finalize": finalize}[a.cmd](proj)


def run():
    try:
        main()
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    run()
