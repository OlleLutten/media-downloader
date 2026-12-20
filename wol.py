"""
Wake-on-LAN – modul till Media Downloader
-----------------------------------------
Sidan /wol/ visar den sparade MAC-adressen och en knapp som skickar ett
"magic packet" (UDP-broadcast) så att datorn startar. Adressen sparas när du
startar datorn, så nästa gång är det bara att trycka på knappen.

OBS: broadcast når bara hemnätverket om containern kör med network_mode: host
(se docker-compose.yml). I vanligt bridge-läge stannar paketet i Docker-nätet.

Miljövariabler (valfria):
  WOL_FILE       var MAC-adressen sparas (standard: /config/wol.json, dvs. config-volymen)
  WOL_BROADCAST  kommaseparerade broadcast-adresser (standard: 255.255.255.255,192.168.0.255)
"""
import json
import os
import re
import socket
import threading
from pathlib import Path

from flask import Blueprint, jsonify, render_template_string, request

WOL_FILE = Path(os.getenv("WOL_FILE", "/config/wol.json"))
TARGETS = [t.strip() for t in os.getenv("WOL_BROADCAST", "255.255.255.255,192.168.0.255").split(",") if t.strip()]
PORTS = (9, 7)

bp = Blueprint("wol", __name__, url_prefix="/wol")
_file_lock = threading.Lock()


def normalize_mac(raw: str | None) -> str | None:
    """Accepterar AA:BB:CC:DD:EE:FF, AA-BB-…, AABB.CCDD.EEFF och AABBCCDDEEFF."""
    cleaned = re.sub(r"[\s:\-.]", "", raw or "")
    if not re.fullmatch(r"[0-9A-Fa-f]{12}", cleaned):
        return None
    cleaned = cleaned.upper()
    return ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))


def load_mac() -> str | None:
    try:
        with _file_lock:
            return normalize_mac(json.loads(WOL_FILE.read_text(encoding="utf-8")).get("mac"))
    except (OSError, ValueError, AttributeError):
        return None


def save_mac(mac: str | None) -> None:
    with _file_lock:
        if mac is None:
            WOL_FILE.unlink(missing_ok=True)
            return
        WOL_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = WOL_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"mac": mac}), encoding="utf-8")
        tmp.replace(WOL_FILE)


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


PAGE = r"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Starta dator – Media Downloader</title>
<link rel="stylesheet" href="/static/style.css">
<style>
.ok{color:#26734d}.bad{color:#b42318}
#wake{font-size:17px;padding:14px}
a.forget{font-size:13px}
</style></head><body><main class="wrap">
<nav class="quick-links"><a href="/">← Media Downloader</a></nav>
<section class="hero"><div class="logo">⏻</div><div><h1>Starta dator</h1>
<p>Wake-on-LAN</p></div></section>
<section class="card">
  <label for="mac">MAC-adress</label>
  <input id="mac" type="text" value="{{ mac }}" placeholder="AA:BB:CC:DD:EE:FF"
         autocomplete="off" autocapitalize="characters" spellcheck="false">
  <p class="hint">Adressen sparas när du startar datorn, så nästa gång är det bara att trycka på knappen.</p>
  <button id="wake" type="button">⏻ Starta datorn</button>
  <p id="msg" class="hint" role="status"></p>
  <p class="hint"><a href="#" id="forget" class="forget">Glöm sparad adress</a></p>
</section>
<script>
const macEl = document.getElementById("mac"), msg = document.getElementById("msg"), btn = document.getElementById("wake");
function show(text, cls){ msg.textContent = text; msg.className = "hint " + (cls||""); }
async function post(url, body){
  const r = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(body||{})});
  return {ok:r.ok, data: await r.json().catch(()=>({}))};
}
btn.addEventListener("click", async ()=>{
  btn.disabled = true; show("Skickar …");
  try {
    const {ok, data} = await post("{{ url_for('wol.wake') }}", {mac: macEl.value});
    if(ok){ macEl.value = data.mac; show(data.message, "ok"); } else show(data.error || "Något gick fel.", "bad");
  } catch(e){ show("Kunde inte nå servern.", "bad"); }
  btn.disabled = false;
});
document.getElementById("forget").addEventListener("click", async (e)=>{
  e.preventDefault();
  await post("{{ url_for('wol.forget') }}");
  macEl.value = ""; show("Sparad adress borttagen.");
});
</script>
</main></body></html>"""


@bp.get("/")
def home():
    return render_template_string(PAGE, mac=load_mac() or "")


@bp.post("/api/wake")
def wake():
    data = request.get_json(silent=True) or {}
    raw = (data.get("mac") or "").strip()
    mac = normalize_mac(raw) if raw else load_mac()
    if not mac:
        return jsonify(error="Ogiltig MAC-adress. Skriv den som AA:BB:CC:DD:EE:FF."), 400
    save_mac(mac)
    sent, errors = send_magic_packet(mac)
    if sent == 0:
        return jsonify(error="Kunde inte skicka paketet: " + "; ".join(errors)), 500
    return jsonify(mac=mac, message=f"Startsignal skickad till {mac}. Det kan ta en halv minut innan datorn är igång.")


@bp.post("/api/forget")
def forget():
    save_mac(None)
    return jsonify(ok=True)
