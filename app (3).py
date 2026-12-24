import os
import json
import re
import shlex
import subprocess
import threading
import shutil
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from html import unescape
from urllib.request import Request, urlopen

from flask import Flask, jsonify, render_template, request, send_from_directory

from chapters import bp as chapters_bp
from wol import bp as wol_bp

app = Flask(__name__)
app.register_blueprint(chapters_bp)  # /kapitel – kapitelmarkörer
app.register_blueprint(wol_bp)  # /wol – Wake-on-LAN

# /downloads is the host directory:
# /mnt/Hem-NAS/media/UWTD-Nedladdningar
DOWNLOAD_DIR = Path("/downloads")
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/uploads"))
TOKEN_FILE = Path(os.getenv("TV4_TOKEN_FILE", "/config/tv4play-token"))
DEFAULT_FOLDER = "Nedladdningar Osorterade"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
(DOWNLOAD_DIR / DEFAULT_FOLDER).mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

jobs = {}
lock = threading.Lock()

def _env_int(name, default, lo, hi):
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        value = default
    return max(lo, min(hi, value))


# Hur många avsnitt som laddas ner samtidigt vid "alla avsnitt" / "senaste NN".
# Sätt PARALLEL_EPISODES=1 för att ladda ner ett i taget som förut.
MAX_PARALLEL = 5
PARALLEL_EPISODES = _env_int("PARALLEL_EPISODES", 3, 1, MAX_PARALLEL)

SVT_HOSTS = ("svtplay.se", "svt.se", "urplay.se", "ur.se")
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def choose_downloader(url, requested):
    host = re.sub(r"^www\.", "", re.split(r"/", url.split("://", 1)[-1])[0].lower())
    if any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS):
        return "yt-dlp"
    return "svtplay-dl"


def read_tv4_token():
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError):
        return ""


def save_tv4_token(token):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if token:
        temporary_file = TOKEN_FILE.with_suffix(".tmp")
        temporary_file.write_text(token + "\n", encoding="utf-8")
        temporary_file.replace(TOKEN_FILE)
    else:
        try:
            TOKEN_FILE.unlink()
        except FileNotFoundError:
            pass



def safe_upload_path(value):
    value = (value or "").strip().replace("\\", "/")
    parts = []
    for part in value.split("/"):
        part = part.strip()
        if not part or part in (".", ".."):
            continue
        part = re.sub(r'[<>:"|?*\x00-\x1f]+', "_", part).strip(" .")
        if part:
            parts.append(part[:120])
    return Path(*parts)


def safe_upload_file_path(value):
    path = safe_upload_path(value)
    if not path.parts:
        return None
    return path



def sanitize_folder_name(value):
    value = unescape(str(value or "")).strip()
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return value[:120]


def _svt_url_program_slug(url):
    """Get the programme slug from a normal SVT Play /video/... URL."""
    try:
        parts = [p for p in url.split("?", 1)[0].split("#", 1)[0].split("/") if p]
        for i, part in enumerate(parts):
            if part.lower() == "video" and i + 2 < len(parts):
                # /video/<video-id>/<programme>/<episode-slug>
                candidate = parts[i + 2]
                if candidate and candidate.lower() not in {"video", "play"}:
                    return candidate
    except Exception:
        pass
    return ""


def _svt_humanize_slug(value):
    """Turn common SVT URL slugs into a pleasant Swedish folder/file name."""
    value = unescape(str(value or "")).strip()
    value = value.replace("_", " ").replace("-", " ").replace(".", " ")
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        return ""

    # Common Swedish words whose URL slugs lose diacritics.
    replacements = {
        "allsang": "allsång",
        "sang": "sång",
        "pa": "på",
        "for": "för",
        "fran": "från",
    }
    words = []
    for word in value.split():
        lower = word.lower()
        word = replacements.get(lower, word)
        words.append(word)

    # Programme names are normally written in title case. Keep short Swedish
    # connecting words lowercase after the first word.
    words = [w[:1].upper() + w[1:] if w else w for w in words]
    for i in range(1, len(words)):
        if words[i].lower() in {"på", "i", "och", "av", "för", "med", "från", "till", "om"}:
            words[i] = words[i].lower()
    return sanitize_folder_name(" ".join(words))


def _tv4_humanize_program_name(value):
    """Turn a TV4 programme title/slug into a clean folder name."""
    value = unescape(str(value or "")).strip()
    value = re.sub(r"\s+[-–—|]\s*(?:Avsnitt|Episode)\s+\d+.*$", "", value, flags=re.I)
    value = re.sub(r"\s*,?\s*Säsong\s+\d+.*$", "", value, flags=re.I)
    value = value.replace("_", " ").replace("-", " ").replace(".", " ")
    value = re.sub(r"\s+", " ", value).strip(" .?\t\r\n")
    if not value:
        return ""
    words = [w[:1].upper() + w[1:] if w else w for w in value.split()]
    for i in range(1, len(words)):
        if words[i].lower() in {"på", "i", "och", "av", "för", "med", "från", "till", "om"}:
            words[i] = words[i].lower()
    return sanitize_folder_name(" ".join(words))


def get_tv4_program_name(url):
    """Get the programme name from TV4 /program/... or /video/... URLs.

    A TV4 program page contains the programme slug directly in the URL. A
    single video URL only contains the episode slug, so for /video/... we
    fetch the page title/og:title and strip the episode/season suffix.
    """
    try:
        clean_url = url.split("?", 1)[0].split("#", 1)[0]
        parts = [p for p in clean_url.split("/") if p]
        for i, part in enumerate(parts):
            if part.lower() == "program" and i + 2 < len(parts):
                candidate = parts[i + 2]
                if candidate and candidate.lower() not in {"program", "play"}:
                    name = _tv4_humanize_program_name(candidate)
                    if name:
                        return name

        # Single TV4 video URL, e.g. /video/<id>/avsnitt-5-... . The page
        # title is normally "Program - Avsnitt N, Säsong N".
        if any(part.lower() == "video" for part in parts):
            req = Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; MediaDownloader/1.0)",
                    "Accept": "text/html,application/xhtml+xml",
                },
            )
            with urlopen(req, timeout=10) as response:
                html = response.read().decode("utf-8", "ignore")

            candidates = []
            for pattern in (
                r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:title["\']',
                r'<title[^>]*>(.*?)</title>',
            ):
                match = re.search(pattern, html, flags=re.I | re.S)
                if match:
                    candidates.append(unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip())

            for candidate in candidates:
                name = _tv4_humanize_program_name(candidate)
                if name and not re.fullmatch(r"Avsnitt\s+\d+.*", name, flags=re.I):
                    return name
    except Exception:
        pass
    return ""


def get_svt_program_name(url):
    """Get a human-readable programme name, preferring the URL's programme slug.

    SVT's current single-episode pages do not always expose series metadata in
    the initial HTML. In those cases svtplay-dl can correctly download the
    episode but its --subfolder logic may classify it as a non-series and put it
    in 'movies'. The URL itself reliably contains the programme slug for normal
    /video/<id>/<programme>/<episode> links, so use that first.
    """
    slug = _svt_url_program_slug(url)
    name = _svt_humanize_slug(slug)
    if name:
        return name

    # Fallback for unusual pages: try metadata from the HTML.
    try:
        req = Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; MediaDownloader/1.0)",
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with urlopen(req, timeout=10) as response:
            html = response.read().decode("utf-8", "ignore")
        for pattern in (
            r'<meta[^>]+(?:property|name)=["\'](?:og:series|twitter:label1)["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:series|twitter:label1)["\']',
        ):
            match = re.search(pattern, html, flags=re.I)
            if match:
                name = sanitize_folder_name(match.group(1))
                if name:
                    return name
    except Exception:
        pass
    return ""


def _humanize_download_name(value):
    """Make svtplay-dl's dot/slug-heavy names readable without changing IDs."""
    value = unescape(str(value or ""))
    suffix = ""
    match = re.match(r"^(.*?)(-[0-9a-z]+-svtplay)(\.[^.]+)$", value, re.I)
    if match:
        value, suffix = match.group(1), match.group(2) + match.group(3)
    else:
        ext = Path(value).suffix
        if ext:
            suffix = ext
            value = value[:-len(ext)]

    value = value.replace("_", " ").replace("-", " ").replace(".", " ")
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        return ""
    words = []
    replacements = {"allsang": "allsång", "sang": "sång", "pa": "på", "for": "för", "fran": "från"}
    for word in value.split():
        words.append(replacements.get(word.lower(), word))
    pretty = " ".join(words)
    return sanitize_folder_name(pretty) + suffix


def _append_job_log(job_id, line):
    with lock:
        log_output = jobs[job_id].setdefault("log", [])
        log_output.append(line)
        jobs[job_id]["log"] = log_output[-2000:]


def _run_command(job_id, cmd, recent_output, progress_base=0.0, progress_span=100.0):
    """Run a downloader command while continuously updating the job log/progress."""
    display_command = shlex.join(cmd)
    _append_job_log(job_id, f"Kommando: {display_command}")
    with lock:
        jobs[job_id]["command"] = display_command

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        recent_output.append(line)
        del recent_output[:-20]
        _append_job_log(job_id, line)
        _update_job_title_from_line(job_id, line)

        progress = None
        m = re.search(r"(\d+(?:\.\d+)?)%", line)
        if m:
            progress = float(m.group(1))
        else:
            m = re.search(r"\[(\d+)\s*/\s*(\d+)\]", line)
            if m:
                current, total = int(m.group(1)), int(m.group(2))
                if total:
                    progress = current * 100 / total
        with lock:
            jobs[job_id]["message"] = line[-500:]
            jobs[job_id]["output"] = list(recent_output)
            if progress is not None:
                jobs[job_id]["progress"] = progress_base + (progress_span * progress / 100.0)

    return_code = proc.wait()
    return return_code


def _tv4_normalized_name(value):
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _move_tv4_fallback_files_to_program_folder(program_name):
    """Move TV4 files that nevertheless land in the fallback folder.

    TV4 filenames contain the programme title (for example
    ``vem.kan.styra.mauri...-tv4play.mp4``). Match that title instead of using
    timestamps: svtplay-dl may preserve/alter file timestamps, which made the
    previous mtime-based fallback unreliable.
    """
    if not program_name:
        return 0

    destination = DOWNLOAD_DIR / program_name
    destination.mkdir(parents=True, exist_ok=True)
    wanted = _tv4_normalized_name(program_name)
    if not wanted:
        return 0

    source_dir = DOWNLOAD_DIR / DEFAULT_FOLDER
    if not source_dir.exists():
        return 0

    moved = 0
    destination_resolved = destination.resolve()
    try:
        candidates = source_dir.rglob("*")
    except OSError:
        return 0

    for source in candidates:
        if not source.is_file():
            continue
        try:
            resolved = source.resolve()
            if destination_resolved in resolved.parents:
                continue
            filename_norm = _tv4_normalized_name(source.stem)
            if "tv4play" not in filename_norm or wanted not in filename_norm:
                continue
            target = destination / source.name
            if target.exists():
                continue
            shutil.move(str(source), str(target))
            moved += 1
        except OSError:
            continue

    return moved


def _extract_episode_urls(lines):
    urls = []
    seen = set()
    for line in lines:
        for match in re.findall(r"https?://[^\s<>\"']+", line):
            clean = match.rstrip(".,;)")
            if clean not in seen:
                seen.add(clean)
                urls.append(clean)
    return urls



def _set_job_title(job_id, title):
    title = sanitize_folder_name(title)
    if not title:
        return
    with lock:
        jobs[job_id]["title"] = title


def _update_job_title_from_line(job_id, line):
    # yt-dlp: [download] Destination: /downloads/Youtube/Title [id].mp4
    m = re.search(r"\[download\] Destination: (.+)$", line, re.I)
    if m:
        name = Path(m.group(1).strip()).name
        name = re.sub(r"\s*\[[^\]]+\]\.[^.]+$", "", name)
        name = re.sub(r"\.[^.]+$", "", name)
        if name:
            _set_job_title(job_id, name)
        return

    # svtplay-dl: infer a readable title from a destination path if one is logged.
    m = re.search(r"(?:Destination|Saving|Sparar):\s*(.+)$", line, re.I)
    if m:
        name = Path(m.group(1).strip()).name
        name = re.sub(r"\.[^.]+$", "", name)
        name = _humanize_download_name(name)
        if name:
            _set_job_title(job_id, name)


def _enumerate_episode_urls(job_id, url, is_tv4, tv4_token, include_clips, recent_output, why):
    """Hämtar en lista med episod-URL:er (nyaste först för SVT)."""
    # svtplay-dl's TV4 adapter gets episodes from the API in ASC order and
    # reverses that list internally by default. Passing --reverse disables
    # that internal reversal, which would make the first N episodes the OLDEST
    # on TV4. SVT needs the explicit reverse flag with the current behavior.
    enum_cmd = ["svtplay-dl", "--all-episodes", "--get-only-episode-url"]
    if not is_tv4:
        enum_cmd.append("--reverse")
    if tv4_token:
        enum_cmd += ["--token", tv4_token]
    if include_clips:
        enum_cmd += ["--include-clips"]
    enum_cmd.append(url)
    display_enum = shlex.join(enum_cmd).replace(tv4_token, "***REDACTED***") if tv4_token else shlex.join(enum_cmd)
    _append_job_log(job_id, f"Urvalskommando: {display_enum}")
    _append_job_log(job_id, why)

    enum_proc = subprocess.Popen(
        enum_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    enum_lines = []
    for raw_line in enum_proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        enum_lines.append(line)
        with lock:
            recent_output.append(line)
            del recent_output[:-20]
            jobs[job_id]["message"] = line[-500:]
            jobs[job_id]["output"] = list(recent_output)
        _append_job_log(job_id, line)
    enum_code = enum_proc.wait()
    episode_urls = _extract_episode_urls(enum_lines)
    if enum_code != 0 or not episode_urls:
        raise RuntimeError(
            f"Kunde inte hämta episodlistan (kod {enum_code}). Hittade {len(episode_urls)} episod-URL:er."
        )
    return episode_urls


def _download_episodes(job_id, common, episode_urls, workers, is_tv4, program_name, tv4_token, recent_output):
    """Laddar ner avsnitten, upp till `workers` åt gången. Delar upp loggen med [n/total]."""
    total = len(episode_urls)
    workers = max(1, min(workers, total))
    progress = [0.0] * total
    failed = []
    stop = threading.Event()

    def redact(text):
        return text.replace(tv4_token, "***REDACTED***") if tv4_token else text

    def work(index, episode_url):
        if stop.is_set():
            return
        label = f"{index + 1}/{total}"
        cmd = list(common) + [episode_url]
        code = -1
        try:
            _append_job_log(job_id, f"[{label}] Startar avsnitt")
            _append_job_log(job_id, f"[{label}] Kommando: {redact(shlex.join(cmd))}")
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                tagged = f"[{label}] {line}"
                _append_job_log(job_id, tagged)
                if workers == 1:
                    _update_job_title_from_line(job_id, line)
                p = None
                m = re.search(r"(\d+(?:\.\d+)?)%", line)
                if m:
                    p = float(m.group(1))
                else:
                    m = re.search(r"\[(\d+)\s*/\s*(\d+)\]", line)
                    if m and int(m.group(2)):
                        p = int(m.group(1)) * 100 / int(m.group(2))
                with lock:
                    recent_output.append(tagged)
                    del recent_output[:-20]
                    jobs[job_id]["message"] = tagged[-500:]
                    jobs[job_id]["output"] = list(recent_output)
                    if p is not None:
                        progress[index] = min(p, 100.0)
                        jobs[job_id]["progress"] = sum(progress) / total
            code = proc.wait()
            if is_tv4 and workers == 1:
                moved = _move_tv4_fallback_files_to_program_folder(program_name)
                if moved:
                    _append_job_log(job_id, f"Flyttade {moved} TV4-fil(er) till mappen {program_name}.")
        except Exception as e:  # noqa: BLE001
            _append_job_log(job_id, f"[{label}] Fel: {e}")
        with lock:
            progress[index] = 100.0
            jobs[job_id]["progress"] = sum(progress) / total
        if code == 0:
            _append_job_log(job_id, f"[{label}] Klart")
        else:
            failed.append(index + 1)
            _append_job_log(job_id, f"[{label}] Misslyckades (kod {code})")
            if workers == 1:
                stop.set()  # som förut: avbryt vid första felet när avsnitt tas ett i taget

    _append_job_log(job_id, f"Laddar ner {total} avsnitt, {workers} åt gången.")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda item: work(*item), enumerate(episode_urls)))

    if is_tv4:
        # Flytta först när alla är klara, så att ingen fil flyttas medan den fortfarande skrivs.
        moved = _move_tv4_fallback_files_to_program_folder(program_name)
        if moved:
            _append_job_log(job_id, f"Flyttade {moved} TV4-fil(er) till mappen {program_name}.")
    if failed:
        raise RuntimeError(f"{len(failed)} av {total} avsnitt misslyckades (avsnitt {', '.join(map(str, sorted(failed)))}).")


def run_job(job_id, url, downloader, folder, quality, settings=None):
    settings = settings or {}
    target_dir = DOWNLOAD_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    mode_label = "Alla avsnitt" if settings.get("all_episodes") else (f"{int(settings.get('all_last') or 0)} senaste" if int(settings.get('all_last') or 0) > 0 else "")
    with lock:
        jobs[job_id]["status"] = "running"
        jobs[job_id]["message"] = f"Startar {downloader}…"
        jobs[job_id]["mode_label"] = mode_label

    all_episodes = bool(settings.get("all_episodes", False))
    all_last = int(settings.get("all_last", 0) or 0)
    effective_all_episodes = all_episodes or all_last > 0
    include_clips = bool(settings.get("include_clips", False))
    chapters = True
    raw_subtitles = bool(settings.get("raw_subtitles", False))
    thumbnail = True
    embed_thumbnail = bool(settings.get("embed_thumbnail", False))
    recent_output = []
    tv4_token = read_tv4_token() if downloader == "svtplay-dl" else ""

    try:
        if downloader == "svtplay-dl":
            # Both SVT Play and TV4 Play series/program pages should get their
            # own folder. SVT uses /video/<id>/<program>/<episode>, while TV4
            # uses /program/<id>/<program>.
            host = re.sub(r"^www\.", "", re.split(r"/", url.split("://", 1)[-1])[0].lower())
            is_tv4_url = host == "tv4play.se" or host.endswith(".tv4play.se") or host == "tv4.se" or host.endswith(".tv4.se")
            program_name = get_tv4_program_name(url) if is_tv4_url else get_svt_program_name(url)
            if program_name:
                _set_job_title(job_id, program_name)
            # Send both SVT and TV4 directly to the programme folder. TV4 is
            # additionally checked after each download because older/service-
            # specific svtplay-dl behavior can still fall back to the default
            # folder; the fallback mover then catches those files by programme
            # name rather than unreliable filesystem timestamps.
            svt_output_dir = target_dir / program_name if program_name else target_dir / DEFAULT_FOLDER
            svt_output_dir.mkdir(parents=True, exist_ok=True)

            common = ["svtplay-dl", "--output", str(svt_output_dir), "--all-subtitles"]
            if tv4_token:
                common += ["--token", tv4_token]
            if quality != "best":
                common += ["--quality", quality]
            if chapters:
                common += ["--chapters"]
            if raw_subtitles:
                common += ["--raw-subtitles"]
            if thumbnail:
                common += ["--thumbnail"]

            parallel = max(1, min(MAX_PARALLEL, int(settings.get("parallel") or PARALLEL_EPISODES)))

            if all_last > 0 or (effective_all_episodes and parallel > 1):
                # Do not rely on svtplay-dl's --all-last implementation here.
                # Enumerate episode URLs explicitly, newest first, then download
                # the selected URLs, several at a time. This avoids cases where
                # --all-last is ignored by a service-specific series-page parser.
                if all_last > 0:
                    why = f"Hämtar episodlistan för att välja exakt senaste {all_last} avsnitt…"
                else:
                    why = "Hämtar episodlistan för att kunna ladda ner flera avsnitt samtidigt…"
                episode_urls = _enumerate_episode_urls(
                    job_id, url, is_tv4_url, tv4_token, include_clips, recent_output, why)

                selected = episode_urls[:all_last] if all_last > 0 else episode_urls
                if all_last > 0:
                    _append_job_log(job_id, f"Hittade {len(episode_urls)} avsnitt. Väljer exakt {len(selected)} senaste:")
                else:
                    _append_job_log(job_id, f"Hittade {len(episode_urls)} avsnitt:")
                for i, episode_url in enumerate(selected, 1):
                    _append_job_log(job_id, f"  {i}. {episode_url}")

                _download_episodes(job_id, common, selected, parallel, is_tv4_url,
                                   program_name, tv4_token, recent_output)

            elif effective_all_episodes:
                cmd = list(common) + ["--all-episodes", url]
                if include_clips:
                    cmd += ["--include-clips"]
                display = shlex.join(cmd).replace(tv4_token, "***REDACTED***") if tv4_token else shlex.join(cmd)
                _append_job_log(job_id, f"Kommando: {display}")
                started_ns = time.time_ns()
                code = _run_command(job_id, cmd, recent_output)
                if is_tv4_url:
                    moved = _move_tv4_fallback_files_to_program_folder(program_name)
                    if moved:
                        _append_job_log(job_id, f"Flyttade {moved} TV4-fil(er) till mappen {program_name}.")
                if code != 0:
                    raise RuntimeError(f"Nedladdningen misslyckades (kod {code}).")
            else:
                cmd = list(common) + [url]
                display = shlex.join(cmd).replace(tv4_token, "***REDACTED***") if tv4_token else shlex.join(cmd)
                _append_job_log(job_id, f"Kommando: {display}")
                started_ns = time.time_ns()
                code = _run_command(job_id, cmd, recent_output)
                if is_tv4_url:
                    moved = _move_tv4_fallback_files_to_program_folder(program_name)
                    if moved:
                        _append_job_log(job_id, f"Flyttade {moved} TV4-fil(er) till mappen {program_name}.")
                if code != 0:
                    raise RuntimeError(f"Nedladdningen misslyckades (kod {code}).")


        else:
            outtmpl = str(target_dir / "Youtube" / "%(playlist_title|)s" / "%(title)s [%(id)s].%(ext)s")
            cmd = [
                "yt-dlp", "--newline", "-o", outtmpl,
                "--write-subs", "--write-auto-subs", "--sub-langs", "sv.*,en.*",
                # YouTube can rate-limit subtitle requests (HTTP 429). Slow
                # subtitle/request traffic down and retry HTTP failures with
                # exponential backoff instead of failing immediately.
                "--sleep-subtitles", "3",
                "--sleep-requests", "1",
                "--retries", "5",
                "--extractor-retries", "5",
                "--retry-sleep", "http:exp=2:30",
                "--ignore-errors",
            ]
            if raw_subtitles:
                cmd += ["--sub-format", "best"]
            else:
                cmd += ["--sub-format", "srt/vtt/ass/best"]
            if chapters:
                cmd += ["--embed-chapters"]
            if thumbnail:
                cmd += ["--write-thumbnail"]
            if embed_thumbnail:
                cmd += ["--embed-thumbnail"]
            if effective_all_episodes and all_last > 0:
                cmd += ["--playlist-reverse", "--playlist-end", str(all_last)]
            if quality == "best":
                cmd += ["-f", "bv*+ba/b"]
            else:
                cmd += ["-f", f"bv*[height<={quality}]+ba/b[height<={quality}]"]
            cmd += ["--merge-output-format", "mp4", url]
            display = shlex.join(cmd)
            _append_job_log(job_id, f"Kommando: {display}")
            code = _run_command(job_id, cmd, recent_output)
            if code != 0:
                raise RuntimeError(f"Nedladdningen misslyckades (kod {code}).")

        with lock:
            jobs[job_id]["output"] = recent_output
            jobs[job_id]["status"] = "done"
            jobs[job_id]["progress"] = 100
            jobs[job_id]["message"] = "Klar!"
    except Exception as e:
        with lock:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["message"] = str(e)[:500]
            jobs[job_id]["output"] = recent_output


@app.get("/")
def index():
    return render_template("index.html")


def parse_download_settings(data):
    quality = str(data.get("quality", "best"))
    if quality not in ("best", "1080", "720", "480", "360"):
        raise ValueError("Ogiltig kvalitet.")
    try:
        all_last = int(data.get("all_last", 0) or 0)
    except (TypeError, ValueError):
        raise ValueError("Antal senaste avsnitt måste vara ett heltal.")
    if all_last < 0 or all_last > 999:
        raise ValueError("Antal senaste avsnitt måste vara mellan 0 och 999.")
    parallel = None
    if data.get("parallel") not in (None, "", 0):
        try:
            parallel = int(data["parallel"])
        except (TypeError, ValueError):
            raise ValueError("Antal samtidiga avsnitt måste vara ett heltal.")
        if not 1 <= parallel <= MAX_PARALLEL:
            raise ValueError(f"Antal samtidiga avsnitt måste vara mellan 1 och {MAX_PARALLEL}.")
    return {
        "parallel": parallel,
        "chapters": bool(data.get("chapters", False)),
        "all_episodes": bool(data.get("all_episodes", False)),
        "all_last": all_last,
        "include_clips": bool(data.get("include_clips", False)),
        "raw_subtitles": bool(data.get("raw_subtitles", False)),
        "thumbnail": bool(data.get("thumbnail", False)),
        "embed_thumbnail": bool(data.get("embed_thumbnail", False)),
    }, quality


def create_job(url, downloader, quality, settings):
    job_id = uuid.uuid4().hex[:10]
    with lock:
        jobs[job_id] = {
            "id": job_id, "url": url, "downloader": downloader,
            "status": "queued", "progress": 0, "message": "Väntar…", "output": [], "log": [], "command": "",
            "title": "", "mode_label": "",
        }
    threading.Thread(
        target=run_job,
        args=(job_id, url, downloader, "", quality, settings),
        daemon=True,
    ).start()
    return jobs[job_id]


@app.post("/api/download")
def download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    requested = data.get("downloader", "auto")
    if not re.match(r"^https?://", url):
        return jsonify({"error": "Ange en giltig http/https-URL."}), 400
    if requested not in ("auto", "yt-dlp", "svtplay-dl"):
        return jsonify({"error": "Ogiltigt val av downloader."}), 400
    try:
        settings, quality = parse_download_settings(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    downloader = choose_downloader(url, requested)
    return jsonify(create_job(url, downloader, quality, settings))


@app.post("/api/download-all")
def download_all():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    requested = data.get("downloader", "auto")
    if not re.match(r"^https?://", url):
        return jsonify({"error": "Ange en giltig http/https-URL."}), 400
    if requested not in ("auto", "yt-dlp", "svtplay-dl"):
        return jsonify({"error": "Ogiltigt val av downloader."}), 400
    try:
        settings, quality = parse_download_settings(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    settings["all_episodes"] = True
    # This button explicitly means *all* episodes, even if the "Senaste NN"
    # setting contains a number.
    settings["all_last"] = 0
    downloader = choose_downloader(url, requested)
    item = create_job(url, downloader, quality, settings)
    return jsonify({"jobs": [item], "count": 1})


@app.get("/api/jobs/<job_id>")
def job(job_id):
    with lock:
        item = jobs.get(job_id)
        if not item:
            return jsonify({"error": "Jobbet finns inte."}), 404
        return jsonify(item)


@app.get("/api/settings")
def settings():
    return jsonify({"tv4_token_configured": bool(read_tv4_token())})


@app.post("/api/settings")
def update_settings():
    data = request.get_json(silent=True) or {}
    token = str(data.get("tv4_token") or "").strip()
    try:
        save_tv4_token(token)
    except OSError:
        return jsonify({"error": "Kunde inte spara TV4 Play-token på servern."}), 500
    return jsonify({"tv4_token_configured": bool(token)})


@app.get("/api/upload-folders")
def upload_folders():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    folders = [""]
    for path in UPLOAD_DIR.rglob("*"):
        if path.is_dir():
            folders.append(path.relative_to(UPLOAD_DIR).as_posix())
    return jsonify(sorted(set(folders), key=str.casefold))


@app.post("/api/upload")
def upload():
    folder = safe_upload_path(request.form.get("folder", ""))
    target_dir = UPLOAD_DIR / folder
    target_dir.mkdir(parents=True, exist_ok=True)

    raw_paths = request.form.get("paths", "[]")
    try:
        paths = json.loads(raw_paths)
    except (TypeError, ValueError):
        return jsonify({"error": "Ogiltig filinformation."}), 400

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "Välj minst en fil eller mapp."}), 400

    uploaded = 0
    try:
        for index, file in enumerate(files):
            relative_name = paths[index] if index < len(paths) else file.filename
            safe_name = safe_upload_file_path(relative_name)
            if safe_name is None:
                continue
            destination = UPLOAD_DIR / folder / safe_name
            destination.parent.mkdir(parents=True, exist_ok=True)
            file.save(destination)
            uploaded += 1
    except OSError:
        return jsonify({"error": "Kunde inte spara filerna på servern."}), 500

    return jsonify({"uploaded": uploaded, "folder": (folder / Path(".")).as_posix() if folder.parts else ""})



@app.get("/api/files")
def files():
    result = []
    if not DOWNLOAD_DIR.exists():
        return jsonify(result)

    for p in DOWNLOAD_DIR.rglob("*"):
        if p.is_file():
            rel = p.relative_to(DOWNLOAD_DIR).as_posix()
            try:
                size = p.stat().st_size
                mtime = p.stat().st_mtime
            except OSError:
                continue
            result.append({"name": rel, "size": size, "mtime": mtime})

    result.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify(result[:200])


@app.get("/download/<path:name>")
def get_file(name):
    return send_from_directory(DOWNLOAD_DIR, name, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
