# Media Downloader

Webbgränssnitt för yt-dlp + svtplay-dl.

## Funktioner

- Auto-val av yt-dlp/svtplay-dl
- Kvalitetsval
- Undertexter laddas alltid ner
- Standardmapp: `Nedladdningar Osorterade`
- Välj befintlig mapp under `/downloads`
- Skriv ett nytt mappnamn; mappen skapas automatiskt
- Pågående jobb med procent och status
- Misslyckade jobb visar felstatus och senaste output
- Nedladdade filer visas inklusive undermappar
- YouTube använder yt-dlp; övriga URL:er använder svtplay-dl.
- Kapitel och thumbnail laddas alltid ner automatiskt.
- TV4 Play-token kan sparas gemensamt för alla användare
- Filer och mappar kan laddas upp till en valbar undermapp
- Kapitelmarkörer (`/kapitel/`): välj en mapp, kryssa i avsnitt, så läggs ett kapitel 20 s före varje «30 sekunder» i undertexten (se nedan)

## TrueNAS

Host-mappen `/mnt/Hem-NAS/media/UWTD-Nedladdningar` monteras som `/downloads`.

Port: `8083`.

TV4 Play-token sparas i Docker-volymen `media-downloader-config` och skickas till
`svtplay-dl` vid nedladdning.

Uppladdningar sparas i `/mnt/Hem-NAS/media/uppladdningar` på TrueNAS.

## Start

Bygg/deploya med Portainer Stack eller:

```bash
docker compose up -d --build
```


### v17-fixed
- Utgår från v17.
- Fixar SVT Play `--all-episodes` så att URL:en skickas med i kommandot.
- Behåller svtplay-dl:s automatiska filnamn, inklusive punkt-/ID-strukturen, så att video och undertext får exakt matchande namn.
- Låser svtplay-dl till 4.197.

## Kapitelmarkörer (`/kapitel/`)

Bläddra i `/downloads`, kryssa i avsnitt och klicka *Skapa kapitel*. Programmet söker i undertexten efter
«30 sekunder» / «trettio sekunder» och lägger ett kapitel 20 sekunder före varje träff, inbäddat i videofilen
(syns i bl.a. Emby efter «Skanna om metadata»).

- Undertext väljs automatiskt: `Avsnitt.sv.srt` först, sedan andra svenska (`.swe.srt` …), sedan omärkt `.srt`,
  sedan inbäddad undertext. Undertexter märkta med andra språk (`.en.srt`) hoppas över.
- mkv-filer får kapitel via `mkvpropedit` (några sekunder, filen skrivs inte om). Övriga format skrivs om med ffmpeg.
- **Kapitlen skrivs direkt i originalfilerna.**
- Allt loggas i `/config/kapitel_logg.jsonl` (config-volymen) och visas under `/kapitel/logg`.
  Loggen används också för att markera redan bearbetade avsnitt.

Startmappen är `/downloads/1 Klubben 1` (ändra med `CHAPTER_DEFAULT_DIR`). Du kan byta mapp på sidan genom att skriva en sökväg
eller klicka dig fram.

Miljövariabler (valfria): `CHAPTER_DEFAULT_DIR`, `CHAPTER_ROOTS` (kommaseparerade mappar som får bläddras, standard `/downloads`),
`CHAPTER_LOG_FILE`, `CHAPTER_WORK_DIR`.

Vill du även bearbeta Embys mediebibliotek direkt: montera mappen i `docker-compose.yml`
(t.ex. `/mnt/Hem-NAS/media/Serier:/serier`) och sätt `CHAPTER_ROOTS=/downloads,/serier`.

## Wake-on-LAN (`/wol/`)

Lägg till datorer med namn + MAC-adress. Varje dator blir en egen knapp som startar just den datorn med ett tryck.
Länken **⏻ Starta dator** finns i snabbmenyn. Datorerna sparas i `/config/wol.json` (config-volymen) och kan tas bort med ✕.

- Containern körs med `network_mode: host` (se `docker-compose.yml`) så att startsignalen når hemnätverket.
  Webbsidan ligger kvar på port 8083 via `PORT=8083`.
- Datorn måste ha Wake-on-LAN påslaget i BIOS/UEFI och i nätverkskortets inställningar.
- Miljövariabler (valfria): `WOL_FILE`, `WOL_BROADCAST` (standard `255.255.255.255,192.168.0.255`).

## Parallella avsnitt

Vid «alla avsnitt» och «senaste NN» hämtas episodlistan först och därefter laddas flera avsnitt ner samtidigt
(standard 3). Ändra med miljövariabeln `PARALLEL_EPISODES` (1–5; `1` = ett i taget som förut).
Loggen märks med `[n/totalt]` så att man ser vilket avsnitt en rad hör till. Misslyckas ett avsnitt fortsätter de andra,
och jobbet visar i slutet vilka som felade. En enskild film går inte att snabba upp på det här sättet.
