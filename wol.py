"""
Wake-on-LAN – modul till Media Downloader
-----------------------------------------
Sidan /wol/ visar alla sparade datorer som egna knappar. Tryck på en knapp för
att skicka ett "magic packet" (UDP-broadcast) så att just den datorn startar.
Nya datorer läggs till med namn + MAC-adress och sparas till nästa gång.

OBS: broadcast når bara hemnätverket om containern kör med network_mode: host
(se docker-compose.yml). I vanligt bridge-läge stannar paketet i Docker-nätet.

Miljövariabler (valfria):
  WOL_FILE       var datorerna sparas (standard: /config/wol.json, dvs. config-volymen)
  WOL_BROADCAST  kommaseparerade broadcast-adresser (standard: 255.255.255.255,192.168.0.255)
"""
import json
import os
import re
import socket
import threading
import uuid
from pathlib import Path

from flask import Blueprint, jsonify, render_template_string, request

WOL_FILE = Path(os.getenv("WOL_FILE", "/config/wol.json"))
TARGETS = [t.strip() for t in os.getenv("WOL_BROADCAST", "255.255.255.255,192.168.0.255").split(",") if t.strip()]
PORTS = (9, 7)
MAX_NAME = 40

bp = Blueprint("wol", __name__, url_prefix="/wol")
_file_lock = threading.Lock()


def normalize_mac(raw: str | None) -> str | None:
    """Accepterar AA:BB:CC:DD:EE:FF, AA-BB-…, AABB.CCDD.EEFF och AABBCCDDEEFF."""
    cleaned = re.sub(r"[\s:\-.]", "", raw or "")
    if not re.fullmatch(r"[0-9A-Fa-f]{12}", cleaned):
        return None
    cleaned = cleaned.upper()
    return ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))


# ------------------------------------------------------------------ lagring
def _read_unlocked() -> list[dict]:
    try:
        data = json.loads(WOL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    computers = []
    for c in data.get("computers", []):
        mac = normalize_mac(c.get("mac")) if isinstance(c, dict) else None
        if mac:
            computers.append({"id": str(c.get("id") or uuid.uuid4().hex[:8]),
                              "name": str(c.get("name") or "Dator")[:MAX_NAME], "mac": mac})
    # äldre format med en enda adress: {"mac": "..."}
    old = normalize_mac(data.get("mac")) if not computers else None
    if old:
        computers.append({"id": uuid.uuid4().hex[:8], "name": "Dator", "mac": old})
    return computers


def _write_unlocked(computers: list[dict]) -> None:
    WOL_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = WOL_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"computers": computers}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(WOL_FILE)


def load_computers() -> list[dict]:
    with _file_lock:
        return _read_unlocked()


def add_computer(name: str, mac: str) -> dict:
    """Lägger till en dator. Finns MAC-adressen redan uppdateras namnet i stället."""
    with _file_lock:
        computers = _read_unlocked()
        name = (name or "").strip()[:MAX_NAME] or f"Dator {len(computers) + 1}"
        for c in computers:
            if c["mac"] == mac:
                c["name"] = name
                _write_unlocked(computers)
                return c
        entry = {"id": uuid.uuid4().hex[:8], "name": name, "mac": mac}
        computers.append(entry)
        _write_unlocked(computers)
        return entry


def remove_computer(cid: str) -> bool:
    with _file_lock:
        computers = _read_unlocked()
        kept = [c for c in computers if c["id"] != cid]
        if len(kept) == len(computers):
            return False
        _write_unlocked(kept)
        return True


def send_magic_packet(mac: str) -> tuple[int, list[str]]:
    """Skickar paketet till alla broadcast-adresser. Returnerar (antal skickade, fel)."""
    packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    sent, errors = 0, []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in TARGETS:
            for port in PORTS:
                try:
                    s.sendto(packet, (target, port))
                    sent += 1
                except OSError as e:
                    errors.append(f"{target}:{port} – {e}")
    return sent, errors


# ------------------------------------------------------------------ sida
PAGE = r"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Starta dator – Media Downloader</title>
<link rel="stylesheet" href="/static/style.css">
<style>
.ok{color:#26734d}.bad{color:#b42318}
.pc{display:flex;gap:8px;margin-bottom:10px;align-items:stretch}
.pc .wakebtn{flex:1;text-align:left;font-size:16px;padding:12px 14px}
.pc .wakebtn small{display:block;font-weight:400;opacity:.8;font-size:12px;margin-top:2px}
.pc .del{width:auto;margin-top:0;padding:0 14px;font-size:16px}
.empty{color:#697580}
</style></head><body><main class="wrap">
<nav class="quick-links"><a href="/">← Media Downloader</a></nav>
<section class="hero"><div class="logo">⏻</div><div><h1>Starta dator</h1>
<p>Wake-on-LAN</p></div></section>

<section class="card">
  <h2>Mina datorer</h2>
  <div id="list"><p class="empty">Laddar …</p></div>
  <p id="msg" class="hint" role="status"></p>
</section>

<section class="card">
  <h2>Lägg till dator</h2>
  <label for="name">Namn</label>
  <input id="name" type="text" maxlength="40" placeholder="t.ex. Spel-PC" autocomplete="off">
  <label for="mac" style="margin-top:14px">MAC-adress</label>
  <input id="mac" type="text" placeholder="AA:BB:CC:DD:EE:FF" autocomplete="off" autocapitalize="characters" spellcheck="false">
  <p class="hint">Datorn sparas som en egen knapp ovanför, så nästa gång är det bara att trycka på den.</p>
  <button id="add" type="button">Spara dator</button>
</section>

<script>
const list = document.getElementById("list"), msg = document.getElementById("msg");
const nameEl = document.getElementById("name"), macEl = document.getElementById("mac");
function show(text, cls){ msg.textContent = text; msg.className = "hint " + (cls||""); }
async function api(url, method, body){
  const r = await fetch(url, {method: method||"GET", headers:{"Content-Type":"application/json"},
                              body: body ? JSON.stringify(body) : undefined});
  return {ok:r.ok, data: await r.json().catch(()=>({}))};
}
function render(computers){
  list.innerHTML = "";
  if(!computers.length){
    const p = document.createElement("p"); p.className = "empty";
    p.textContent = "Inga datorer sparade ännu. Lägg till en nedan."; list.appendChild(p); return;
  }
  computers.forEach(c=>{
    const row = document.createElement("div"); row.className = "pc";
    const b = document.createElement("button"); b.type = "button"; b.className = "wakebtn";
    b.textContent = "⏻ " + c.name;
    const s = document.createElement("small"); s.textContent = c.mac; b.appendChild(s);
    b.addEventListener("click", async ()=>{
      b.disabled = true; show("Skickar till " + c.name + " …");
      try {
        const {ok, data} = await api("/wol/api/wake/" + c.id, "POST");
        show(ok ? data.message : (data.error || "Något gick fel."), ok ? "ok" : "bad");
      } catch(e){ show("Kunde inte nå servern.", "bad"); }
      b.disabled = false;
    });
    const d = document.createElement("button"); d.type = "button"; d.className = "del secondary-action";
    d.title = "Ta bort " + c.name; d.setAttribute("aria-label", "Ta bort " + c.name); d.textContent = "✕";
    d.addEventListener("click", async ()=>{
      if(!confirm("Ta bort " + c.name + "?")) return;
      await api("/wol/api/computers/" + c.id, "DELETE"); load(); show(c.name + " borttagen.");
    });
    row.appendChild(b); row.appendChild(d); list.appendChild(row);
  });
}
async function load(){
  try { const {data} = await api("/wol/api/computers"); render(data.computers || []); }
  catch(e){ list.textContent = "Kunde inte läsa sparade datorer."; }
}
document.getElementById("add").addEventListener("click", async ()=>{
  const {ok, data} = await api("/wol/api/computers", "POST", {name: nameEl.value, mac: macEl.value});
  if(ok){ nameEl.value = ""; macEl.value = ""; load(); show(data.computer.name + " sparad."); }
  else show(data.error || "Något gick fel.", "bad");
});
load();
</script>
</main></body></html>"""


@bp.get("/")
def home():
    return render_template_string(PAGE)


@bp.get("/api/computers")
def computers():
    return jsonify(computers=load_computers())


@bp.post("/api/computers")
def add():
    data = request.get_json(silent=True) or {}
    mac = normalize_mac((data.get("mac") or "").strip())
    if not mac:
        return jsonify(error="Ogiltig MAC-adress. Skriv den som AA:BB:CC:DD:EE:FF."), 400
    return jsonify(computer=add_computer(data.get("name") or "", mac))


@bp.delete("/api/computers/<cid>")
def delete(cid):
    if not remove_computer(cid):
        return jsonify(error="Datorn finns inte."), 404
    return jsonify(ok=True)


@bp.post("/api/wake/<cid>")
def wake(cid):
    computer = next((c for c in load_computers() if c["id"] == cid), None)
    if not computer:
        return jsonify(error="Datorn finns inte."), 404
    sent, errors = send_magic_packet(computer["mac"])
    if sent == 0:
        return jsonify(error="Kunde inte skicka paketet: " + "; ".join(errors)), 500
    return jsonify(message=f"Startsignal skickad till {computer['name']}. Det kan ta en halv minut innan datorn är igång.")
