#!/usr/bin/env python3
"""Download a YouTube video, extract its distinct visual moments and a clean transcript.

Usage:
    python3 yt_visual_extract.py <url> [lang] [outdir]

    lang    caption language: en / sk / fr / ... / original   (default: en)
    outdir  parent directory; output goes to <outdir>/<video_id>/ (default: ./video-analysis)

Produces in <outdir>/<video_id>/:
    <id>.mp4, <id>.info.json, <id>.<lang>.srt
    frames/t_HHMMSS.jpg + frames/index.csv   (deduplicated, last frame of each stable segment)
    transcript.md                            (rolling auto-captions collapsed into paragraphs)

Needs: yt-dlp[default], imagehash, pillow, ffmpeg, and deno or node.
"""
import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import imagehash
from PIL import Image, ImageStat

FORMAT = "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]"
CLIENTS = [None, "tv", "web_safari", "mweb"]  # None = yt-dlp default


def hms(sec, sep=":"):
    sec = int(sec)
    return f"{sec // 3600:02d}{sep}{sec % 3600 // 60:02d}{sep}{sec % 60:02d}"


def run(cmd, **kw):
    return subprocess.run(cmd, text=True, capture_output=True, **kw)


# ---------------------------------------------------------------- download

def ytdlp_base(cookies):
    cmd = ["yt-dlp", "--no-playlist"]
    if not shutil.which("deno"):
        cmd += ["--js-runtimes", "node"]
    if cookies:
        cmd += ["--cookies", cookies]
    return cmd


def with_client(cmd, client):
    return cmd + (["--extractor-args", f"youtube:player_client={client}"] if client else [])


def probe(url, cookies):
    """Return (info, client). Walks the client fallback list on bot-check / 403."""
    last_err = ""
    for client in CLIENTS:
        r = run(with_client(ytdlp_base(cookies), client) + ["-J", "--skip-download", url])
        if r.returncode == 0:
            return json.loads(r.stdout), client
        last_err = r.stderr.strip()
        print(f"[probe] client={client or 'default'} failed:\n{last_err}\n", file=sys.stderr)
    sys.exit("STOP: all player clients failed (default, tv, web_safari, mweb). Last error:\n" + last_err
             + "\nIf this is a bot check, export a cookies.txt and pass --cookies cookies.txt")


def pick_sub_lang(info, lang):
    """Choose the caption track closest to the requested language."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    manual = {k: v for k, v in manual.items() if k != "live_chat"}
    orig = info.get("language")
    if lang == "original":
        lang = orig or "en"
    for pool, kind in ((manual, "manual"), (auto, "auto")):
        for cand in (lang, f"{lang}-orig"):
            if cand in pool:
                return cand, kind, True
        pref = sorted(k for k in pool if k.split("-")[0] == lang)
        if pref:
            return pref[0], kind, True
    # nothing in requested language -> closest: original-language track, then English, then anything
    print(f"[subs] no '{lang}' captions. Available manual: {sorted(manual) or '-'}; "
          f"auto (original language '{orig}'): {len(auto)} tracks", file=sys.stderr)
    for cand in filter(None, (f"{orig}-orig" if orig else None, orig, "en-orig", "en")):
        for pool, kind in ((manual, "manual"), (auto, "auto")):
            if cand in pool:
                return cand, kind, False
    for pool, kind in ((manual, "manual"), (auto, "auto")):
        if pool:
            return sorted(pool)[0], kind, False
    return None, None, False


def download(url, info, client, sub_lang, vdir, cookies):
    vid = info["id"]
    base = with_client(ytdlp_base(cookies), client) + ["-P", str(vdir), "-o", "%(id)s.%(ext)s"]
    clients = [client] + [c for c in CLIENTS if c != client]
    last_err = ""
    for c in clients:
        cmd = with_client(ytdlp_base(cookies), c) + [
            "-P", str(vdir), "-o", "%(id)s.%(ext)s",
            "-f", FORMAT, "--merge-output-format", "mp4", "--write-info-json", url]
        r = subprocess.run(cmd, text=True, stderr=subprocess.PIPE)
        if r.returncode == 0 and (vdir / f"{vid}.mp4").exists():
            break
        last_err = r.stderr.strip()
        print(f"[download] client={c or 'default'} failed:\n{last_err}\n", file=sys.stderr)
    else:
        sys.exit("STOP: all player clients failed. Exact error:\n" + last_err)
    srt = None
    if sub_lang:
        # separate call so a caption 429 can never cost us the video
        r = run(base + ["--skip-download", "--write-subs", "--write-auto-subs",
                        "--sub-langs", sub_lang, "--convert-subs", "srt", url])
        srt = vdir / f"{vid}.{sub_lang}.srt"
        if not srt.exists():
            print(f"[subs] caption download failed:\n{r.stderr.strip()}", file=sys.stderr)
            srt = None
    return vdir / f"{vid}.mp4", srt


# ---------------------------------------------------------------- frames

def select_frames(mp4, expr, pattern):
    """Write the frames matching an ffmpeg select expression; return their exact timestamps."""
    r = run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(mp4),
             "-vf", f"select='{expr}',showinfo", "-fps_mode", "vfr", "-q:v", "2", str(pattern)])
    return [float(t) for t in re.findall(r"Parsed_showinfo.*?pts_time:([\d.]+)", r.stderr)]


def extract_candidates(mp4, cdir, scene_thr, interval):
    """Scene-cut frames + one frame every `interval` s, each with its exact pts."""
    cdir.mkdir(parents=True, exist_ok=True)
    cands = []
    for kind, prefix, expr in (
            ("scene", "s", f"gt(scene,{scene_thr})"),
            ("interval", "i", f"isnan(prev_selected_t)+gte(t-prev_selected_t,{interval})")):
        times = select_frames(mp4, expr, cdir / f"{prefix}_%06d.jpg")
        cands += [(t, cdir / f"{prefix}_{n + 1:06d}.jpg", kind) for n, t in enumerate(times)]
    cands = [c for c in cands if c[1].exists()]
    cands.sort(key=lambda c: c[0])
    return cands


def fingerprint(path):
    """(pHash, flat?, mean brightness). pHash is unstable on flat frames (black, solid colour)."""
    im = Image.open(path)
    st = ImageStat.Stat(im.convert("L"))
    return imagehash.phash(im), st.stddev[0] < 4, st.mean[0]


def same(a, b, dist):
    if a[1] and b[1]:
        return abs(a[2] - b[2]) < 12
    return a[1] == b[1] and a[0] - b[0] <= dist


def segment(cands, hashes, dist):
    """Group consecutive candidates that look the same (pHash distance <= `dist`)."""
    segs, cur = [], [0]
    for i in range(1, len(cands)):
        if same(hashes[i], hashes[cur[-1]], dist):
            cur.append(i)
        else:
            segs.append(cur)
            cur = [i]
    if cur:
        segs.append(cur)
    return segs


def grab(mp4, t, out):
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-ss", f"{max(t, 0):.3f}", "-i", str(mp4),
         "-frames:v", "1", "-q:v", "2", str(out)])
    return out.exists()


def build_frames(mp4, vdir, scene_thr, interval, dist, max_frames):
    cdir, fdir = vdir / "_candidates", vdir / "frames"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir(parents=True)
    cands = extract_candidates(mp4, cdir, scene_thr, interval)
    hashes = [fingerprint(p) for _, p, _ in cands]
    segs = segment(cands, hashes, dist)
    while len(segs) > max_frames and dist < 14:
        dist += 2
        segs = segment(cands, hashes, dist)
        print(f"[frames] >{max_frames} frames, raised hash distance to {dist} -> {len(segs)}")
    if len(segs) > max_frames:
        print(f"[frames] keeping {len(segs)} frames (over {max_frames}) rather than dropping visuals")

    rows, used = [], set()
    for k, seg in enumerate(segs):
        t, src, _ = cands[seg[-1]]
        tmp = cdir / f"final_{k:05d}.jpg"
        # If the next segment starts on a hard cut, the frame just before that cut is the most
        # complete state of this segment (built-up slides) -> grab it directly from the video.
        if k + 1 < len(segs):
            nt, _, nkind = cands[segs[k + 1][0]]
            if nkind == "scene" and nt - 0.4 > t and grab(mp4, nt - 0.4, tmp):
                t, src = nt - 0.4, tmp
        sec = int(t)
        while sec in used:
            sec += 1
        used.add(sec)
        name = f"t_{hms(sec, '')}.jpg"
        shutil.copy(src, fdir / name)
        rows.append((name, f"{t:.2f}", hms(t)))
    with open(fdir / "index.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["file", "seconds", "hh:mm:ss"])
        w.writerows(rows)
    shutil.rmtree(cdir)
    print(f"[frames] {len(cands)} candidates -> {len(rows)} frames in {fdir}")
    return rows


# ---------------------------------------------------------------- transcript

def parse_srt(path):
    cues = []
    for block in re.split(r"\n\s*\n", path.read_text(encoding="utf-8", errors="replace")):
        lines = [l.strip() for l in block.strip().splitlines()]
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", lines[idx])
        if not m:
            continue
        h, mi, s, ms = map(int, m.groups())
        start = h * 3600 + mi * 60 + s + ms / 1000
        text = [re.sub(r"<[^>]+>", "", l).replace("&nbsp;", " ").strip() for l in lines[idx + 1:]]
        cues.append((start, [t for t in text if t]))
    return cues


def clean_transcript(srt, url, title, out, para_sec=45):
    """Auto-captions repeat the previous line in each cue; keep every line once."""
    lines, recent = [], []
    for start, texts in parse_srt(srt):
        for t in texts:
            if t in recent:
                continue
            lines.append((start, t))
            recent = (recent + [t])[-3:]
    paras, cur, t0 = [], [], None
    for start, t in lines:
        if cur and (start - t0 >= para_sec * 1.5
                    or (start - t0 >= para_sec and re.search(r"[.!?…]$", cur[-1]))):
            paras.append((t0, " ".join(cur)))
            cur = []
        if not cur:
            t0 = start
        cur.append(t)
    if cur:
        paras.append((t0, " ".join(cur)))
    sep = "&" if "?" in url else "?"
    with open(out, "w", encoding="utf-8") as f:
        f.write(f"# Transcript — {title}\n\nSource captions: `{srt.name}`\n\n")
        for t, text in paras:
            f.write(f"**[{hms(t)}]({url}{sep}t={int(t)}s)** {text}\n\n")
    print(f"[transcript] {len(paras)} paragraphs -> {out}")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("lang", nargs="?", default="en")
    ap.add_argument("outdir", nargs="?", default="./video-analysis")
    ap.add_argument("--scene", type=float, default=0.25, help="ffmpeg scene-change threshold")
    ap.add_argument("--interval", type=int, default=10, help="safety-net sampling period (s)")
    ap.add_argument("--hash-dist", type=int, default=6, help="max pHash distance for 'same frame'")
    ap.add_argument("--max-frames", type=int, default=150)
    ap.add_argument("--cookies", help="cookies.txt (Netscape format)")
    a = ap.parse_args()

    info, client = probe(a.url, a.cookies)
    vid = info["id"]
    vdir = Path(a.outdir) / vid
    vdir.mkdir(parents=True, exist_ok=True)
    sub_lang, kind, exact = pick_sub_lang(info, a.lang)
    if sub_lang:
        print(f"[subs] using {kind} track '{sub_lang}'" + ("" if exact else "  (closest available)"))
    else:
        print("[subs] video has no captions at all")
    mp4, srt = download(a.url, info, client, sub_lang, vdir, a.cookies)
    build_frames(mp4, vdir, a.scene, a.interval, a.hash_dist, a.max_frames)
    url = info.get("webpage_url") or a.url
    if srt:
        clean_transcript(srt, url, info.get("title", vid), vdir / "transcript.md")
    print(f"[done] {vdir}")


if __name__ == "__main__":
    main()
