"""
Kapitelmarkörer – modul till Media Downloader
---------------------------------------------
Välj en mapp under /downloads, kryssa i avsnitt, så letar programmet upp varje
"30 sekunder" i undertexten och lägger ett kapitel 20 sekunder före, inbäddat i
videofilen (så att Emby visar dem).

Undertext väljs automatiskt: <avsnitt>.sv.srt först, sedan andra svenska
undertexter, sedan omärkt, sedan inbäddad. Allt loggas i kapitel_logg.jsonl.

Miljövariabler (valfria):
  CHAPTER_ROOTS     kommaseparerade rotmappar som får bläddras (standard: /downloads)
  CHAPTER_LOG_FILE  loggfil (standard: /config/kapitel_logg.jsonl, dvs. i config-volymen)
  CHAPTER_WORK_DIR  tillfälliga filer (standard: /tmp/kapitel-work)
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from html import escape
from pathlib import Path

import pysubs2
from flask import Blueprint, abort, jsonify, redirect, render_template_string, request, url_for

ROOTS = [Path(p.strip()).resolve() for p in os.getenv("CHAPTER_ROOTS", "/downloads").split(",") if p.strip()]
DATA_DIR = Path(os.getenv("CHAPTER_WORK_DIR", "/tmp/kapitel-work")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = Path(os.getenv("CHAPTER_LOG_FILE", "/config/kapitel_logg.jsonl")).resolve()
DEFAULT_DIR = Path(os.getenv("CHAPTER_DEFAULT_DIR", "/downloads/1 Klubben 1"))

DEFAULT_PHRASES = "30 sekunder, trettio sekunder"
DEFAULT_OFFSET = 20
JOB_MAX_AGE = 24 * 3600

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".mov"}
TEXT_SUB_EXT = {".srt", ".vtt", ".ass", ".ssa"}
SWE_TAGS = {"sv", "swe", "sve", "svenska", "swedish"}
SUB_MODIFIERS = {"forced", "sdh", "hi", "cc", "default"}

bp = Blueprint("chapters", __name__, url_prefix="/kapitel")

JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
LOG_LOCK = threading.Lock()
CONVERT_LOCK = threading.Lock()  # bara ett avsnitt åt gången


class NoMatch(RuntimeError):
    """Undertexten innehåller ingen träff på frasen."""


# ================================================================== logg
def log_event(**entry) -> None:
    entry = {"tid": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **entry}
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_LOCK, LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_log() -> list[dict]:
    if not LOG_FILE.exists():
        return []
    rows = []
    with LOG_LOCK, LOG_FILE.open(encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def latest_by_file(rows: list[dict]) -> dict[str, dict]:
    return {r["fil"]: r for r in rows if "fil" in r}


# ================================================================== hjälpfunktioner
def fmt(ms: float, with_ms: bool = False) -> str:
    ms = int(round(ms))
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, milli = divmod(rest, 1000)
    if with_ms:
        return f"{h:02d}:{m:02d}:{s:02d}.{milli:03d}"
    return f"{h}:{m:02d}:{s:02d}"


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def probe_duration_ms(video: Path) -> int:
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(video)])
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError("Kunde inte läsa videons längd (ffprobe misslyckades).")
    return int(float(r.stdout.strip()) * 1000)


def extract_embedded_subtitle(video: Path, out: Path) -> None:
    """Plockar ut en textbaserad undertext ur videon (föredrar svenska)."""
    r = run(["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index:stream_tags=language",
             "-of", "csv=p=0", str(video)])
    streams = [line.split(",") for line in r.stdout.strip().splitlines() if line.strip()]
    if not streams:
        raise RuntimeError("Ingen undertextfil hittades bredvid videon och den har inga inbäddade undertexter.")
    streams.sort(key=lambda s: 0 if len(s) > 1 and s[1] in ("swe", "sv") else 1)
    for s in streams:
        r = run(["ffmpeg", "-y", "-i", str(video), "-map", f"0:{s[0]}", "-c:s", "srt", str(out)])
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            return
    raise RuntimeError("Kunde inte extrahera någon textbaserad undertext ur videon "
                       "(bildbaserade undertexter som PGS/VobSub stöds inte).")


def find_sibling_subtitle(video: Path) -> Path | None:
    """
    Väljer undertext bredvid videon. Rangordning:
      1. <namn>.sv.srt
      2. andra svenska undertexter (.swe.srt, .svenska.ass …), ej forced före forced
      3. omärkt undertext (<namn>.srt)
    Undertexter märkta med annat språk (.en.srt …) hoppas över.
    """
    stem = video.stem.lower()
    best_key, best = None, None
    try:
        files = list(video.parent.iterdir())
    except OSError:
        return None
    for f in files:
        suffix = f.suffix.lower()
        name = f.name.lower()
        if suffix not in TEXT_SUB_EXT or not name.startswith(stem + ".") or not f.is_file():
            continue
        tags = name[: -len(suffix)][len(stem):].strip(".")
        tokens = [t for t in tags.split(".") if t]
        lang = {t for t in tokens if t not in SUB_MODIFIERS}
        if lang and not (lang & SWE_TAGS):
            continue  # annat språk
        is_swe = bool(lang & SWE_TAGS)
        exact = tokens == ["sv"] and suffix == ".srt"
        key = (not exact, not is_swe, "forced" in tokens, suffix != ".srt", len(name))
        if best_key is None or key < best_key:
            best_key, best = key, f
    return best


def build_patterns(phrases: str) -> list[re.Pattern]:
    pats = []
    for p in phrases.split(","):
        p = p.strip()
        if p:
            pats.append(re.compile(r"\b" + r"\s+".join(map(re.escape, p.split())), re.IGNORECASE))
    return pats


def find_markers(sub_path: Path, patterns: list[re.Pattern], offset_s: float) -> list[dict]:
    subs = pysubs2.load(str(sub_path), encoding="utf-8")
    hits = []
    for ev in subs:
        text = ev.plaintext.replace("\n", " ")
        if not text.strip():
            continue
        for pat in patterns:
            for m in pat.finditer(text):
                # uppskatta när i repliken frasen sägs (proportionellt över texten)
                frac = m.start() / max(len(text), 1)
                said_ms = ev.start + frac * (ev.end - ev.start)
                hits.append({
                    "said_ms": said_ms,
                    "marker_ms": max(0.0, said_ms - offset_s * 1000),
                    "text": text.strip(),
                })
    hits.sort(key=lambda h: h["marker_ms"])
    unique = []
    for h in hits:  # slå ihop dubbletter inom 1 sekund
        if unique and h["marker_ms"] - unique[-1]["marker_ms"] < 1000:
            continue
        unique.append(h)
    return unique


def chapter_starts(markers: list[dict]) -> list[tuple[int, str]]:
    starts = [(0, "Start")] if markers and markers[0]["marker_ms"] > 1000 else []
    for i, mk in enumerate(markers, 1):
        starts.append((int(mk["marker_ms"]), f"Markör {i} – 30 sek kvar"))
    return starts


def write_ffmetadata(markers: list[dict], duration_ms: int, path: Path) -> None:
    starts = chapter_starts(markers)
    lines = [";FFMETADATA1"]
    for i, (start, title) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else duration_ms
        if end <= start:
            end = start + 1
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={end}", f"title={title}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_mkv_chapters_xml(markers: list[dict], path: Path) -> None:
    xml = ['<?xml version="1.0" encoding="UTF-8"?>', "<Chapters>", "<EditionEntry>"]
    for ms, title in chapter_starts(markers):
        xml.append(
            "<ChapterAtom>"
            f"<ChapterTimeStart>{fmt(ms, True)}000000</ChapterTimeStart>"
            f"<ChapterDisplay><ChapterString>{escape(title)}</ChapterString>"
            "<ChapterLanguage>swe</ChapterLanguage></ChapterDisplay>"
            "</ChapterAtom>"
        )
    xml += ["</EditionEntry>", "</Chapters>"]
    path.write_text("\n".join(xml), encoding="utf-8")


def write_chapter_txt(markers: list[dict], path: Path) -> None:
    out = []
    for i, mk in enumerate(markers, 1):
        out.append(f"CHAPTER{i:02d}={fmt(mk['marker_ms'], True)}")
        out.append(f"CHAPTER{i:02d}NAME=Markör {i}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def find_mkvpropedit() -> str | None:
    found = shutil.which("mkvpropedit")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            cand = Path(base) / "MKVToolNix" / "mkvpropedit.exe"
            if cand.exists():
                return str(cand)
    return None


def cleanup_old_jobs() -> None:
    now = time.time()
    with LOCK:
        for jid in [j for j, v in JOBS.items() if now - v["created"] > JOB_MAX_AGE]:
            JOBS.pop(jid, None)
    for d in DATA_DIR.iterdir():
        if d.is_dir() and now - d.stat().st_mtime > JOB_MAX_AGE:
            shutil.rmtree(d, ignore_errors=True)


# ================================================================== själva omvandlingen
def convert(video: Path, sub: Path | None, phrases: str, offset_s: float, editable: bool,
            workdir: Path, step=lambda msg: None) -> dict:
    """
    Lägger kapitel i `video`. editable=True → filen ändras på plats.
    Returnerar {"markers", "sub_name", "method", "output"}.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    if sub is None:
        step("Letar efter undertext …")
        sub = find_sibling_subtitle(video)
    if sub is None:
        step("Extraherar undertext ur videon …")
        sub = workdir / "embedded.srt"
        extract_embedded_subtitle(video, sub)
        sub_name = "inbäddad"
    else:
        sub_name = sub.name

    step("Söker i undertexten …")
    markers = find_markers(sub, build_patterns(phrases), offset_s)
    if not markers:
        raise NoMatch("Hittade ingen träff på frasen i undertexten.")
    duration = probe_duration_ms(video)
    markers = [m for m in markers if m["marker_ms"] < duration]
    write_chapter_txt(markers, workdir / "chapters.txt")

    ext = video.suffix.lower()
    mkvprop = find_mkvpropedit()
    if editable and ext == ".mkv" and mkvprop:
        step("Lägger in kapitel (mkvpropedit) …")
        xml = workdir / "chapters.xml"
        write_mkv_chapters_xml(markers, xml)
        r = run([mkvprop, str(video), "--chapters", str(xml)])
        if r.returncode not in (0, 1):  # 1 = varningar
            raise RuntimeError("mkvpropedit misslyckades: " + (r.stdout + r.stderr)[-600:])
        return {"markers": markers, "sub_name": sub_name, "method": "mkvpropedit", "output": video}

    step("Skriver kapitel med ffmpeg (hela filen kopieras) …")
    meta = workdir / "chapters.ffmeta"
    write_ffmetadata(markers, duration, meta)
    out_ext = ext if ext in VIDEO_EXT else ".mkv"
    replace_in_place = editable and out_ext == ext
    out = video.with_name(f".tmp_kapitel_{video.name}") if replace_in_place \
        else workdir / f"{video.stem}.kapitel{out_ext}"
    base = ["ffmpeg", "-y", "-i", str(video), "-i", str(meta)]
    tail = ["-map_chapters", "1", "-map_metadata", "0", "-c", "copy", str(out)]
    r = run(base + ["-map", "0"] + tail)
    if r.returncode != 0:  # t.ex. mp4 som inte stödjer alla strömmar
        r = run(base + ["-map", "0:v", "-map", "0:a?"] + tail)
    if r.returncode != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg misslyckades: " + r.stderr[-600:])
    if replace_in_place:
        try:
            os.replace(out, video)
        except OSError as e:
            out.unlink(missing_ok=True)
            raise RuntimeError(f"Kunde inte ersätta originalfilen (används den av något?): {e}")
        out = video
    return {"markers": markers, "sub_name": sub_name, "method": "ffmpeg", "output": out}


# ================================================================== jobb
def run_batch(jid: str, videos: list[Path], phrases: str, offset_s: float) -> None:
    for i, video in enumerate(videos):
        item = JOBS[jid]["items"][i]

        def update(**kw):
            with LOCK:
                item.update(kw)

        update(state="väntar på tur …")
        with CONVERT_LOCK:
            update(state="pågår", detail="")
            try:
                res = convert(video, None, phrases, offset_s, True, DATA_DIR / jid / str(i),
                              step=lambda m: update(detail=m))
                st = video.stat()
                n = len(res["markers"])
                log_event(fil=str(video), status="klar", markörer=n, undertext=res["sub_name"],
                          metod=res["method"], mtime=int(st.st_mtime), storlek=st.st_size)
                update(state="klar ✔", detail=f"{n} markörer · undertext: {res['sub_name']} · {res['method']}")
            except NoMatch as e:
                _log_failure(video, "inga träffar", str(e))
                update(state="inga träffar", detail=str(e))
            except Exception as e:  # noqa: BLE001
                _log_failure(video, "fel", str(e))
                update(state="fel", detail=str(e))
    with LOCK:
        JOBS[jid]["state"] = "done"


def _log_failure(video: Path, status: str, message: str) -> None:
    try:
        st = video.stat()
        extra = {"mtime": int(st.st_mtime), "storlek": st.st_size}
    except OSError:
        extra = {}
    log_event(fil=str(video), status=status, meddelande=message, **extra)


# ================================================================== mappbläddring
def resolve_dir(raw: str | None) -> Path:
    if not raw:
        abort(400)
    p = Path(raw.strip().strip('"')).expanduser().resolve()
    if not any(r == p or r in p.parents for r in ROOTS):
        abort(403)
    if not p.is_dir():
        abort(404)
    return p


def file_status(video: Path, entry: dict | None) -> tuple[str, str, bool]:
    """(text, css-klass, ska_förväljas_som_obearbetad)"""
    if not entry:
        return "Ej bearbetad", "", True
    try:
        changed = int(video.stat().st_mtime) != entry.get("mtime")
    except OSError:
        changed = False
    when = entry.get("tid", "")
    if entry["status"] == "klar":
        if changed:
            return f"Klar {when}, men filen har ändrats sedan dess", "warn", True
        return f"✔ Klar {when} · {entry.get('markörer', '?')} markörer", "ok", False
    if entry["status"] == "inga träffar":
        return f"Inga träffar {when}", "warn", bool(changed)
    return f"Fel {when}: {entry.get('meddelande', '')[:120]}", "bad", True


def list_dir(cur: Path) -> tuple[list[dict], list[dict]]:
    latest = latest_by_file(read_log())
    dirs, files = [], []
    for e in sorted(cur.iterdir(), key=lambda p: p.name.lower()):
        try:
            if e.is_dir():
                if not e.name.startswith((".", "$")):
                    dirs.append({"name": e.name, "path": str(e)})
            elif e.is_file() and e.suffix.lower() in VIDEO_EXT and not e.name.startswith(".tmp_kapitel_"):
                sub = find_sibling_subtitle(e)
                text, css, is_new = file_status(e, latest.get(str(e)))
                files.append({"name": e.name, "sub": sub.name if sub else None,
                              "status": text, "css": css, "new": is_new})
        except OSError:
            continue
    return dirs, files


# ================================================================== sidor (använder appens /static/style.css)
PAGE = r"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kapitelmarkörer – Media Downloader</title>
<link rel="stylesheet" href="/static/style.css">
<style>
.ok{color:#26734d}.warn{color:#b26a00}.bad{color:#b42318}
.path{overflow-wrap:anywhere}
table.list{width:100%;border-collapse:collapse;margin-top:10px}
table.list td,table.list th{text-align:left;padding:8px 6px;border-bottom:1px solid #edf0f2;vertical-align:top;font-size:14px}
table.list input[type=checkbox]{width:auto;margin:2px 0 0}
button.sm{width:auto;margin:0 6px 0 0;padding:6px 10px;background:#eef1f4;color:#17202a;border:1px solid #cbd2d9;font-weight:600}
ul.dirs{margin:8px 0 0;padding-left:20px;line-height:1.9}
.muted{color:#697580}
</style></head><body><main class="wrap">
<nav class="quick-links"><a href="/">← Media Downloader</a><a href="{{ url_for('chapters.home') }}">Kapitelmarkörer</a><a href="{{ url_for('chapters.log_view') }}">Logg</a></nav>
<section class="hero"><div class="logo">✂</div><div><h1>Kapitelmarkörer</h1>
<p>Lägger ett kapitel före varje «30 sekunder» i undertexten</p></div></section>
{{ body|safe }}
</main></body></html>"""

HOME = r"""
<section class="card">
  <h2>Välj mapp</h2>
  <p class="hint">Välj en mapp med avsnitt, kryssa i de du vill ha kapitel för.</p>
  <ul class="dirs">
  {% for r in roots %}<li><a href="{{ url_for('chapters.browse', path=r) }}">📂 {{ r }}</a></li>{% endfor %}
  </ul>
</section>"""

BROWSE = r"""
<section class="card">
<h2 class="path">📂 {{ cur }}</h2>
<form method="get" action="{{ url_for('chapters.browse') }}">
  <label for="pathbox">Byt mapp <span class="muted">(skriv en sökväg)</span></label>
  <input id="pathbox" type="text" name="path" value="{{ cur }}">
  <button type="submit" class="sm" style="margin-top:8px">Öppna</button>
  <a href="{{ url_for('chapters.home') }}">Standardmapp</a> ·
  <a href="{{ url_for('chapters.home', val=1) }}">Andra rotmappar</a>
</form>
{% if parent %}<p><a href="{{ url_for('chapters.browse', path=parent) }}">⬆ Upp en nivå</a></p>{% endif %}
{% if dirs %}<ul class="dirs">
  {% for d in dirs %}<li><a href="{{ url_for('chapters.browse', path=d.path) }}">📁 {{ d.name }}</a></li>{% endfor %}
</ul>{% endif %}
{% if not dirs and not files %}<p class="muted">Inga videofiler (mkv, mp4, m4v, mov) eller undermappar här.</p>{% endif %}
</section>
{% if files %}
<form method="post" action="{{ url_for('chapters.batch_start') }}">
<input type="hidden" name="folder" value="{{ cur }}">
<section class="card">
  <h2>Avsnitt</h2>
  <button type="button" class="sm" onclick="sel('all')">Markera alla</button>
  <button type="button" class="sm" onclick="sel('new')">Endast obearbetade</button>
  <button type="button" class="sm" onclick="sel('none')">Avmarkera alla</button>
  <div style="overflow-x:auto"><table class="list">
    <tr><th></th><th>Fil</th><th>Undertext</th><th>Status</th></tr>
    {% for f in files %}
    <tr>
      <td><input type="checkbox" name="file" value="{{ f.name }}" data-new="{{ 1 if f.new else 0 }}"></td>
      <td class="path">{{ f.name }}</td>
      <td class="path">{% if f.sub %}{{ f.sub }}{% else %}<span class="muted">ingen bredvid – försöker inbäddad</span>{% endif %}</td>
      <td class="{{ f.css }}">{{ f.status }}</td>
    </tr>
    {% endfor %}
  </table></div>
</section>
<section class="card">
  <label for="phrases">Fras att söka efter <span class="muted">(kommaseparerat)</span></label>
  <input id="phrases" type="text" name="phrases" value="{{ phrases }}">
  <label for="offset" style="margin-top:14px">Markör före frasen <span class="muted">(sekunder)</span></label>
  <input id="offset" type="number" name="offset" value="{{ offset }}" min="0" step="1">
  <p class="hint warn">Kapitlen skrivs direkt i originalfilerna.</p>
  <button type="submit">Skapa kapitel för markerade avsnitt</button>
</section>
</form>
<script>
function sel(mode){
  document.querySelectorAll('input[name=file]').forEach(c=>{
    c.checked = mode==='all' || (mode==='new' && c.dataset.new==='1');
  });
}
</script>
{% endif %}"""

BATCH_PAGE = r"""
<section class="card">
  <h2 id="sum">Arbetar …</h2>
  <div style="overflow-x:auto"><table class="list"><thead><tr><th>Avsnitt</th><th>Status</th><th>Detaljer</th></tr></thead><tbody id="tb"></tbody></table></div>
  <p id="after" class="hint" style="display:none">
    Klart. Kör <b>Skanna om metadata</b> för serien i Emby så dyker kapitlen upp.
    <a href="{{ url_for('chapters.browse', path=folder) }}">Tillbaka till mappen</a>
  </p>
</section>
<script>
const id = "{{ jid }}";
async function poll(){
  const j = await (await fetch("{{ url_for('chapters.status', jid=jid) }}")).json();
  const tb = document.getElementById("tb"); tb.innerHTML = "";
  j.items.forEach(it=>{
    const tr = document.createElement("tr");
    [it.name, it.state, it.detail].forEach(t=>{ const td = document.createElement("td"); td.textContent = t||""; tr.appendChild(td); });
    tb.appendChild(tr);
  });
  if(j.state==="done"){
    document.getElementById("sum").textContent = "Klart!";
    document.getElementById("after").style.display = "block";
  } else setTimeout(poll,1500);
}
poll();
</script>"""

LOG_PAGE = r"""
<section class="card">
<h2>Logg</h2>
<p class="hint">{{ rows|length }} poster (senaste först) · <a href="{{ url_for('chapters.log_raw') }}">ladda ner rå loggfil</a><br>
<span class="path">{{ logfile }}</span></p>
<div style="overflow-x:auto"><table class="list">
  <tr><th>Tid</th><th>Status</th><th>Fil</th><th>Markörer</th><th>Undertext</th><th>Metod</th><th>Meddelande</th></tr>
  {% for r in rows %}
  <tr>
    <td>{{ r.tid }}</td>
    <td class="{{ 'ok' if r.status == 'klar' else ('warn' if r.status == 'inga träffar' else 'bad') }}">{{ r.status }}</td>
    <td class="path">{{ r.fil }}</td><td>{{ r.get('markörer', '') }}</td>
    <td>{{ r.get('undertext', '') }}</td><td>{{ r.get('metod', '') }}</td><td>{{ r.get('meddelande', '') }}</td>
  </tr>
  {% else %}<tr><td colspan="7" class="muted">Inget har bearbetats ännu.</td></tr>{% endfor %}
</table></div>
</section>"""


def page(body: str) -> str:
    return render_template_string(PAGE, body=body)


def fail(msg: str, code: int = 400):
    return page(f'<section class="card"><p class="bad">{escape(msg)}</p>'
                f'<a href="{url_for("chapters.home")}">Tillbaka</a></section>'), code


@bp.get("/")
def home():
    # Standardmappen öppnas direkt, om den finns. ?val=1 visar mappvalet istället.
    if not request.args.get("val"):
        try:
            d = DEFAULT_DIR.resolve()
            if d.is_dir() and any(r == d or r in d.parents for r in ROOTS):
                return redirect(url_for("chapters.browse", path=str(d)))
        except OSError:
            pass
    return page(render_template_string(HOME, roots=[str(r) for r in ROOTS]))


@bp.get("/browse")
def browse():
    cur = resolve_dir(request.args.get("path"))
    parent = cur.parent if cur not in ROOTS else None
    dirs, files = list_dir(cur)
    return page(render_template_string(BROWSE, cur=str(cur), parent=str(parent) if parent else None,
                                       dirs=dirs, files=files, phrases=DEFAULT_PHRASES,
                                       offset=DEFAULT_OFFSET))


@bp.post("/batch")
def batch_start():
    cleanup_old_jobs()
    folder = resolve_dir(request.form.get("folder"))
    names = request.form.getlist("file")
    if not names:
        return fail("Du har inte markerat några avsnitt.")
    videos = []
    for n in names:
        v = (folder / n).resolve()
        if v.parent != folder or not v.is_file() or v.suffix.lower() not in VIDEO_EXT:
            return fail(f"Ogiltig fil: {n}")
        videos.append(v)
    phrases = request.form.get("phrases") or DEFAULT_PHRASES
    try:
        offset = max(0.0, float(request.form.get("offset", DEFAULT_OFFSET)))
    except ValueError:
        offset = float(DEFAULT_OFFSET)

    jid = uuid.uuid4().hex
    with LOCK:
        JOBS[jid] = {"state": "working", "created": time.time(), "folder": str(folder),
                     "items": [{"name": v.name, "state": "köad", "detail": ""} for v in videos]}
    threading.Thread(target=run_batch, args=(jid, videos, phrases, offset), daemon=True).start()
    return redirect(url_for("chapters.batch_view", jid=jid))


@bp.get("/batch/<jid>")
def batch_view(jid):
    j = JOBS.get(jid)
    if not j:
        abort(404)
    return page(render_template_string(BATCH_PAGE, jid=jid, folder=j["folder"]))


@bp.get("/status/<jid>")
def status(jid):
    j = JOBS.get(jid)
    if not j:
        abort(404)
    with LOCK:
        return jsonify({"state": j["state"], "items": j["items"]})


@bp.get("/logg")
def log_view():
    rows = list(reversed(read_log()))[:500]
    return page(render_template_string(LOG_PAGE, rows=rows, logfile=str(LOG_FILE)))


@bp.get("/logg/raw")
def log_raw():
    from flask import send_file
    if not LOG_FILE.exists():
        abort(404)
    return send_file(LOG_FILE, mimetype="text/plain", download_name=LOG_FILE.name)
