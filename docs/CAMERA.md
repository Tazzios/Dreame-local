# Lokale Kamera (Dreame L20 Ultra & LinkVisual-Modelle)

> **Getestet auf:** Dreame L20 Ultra (`dreame.vacuum.r2253c`, Firmware `4.3.6_1639`,
> ungerootet, komplett lokal über `dreame-local`). Modelle ohne Kamera (z. B.
> L10s Ultra Gen 2) bleiben unberührt — alle Kamera-Funktionen sind optional.

`dreame-local` unterstützt zwei Kamera-Betriebsarten:

| Modus | Internet / Cloud | Auflösung / FPS | Anwendungsfall |
|---|---|---|---|
| **1 – 100 % Offline** (Standard) | **keine** | 864×480 JPEG, Einzelbild / MJPEG (1–5 fps) / lokale MP4 | Fotos, Live-MJPEG in Home Assistant & Browser, Offline-Aufnahmen |
| **2 – Hybrid Live-Video** (optional) | nur kurzer Start-Trigger (~2 KB), Video 100 % im LAN | 30 fps H.264 über MediaMTX (RTSP / HLS / fMP4) | Flüssiger Live-Stream, Frigate-Objekterkennung, On-Demand + Offline-Fallback |

---

## 1. Wie die 100-%-Offline-Kamera funktioniert

Über den bestehenden lokalen MQTT-Broker (`:19973`) und den lokalen HTTP-Upload
(`:19980`) können Einzelbilder und ein MJPEG-Stream direkt vom Roboter abgerufen
werden — komplett ohne Aliyun-Cloud, ohne Internetzugang und ohne Root:

1. **Kamera-Session (`siid 10001`):**
   - Session registrieren: `action(siid=10001, aiid=4, in=[{"piid": 1100, "value": '{"session":"<uuid>"}'}])`
   - Video-PIN prüfen: `action(siid=10001, aiid=4, in=[{"piid": 1102, "value": '{"oldcode":"<sha256(pin)>","lazymode":0,"session":"<uuid>"}'}])`
   - Foto auslösen (`TAKE_PHOTO`): `action(siid=10001, aiid=1, in=[{"piid": 5, "value": '{"session":"<uuid>"}'}])`
2. **Lokale `oss_upload_url`-Antwort (`device.py`):**
   - Nach `TAKE_PHOTO` (und auch bei Hindernisfotos) fragt der Roboter per
     `oss_upload_url` nach einer PUT-URL und sendet einen 16-Zeichen-Hex-`key`.
   - Entscheidend ist der `urlMsg`-Wrapper (`{"result": {"urlMsg": {...}}}`):
     flache Antworten werden vom Roboter verworfen.
   - `dreame-local` liefert eine lokale PUT-URL auf
     `http://<LAN_IP>:19980/upload/obstacles/<dateiname>` und merkt sich den
     `key` pro Datei.
3. **Automatische AES-256-CBC-Entschlüsselung (`camera.py` + `main.py`):**
   - Der Roboter lädt das Bild verschlüsselt hoch (AES-256-CBC mit PKCS#7-Padding):
     - Schlüssel: `md5(key).hexdigest().encode("ascii")` (32 ASCII-Bytes)
     - Statischer IV: `b"aebf8c52e26a4767"` (16 Bytes)
   - `upload_server` entschlüsselt das JPEG direkt nach dem Upload im LAN,
     weckt wartende HTTP-Anfragen (`/api/camera/snapshot.jpg`, `/api/camera/mjpeg`)
     und hält maximal 30 temporäre Upload-Dateien vor.

### Einrichtung Modus 1 (100 % Offline)

Es ist kein zusätzlicher Container nötig. Lediglich zwei Einstellungen im Add-on
(bzw. als Umgebungsvariablen):

```yaml
lan_ip: "192.168.x.x"     # LAN-IP des Servers (für Port 19980)
camera_pin: "1234"        # 4-stelliger Video-PIN aus der Dreame-App
```

Alternativ kann statt des Klartext-PINs auch der bereits gehashte SHA-256-Wert
über `camera_oldcode` gesetzt werden:

```bash
printf '%s' '1234' | sha256sum
```

Danach sind sofort verfügbar:

- Web-Viewer: `http://<LAN_IP>:8099/camera` (auch über HA-Ingress)
- Einzelbild: `http://<LAN_IP>:8099/api/camera/snapshot.jpg` (`?save=1` speichert unter `/data/photos/`)
- Live-MJPEG: `http://<LAN_IP>:8099/api/camera/mjpeg?fps=2`
- Lokale MP4-Aufnahme: `POST /api/camera/record/start` mit `{"offline": true}` (benötigt `ffmpeg`, im Add-on-Image enthalten)

#### Home Assistant (Generic Camera / MJPEG)

```yaml
# configuration.yaml (oder über UI -> Generic Camera / MJPEG IP Camera)
camera:
  - platform: mjpeg
    name: Dreame Kamera Offline
    still_image_url: http://<LAN_IP>:8099/api/camera/snapshot.jpg
    mjpeg_url: http://<LAN_IP>:8099/api/camera/mjpeg?fps=2
```

---

## 2. Optional: Hybrid 30-fps-Live-Video (LinkVisual + MediaMTX)

Für einen flüssigen 30-fps-H.264-Videostream nutzt der L20 Ultra Aliyun
LinkVisual. Dabei gilt:

- Der **Start-Trigger** (`/vision/customer/stream/query`, ~2 KB JSON) läuft
  über die Aliyun-IoT-API und liefert den aktuellen AES-128-CBC-`relayDecryptKey`
  (`key` + `iv`) zurück.
- Der eigentliche **Videostream** verlässt das LAN **nicht**: der ausgehende
  RTMP-Push des Roboters (TCP-Port `8000` an die LinkVisual-Relay-IP) wird per
  Router-Route + `iptables REDIRECT` lokal auf Port `8600` (`RtmpDecryptServer`)
  umgeleitet.

```
Roboter ──MQTT :19973──► dreame-local (:8099 / :8600)
   │                         │  1. lokale Freischaltung (siid 10001) + 5s Keep-Alive
   │                         │  2. Aliyun stream/query -> relayDecryptKey
   │                         │
   └─RTMP 0x04 (:8000)──► Router/iptables REDIRECT ──► :8600 RtmpDecryptServer
                                                            │ AES-128-CBC Keyframe-Decrypt
                                                            │ + RTMP 0x04 -> 0x03
                                                            ▼
                                                     MediaMTX (:1935)
                                                      ├── RTSP :8554 / :8655
                                                      ├── HLS  :8888 (mpegts)
                                                      └── fMP4 /recordings
```

### Einrichtung Modus 2 (Docker Compose + MediaMTX)

Fertige Beispiel-Dateien liegen im Ordner `docs/camera/`:

- [`docs/camera/compose.camera.yaml`](camera/compose.camera.yaml)
- [`docs/camera/mediamtx.yml`](camera/mediamtx.yml)

1. **Zugangsdaten & LinkVisual-Kanal ablegen:**
   Erstelle `/data/camera_credentials.env` (Rechte `chmod 600`, niemals in Git
   einchecken):

   ```env
   DREAME_USER=dein@konto.example
   DREAME_PASS=dein-passwort
   CAMERA_PIN=1234
   CAMERA_CHANNEL=<deine-linkvisual-iotId>
   CAMERA_AREA=4
   ```

   > **Hinweis zu DNS-Rewrites:** Wenn `eu.iot.dreame.tech` im Netzwerk auf den
   > lokalen Server umgebogen ist, muss der `dreame-local`-Container für den
   > Aliyun-Trigger entweder einen regulären Upstream-DNS nutzen oder über
   > `CAMERA_DREAME_API_BASE` die echte Cloud-API erreichen können.

2. **RTMP-Shim aktivieren:**
   Setze `camera_rtmp: true` (bzw. `CAMERA_RTMP=true` oder `MTX_HOST=mediamtx`)
   und gib Port `8600/tcp` frei.

3. **Lokale Umleitung für den Video-Push einrichten:**
   Auf dem Router eine statische Route für die LinkVisual-Relay-IP (aus dem
   `relayUrl`-Feld der `stream/query`-Antwort) auf `<SERVER_IP>` setzen und auf
   dem Docker-Host den ausgehenden Port `8000` des Roboters auf den lokalen
   RTMP-Shim (`8600`) umleiten:

   ```bash
   iptables -t nat -A PREROUTING -s <ROBOT_IP> -d <RELAY_IP> -p tcp --dport 8000 -j REDIRECT --to-ports 8600
   ```

4. **On-Demand & automatischer Offline-Fallback:**
   In `docs/camera/mediamtx.yml` ist `authMethod: http` auf
   `http://dreame-local:8099/api/camera/mtx-auth` konfiguriert. Sobald ein
   Client (Browser, HA, Frigate) RTSP oder HLS liest:
   - antwortet `mtx-auth` sofort mit `200 OK` (blockiert MediaMTX nicht),
   - startet asynchron den Hybrid-30-fps-Stream,
   - fällt bei Internetausfall automatisch auf den 100-%-Offline-Foto-Stream
     (`ffmpeg` → MediaMTX) zurück,
   - beendet die Kamera nach `CAMERA_IDLE_STOP_S` Sekunden (Standard `60 s`)
     ohne aktive Reader automatisch.

---

## 3. Frigate (`go2rtc`) & Android-Chrome-Wiedergabe

Zwei wichtige Praxis-Hinweise für den 30-fps-H.264-Stream:

1. **Frigate / Android Chrome MSE:**
   Der H.264-SPS-Header des L20 meldet `profile-level-id=641028`
   (`constraint_set3_flag=1` im High Profile) sowie `yuvj420p`. Desktop-Decoder
   tolerieren das, der Hardware-Decoder in Android Chrome bricht MSE-Streams
   damit jedoch nach wenigen Sekunden ab. In Frigate (`go2rtc`) lässt sich der
   Stream direkt sauber normalisieren:

   ```yaml
   go2rtc:
     streams:
       vacuum:
         - ffmpeg:rtsp://<SERVER_IP>:8655/vacuum#video=h264#raw=-pix_fmt#raw=yuv420p#raw=-color_range#raw=tv#raw=-r#raw=15
   ```

   Ergebnis: normkonformes `avc1.640029` / `yuv420p` / 15 fps — stabil für
   Frigate-Objekterkennung und mobile Browser.

2. **MediaMTX HLS im mobilen Browser:**
   In `mediamtx.yml` `hlsVariant: mpegts` (statt Default LL-HLS) verwenden. Der
   eingebaute Viewer (`/camera`) bevorzugt `Hls.isSupported()` vor
   `canPlayType('application/vnd.apple.mpegurl')`, damit HLS auch im mobilen
   Chrome über HTTP zuverlässig abspielt.

---

## 4. REST-API & Konfigurations-Referenz

### Endpunkte (Port `8099` / HA-Ingress)

| Methode & Pfad | Beschreibung |
|---|---|
| `GET /camera` | Integrierter Kamera-Viewer (Live HLS, Offline-MJPEG, Foto, Aufnahme, Dateiliste) |
| `GET /api/camera/status` | Aktueller Status (MediaMTX, RTMP-Shim, Keep-Alive, URLs) |
| `GET /api/camera/snapshot.jpg` | 100 % Offline-Einzelbild (`?save=1` speichert unter `/data/photos/`) |
| `GET /api/camera/mjpeg?fps=2` | 100 % Offline-MJPEG-Stream (`0.2`–`5.0` fps) |
| `POST /api/camera/start` | Startet Hybrid-30-fps-Stream (optional `{"force": true, "local_only": false}`) |
| `POST /api/camera/stop` | Stoppt Stream & Aufnahme (optional `{"if_idle": true}`) |
| `POST /api/camera/record/start` | Startet MP4-Aufnahme (`{"offline": true, "fps": 2}` oder Hybrid via MediaMTX) |
| `POST /api/camera/record/stop` | Stoppt laufende Aufnahme |
| `GET /api/camera/recordings` | Liste gespeicherter Videos & Fotos |
| `GET /api/camera/recordings/{name}` | Download einer gespeicherten MP4-Aufnahme |
| `GET /api/camera/photos/{name}` | Download eines gespeicherten Fotos |
| `POST /api/camera/mtx-auth` | MediaMTX HTTP-Auth-Hook für On-Demand-Start |

### Optionen (`config.yaml` / Umgebungsvariablen)

| Option (`options.json`) | Env-Variable | Standard | Beschreibung |
|---|---|---|---|
| `camera_pin` | `CAMERA_PIN` | `""` | 4-stelliger Video-PIN (wird intern per SHA-256 gehasht) |
| `camera_oldcode` | `CAMERA_OLDCODE` | `""` | Alternativ: fertiger SHA-256-Hash des Video-PINs |
| `camera_rtmp` | `CAMERA_RTMP` | `false` | Aktiviert den lokalen RTMP-0x04-Decrypt-Shim |
| `camera_rtmp_port` | `CAMERA_RTMP_PORT` | `8600` | Listen-Port des RTMP-Decrypt-Shims |
| `camera_channel` | `CAMERA_CHANNEL` | `""` | LinkVisual `iotId` (nur für Hybrid-Modus) |
| `camera_area` | `CAMERA_AREA` | `"4"` | LinkVisual-Region-Code (`4` = EU) |
| `mtx_host` | `MTX_HOST` | `mediamtx` | Hostname von MediaMTX |
| `mtx_api_host` | `MTX_API_HOST` | `mtx_host` | Hostname der MediaMTX-API (`:9997`) |
| `mtx_path` | `MTX_PATH` | `vacuum` | Stream-Pfadname in MediaMTX |
| `mtx_rtsp_port` | `MTX_RTSP_PORT` | `8554` | Externer RTSP-Port für Status-URLs |
| `mtx_hls_port` | `MTX_HLS_PORT` | `8888` | Externer HLS-Port für Status-URLs |
| `camera_keepalive_s` | `CAMERA_KEEPALIVE_S` | `5` | Keep-Alive-Intervall in Sekunden |
| `camera_idle_stop_s` | `CAMERA_IDLE_STOP_S` | `60` | Auto-Stopp ohne aktive Reader (`0` = aus) |
| `camera_max_duration_s` | `CAMERA_MAX_DURATION_S` | `0` | Maximale Streamdauer in Sekunden (`0` = unbegrenzt) |
| `camera_cred_file` | `CAMERA_CRED_FILE` | `/data/camera_credentials.env` | Pfad zur optionalen Zugangsdaten-Datei |

---

## English Summary

- **100 % Offline Mode (no cloud, no internet, no root):** `device.py` responds
  to `oss_upload_url` with the required `{"result": {"urlMsg": {...}}}` wrapper
  pointing to the local upload server (`:19980/upload/obstacles/<name>`).
  `camera.py` automatically decrypts AES-256-CBC obstacle/camera JPEGs
  (`key = md5(key).hexdigest()`, static IV `aebf8c52e26a4767`) and exposes
  `/camera`, `/api/camera/snapshot.jpg`, `/api/camera/mjpeg?fps=2`, and local
  offline MP4 recording (`/api/camera/record/start`). Just configure
  `camera_pin` (or `camera_oldcode`) and `lan_ip`.
- **Optional Hybrid 30 fps Mode (LinkVisual + MediaMTX):** Enable
  `camera_rtmp: true` together with MediaMTX (`docs/camera/compose.camera.yaml`
  & `docs/camera/mediamtx.yml`). `camera_hybrid.py` triggers LinkVisual via
  `/vision/customer/stream/query` to obtain the AES-128-CBC `relayDecryptKey`,
  terminates the robot's non-standard RTMP `0x04` fast-handshake locally on port
  `8600` (with router route + `iptables REDIRECT 8000 -> 8600`), decrypts
  keyframes live, and forwards clean standard RTMP `0x03` to MediaMTX with
  on-demand wake-up, automatic offline fallback, and idle auto-stop.
