"""Hybrid LinkVisual Camera Bridge for Dreame robots (e.g. L20 Ultra).

- AliyunStreamTrigger: authenticates via Dreame -> Aliyun OpenAccount -> IoT API
  and calls /vision/customer/stream/query (v2.2.0) to trigger LinkVisual push
  streaming and obtain the AES-128-CBC relayDecryptKey (key + iv).
- RtmpDecryptServer: terminates the robot's non-standard RTMP 0x04 fast-handshake
  on port 8600, replies with LinkVisual's expected Connect/Publish/ServerInfo/
  ForceIFrame + Ping.Response messages, decrypts AES-128-CBC H.264 keyframes
  (0x17, offset +5, PKCS#7), and forwards a clean standard RTMP 0x03 stream to
  MediaMTX (/<stream_path>).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.utils import formatdate
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = logging.getLogger("camera.hybrid")

# Public Dreame / Aliyun LinkVisual mobile client constants
DREAME_UA = "Dreame_Smarthome/1.5.59"
DREAME_BASIC_AUTH = "Basic ZHJlYW1lX2FwcHYxOkFQXmR2QHpAU1FZVnhOODg="
DREAME_PWD_SALT = "RAylYC%fmSKp7%Tq"
DREAME_RLC_KEY = b"EETjszu*XI5znHsI"

ALI_APP_KEY = "33954864"
ALI_APP_SECRET = "53c21586cc0db3940664ec4feae6b17b"

HS = 1536

# Static default LinkVisual IV ("0123456789:;<=>?"); key comes dynamically from
# AliyunStreamTrigger.trigger_stream() or optionally LV_KEY_B64.
DEFAULT_KEY_B64 = os.environ.get("LV_KEY_B64", "")
DEFAULT_IV_B64 = os.environ.get("LV_IV_B64", "MDEyMzQ1Njc4OTo7PD0+Pw==")

# LinkVisual RTMP server response sequence:
# Connect.Success + Publish.Start + ServerInfo + ForceIFrame.Start
ALIYUN_C2R = bytes.fromhex(
    "0300000000018f14000000000200075f726573756c74003ff000000000000003"
    "0006666d7356657202000d464d532f332c352c332c383838000c636170616269"
    "6c697469657300405fc0000000000000046d6f6465003ff00000000000000000"
    "090300056c6576656c0200067374617475730004636f646502001d4e6574436f"
    "6e6e656374696f6e2e436f6e6e6563742e53756363657373000b646573637269"
    "7074696f6e020014436f6e6e656374696f6e20737563636565646564000e6f62"
    "6a656374456e636f64696e670000000000000000000004646174610800000000"
    "00037369670200154c494e4b20564953494f4e2053545245414d494e47000673"
    "657276657202001b4c494e4b20564953494f4e2053545245414d494e472f312e"
    "302e30000776657273696f6e020005312e302e3000077072696d617279020020"
    "4c494e4b20564953494f4e2053545245414d494e472f312e3072656c65617365"
    "00097365727665725f697002000c32362e33322e34352e313030000370696400"
    "40f97df000000000000269640041ccbaa25b0000000000090000090500000000"
    "008814010000000200086f6e537461747573000000000000000000050300056c"
    "6576656c0200067374617475730004636f64650200174e657453747265616d2e"
    "5075626c6973682e5374617274000b6465736372697074696f6e02001a537461"
    "72746564207075626c697368696e672073747265616d2e0008636c69656e7469"
    "6402000841534149436973730000090500000000006f14010000000200086f6e"
    "537461747573000000000000000000050300056c6576656c0200067374617475"
    "730004636f64650200144e657453747265616d2e536572766572496e666f000b"
    "6465736372697074696f6e0200197b22726567696f6e223a2265752d63656e74"
    "72616c2d31227d0000090500000000006c14010000000200086f6e5374617475"
    "73000000000000000000050300056c6576656c0200067374617475730004636f"
    "646502001b4e657453747265616d2e466f726365494672616d652e5374617274"
    "000b6465736372697074696f6e02000f4d616b65206b6579206672616d652e00"
    "0009"
)

PING_RESPONSE = bytes.fromhex(
    "0500000000006614010000000200086f6e53746174757300000000000000000005"
    "0300056c6576656c0200067374617475730004636f64650200174e657453747265"
    "616d2e50696e672e526573706f6e7365000b6465736372697074696f6e02000d70"
    "696e6720726573706f6e7365000009"
)


def _dreame_rlc(region: str = "eu", country: str = "DE") -> str:
    lang = country.lower()
    raw = f"{region}|{lang}|{country.upper()}".encode("utf-8")
    return AESGCM(DREAME_RLC_KEY).encrypt(DREAME_RLC_KEY, raw, None).hex().upper() + "-1"


class AliyunStreamTrigger:
    """Authenticates with Dreame + Aliyun IoT and triggers LinkVisual push stream."""

    def __init__(
        self,
        cred_file: str = "/data/camera_credentials.env",
        user: str = "",
        password: str = "",
        region: str = "eu",
        country: str = "DE",
        dreame_api_base: str = "",
    ) -> None:
        self.cred_file = cred_file
        self._user_opt = user.strip()
        self._pass_opt = password.strip()
        self.region = (region or "eu").strip().lower()
        self.country = (country or "DE").strip().upper()
        self.dreame_api_base = (
            dreame_api_base.strip().rstrip("/")
            or os.environ.get("CAMERA_DREAME_API_BASE", "").strip().rstrip("/")
            or f"https://{self.region}.iot.dreame.tech:13267"
        )
        self._lock = threading.Lock()
        self._api_host = "eu-central-1.api-iot.aliyuncs.com"
        self._iot_token: str | None = None
        self._token_expires = 0.0
        self._ssl_ctx = ssl.create_default_context()

    def _load_creds(self) -> tuple[str, str]:
        user = self._user_opt or os.environ.get("CAMERA_DREAME_USER", "").strip()
        pwd = self._pass_opt or os.environ.get("CAMERA_DREAME_PASS", "").strip()
        if user and pwd:
            return user, pwd
        if self.cred_file and os.path.exists(self.cred_file):
            env: dict[str, str] = {}
            with open(self.cred_file, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env[k.strip()] = v.strip().strip('"').strip("'")
            user = user or env.get("DREAME_USER", "")
            pwd = pwd or env.get("DREAME_PASS", "")
        if not user or not pwd:
            raise RuntimeError(
                f"Dreame credentials missing (set CAMERA_DREAME_USER/PASS or {self.cred_file})"
            )
        return user, pwd

    def _cloudapi_post(
        self,
        host: str,
        path: str,
        body_bytes: bytes | None = None,
        form_params: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
        content_type: str = "application/octet-stream; charset=utf-8",
        accept: str = "application/json; charset=utf-8",
    ) -> tuple[int, str]:
        now_ms = str(int(time.time() * 1000))
        date_hdr = formatdate(timeval=None, localtime=False, usegmt=True)
        nonce = str(uuid.uuid4())
        headers = {
            "Accept": accept,
            "Content-Type": content_type,
            "Date": date_hdr,
            "Host": host,
            "User-Agent": "ALIYUN-ANDROID-DEMO",
            "X-Ca-Key": ALI_APP_KEY,
            "X-Ca-Nonce": nonce,
            "X-Ca-Signature-Method": "HmacSHA1",
            "X-Ca-Timestamp": now_ms,
            "X-Ca-Version": "1",
        }
        md5_b64 = ""
        if body_bytes:
            md5_b64 = base64.b64encode(hashlib.md5(body_bytes).digest()).decode()
            headers["Content-MD5"] = md5_b64
        ca_keys = sorted(k for k in headers if k.startswith("X-Ca-"))
        headers["X-Ca-Signature-Headers"] = ",".join(ca_keys)
        ca_header_str = "".join(f"{k}:{headers[k]}\n" for k in ca_keys)
        res_params: dict[str, str] = {}
        if query_params:
            res_params.update(query_params)
        if form_params:
            res_params.update(form_params)
        resource = path
        if res_params:
            qs = "&".join(f"{k}={res_params[k]}" if res_params[k] != "" else k for k in sorted(res_params))
            resource += "?" + qs
        str_to_sign = f"POST\n{accept}\n{md5_b64}\n{content_type}\n{date_hdr}\n{ca_header_str}{resource}"
        sig = base64.b64encode(
            hmac.new(ALI_APP_SECRET.encode(), str_to_sign.encode(), hashlib.sha1).digest()
        ).decode()
        headers["X-Ca-Signature"] = sig
        url = f"https://{host}{path}"
        if query_params:
            url += "?" + urllib.parse.urlencode(query_params)
        data = (
            body_bytes
            if body_bytes is not None
            else (urllib.parse.urlencode(form_params).encode() if form_params else b"")
        )
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, context=self._ssl_ctx, timeout=12) as resp:  # noqa: S310
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    def _iot_call(
        self, host: str, path: str, api_ver: str, params: dict[str, Any], iot_token: str | None = None
    ) -> dict[str, Any]:
        req_id = str(uuid.uuid4())
        req_obj: dict[str, Any] = {"apiVer": api_ver}
        if iot_token:
            req_obj["iotToken"] = iot_token
        payload = json.dumps(
            {"id": req_id, "version": "1.0", "request": req_obj, "params": params}
        ).encode()
        st, txt = self._cloudapi_post(
            host, path, body_bytes=payload, query_params={"x-ca-request-id": req_id}
        )
        if st != 200:
            raise RuntimeError(f"Aliyun IoT {path} HTTP {st}: {txt[:200]}")
        return json.loads(txt)

    def _authenticate(self) -> None:
        user, pwd = self._load_creds()
        rlc = _dreame_rlc(self.region, self.country)
        pw_hash = hashlib.md5((pwd + DREAME_PWD_SALT).encode()).hexdigest()
        req = urllib.request.Request(
            f"{self.dreame_api_base}/dreame-auth/oauth/token",
            data=urllib.parse.urlencode(
                {
                    "platform": "IOS",
                    "scope": "all",
                    "grant_type": "password",
                    "username": user,
                    "password": pw_hash,
                    "type": "account",
                }
            ).encode(),
            headers={
                "User-Agent": DREAME_UA,
                "Authorization": DREAME_BASIC_AUTH,
                "Content-Type": "application/x-www-form-urlencoded",
                "Tenant-Id": "000000",
                "Dreame-RLC": rlc,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, context=self._ssl_ctx, timeout=12) as resp:  # noqa: S310
            at = json.loads(resp.read().decode())["access_token"]

        req2 = urllib.request.Request(
            f"{self.dreame_api_base}/dreame-smarthome/aliIot/getAuthCodeV3",
            data=b"{}",
            headers={
                "User-Agent": DREAME_UA,
                "Authorization": DREAME_BASIC_AUTH,
                "Dreame-Auth": at,
                "Content-Type": "application/json",
                "Tenant-Id": "000000",
                "Dreame-RLC": rlc,
            },
            method="POST",
        )
        with urllib.request.urlopen(req2, context=self._ssl_ctx, timeout=12) as resp:  # noqa: S310
            auth_code = json.loads(resp.read().decode())["data"]

        reg = self._iot_call(
            "cn-shanghai.api-iot.aliyuncs.com",
            "/living/account/region/get",
            "1.0.2",
            {"type": "THIRD_AUTHCODE", "countryCode": self.country, "authCode": auth_code},
        )
        reg_data = reg.get("data") or {}
        oa_host = reg_data.get("oaApiGatewayEndpoint", "living-account.eu-central-1.aliyuncs.com")
        self._api_host = reg_data.get("apiGatewayEndpoint", "eu-central-1.api-iot.aliyuncs.com")

        oa_req = json.dumps(
            {
                "oauthPlateform": 23,
                "oauthAppKey": ALI_APP_KEY,
                "authCode": auth_code,
                "country": self.country,
            }
        )
        st, txt = self._cloudapi_post(
            oa_host,
            "/api/prd/loginbyoauth.json",
            form_params={"loginByOauthRequest": oa_req},
            content_type="application/x-www-form-urlencoded; charset=UTF-8",
            accept="application/json; charset=utf-8",
        )
        if st != 200:
            raise RuntimeError(f"Aliyun loginbyoauth HTTP {st}: {txt[:200]}")
        sid = json.loads(txt)["data"]["data"]["loginSuccessResult"]["sid"]

        sess = self._iot_call(
            self._api_host,
            "/account/createSessionByAuthCode",
            "1.0.4",
            {"request": {"authCode": sid, "appKey": ALI_APP_KEY, "accountType": "OA_SESSION"}},
        )
        sdata = sess.get("data") or {}
        token = sdata.get("iotToken")
        if not token:
            raise RuntimeError(f"createSessionByAuthCode failed: {sess}")
        self._iot_token = token
        ttl = int(sdata.get("iotTokenExpire") or 72000)
        self._token_expires = time.time() + min(ttl - 600, 43200)
        log.info("Aliyun LinkVisual session authenticated (host=%s)", self._api_host)

    def trigger_stream(self, iot_id: str) -> dict[str, Any]:
        if not iot_id:
            raise RuntimeError("camera_channel (LinkVisual iotId) is empty")
        with self._lock:
            for attempt in range(2):
                if not self._iot_token or time.time() >= self._token_expires:
                    self._authenticate()
                qres = self._iot_call(
                    self._api_host,
                    "/vision/customer/stream/query",
                    "2.2.0",
                    {
                        "iotId": iot_id,
                        "streamType": 0,
                        "relayEncrypted": True,
                        "relayEncryptType": 1,
                        "needDomainName": False,
                        "enablePrePlay": False,
                        "enableWebSocket": False,
                        "enablePortPredict": False,
                        "clientType": "Android",
                    },
                    iot_token=self._iot_token,
                )
                if qres.get("code") == 200:
                    data = qres.get("data") or {}
                    dk = data.get("relayDecryptKey") or {}
                    key_b64 = dk.get("key")
                    iv_b64 = dk.get("iv")
                    return {
                        "relayUrl": data.get("relayUrl"),
                        "key": base64.b64decode(key_b64) if key_b64 else None,
                        "iv": base64.b64decode(iv_b64) if iv_b64 else None,
                    }
                if attempt == 0 and qres.get("code") in (401, 460, 29003):
                    log.warning("Aliyun token rejected (%s), re-authenticating...", qres.get("code"))
                    self._iot_token = None
                    continue
                raise RuntimeError(f"Aliyun stream/query error: {qres}")
        raise RuntimeError("Aliyun stream/query failed")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("peer closed")
        buf.extend(chunk)
    return bytes(buf)


def _mk_s1() -> bytes:
    return b"\x00" * 8 + os.urandom(HS - 8)


def _amf0_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return b"\x02" + struct.pack(">H", len(b)) + b


def _amf0_num(v: float) -> bytes:
    return b"\x00" + struct.pack(">d", v)


def _build_connect_cmd(app_name: str, tc_url: str) -> bytes:
    props = [
        ("app", _amf0_str(app_name)),
        ("type", _amf0_str("nonprivate")),
        ("flashVer", _amf0_str("LNX 9,0,124,2")),
        ("tcUrl", _amf0_str(tc_url)),
    ]
    obj = b"\x03"
    for k, v in props:
        kb = k.encode("utf-8")
        obj += struct.pack(">H", len(kb)) + kb + v
    obj += b"\x00\x00\x09"
    return _amf0_str("connect") + _amf0_num(1.0) + obj


def _build_publish_cmd(stream_key: str) -> bytes:
    return _amf0_str("publish") + _amf0_num(0.0) + b"\x05" + _amf0_str(stream_key) + _amf0_str("live")


def _encode_rtmp_message(
    csid: int, ts: int, mtype: int, msid: int, payload: bytes, chunk_size: int = 65536
) -> bytes:
    out = bytearray()
    ext = ts >= 0xFFFFFF
    ts_hdr = 0xFFFFFF if ext else ts
    out.append(csid & 0x3F)
    out.extend(ts_hdr.to_bytes(3, "big"))
    out.extend(len(payload).to_bytes(3, "big"))
    out.append(mtype)
    out.extend(msid.to_bytes(4, "little"))
    if ext:
        out.extend(ts.to_bytes(4, "big"))
    pos = 0
    while pos < len(payload):
        if pos > 0:
            out.append(0xC0 | (csid & 0x3F))
            if ext:
                out.extend(ts.to_bytes(4, "big"))
        take = min(chunk_size, len(payload) - pos)
        out.extend(payload[pos : pos + take])
        pos += take
    return bytes(out)


def decrypt_video_payload(payload: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt AES-128-CBC + PKCS#7 encrypted LinkVisual H.264 keyframes (0x17, offset +5)."""
    if not key or len(key) != 16 or not iv or len(iv) != 16:
        return payload
    if len(payload) > 5 and payload[0] == 0x17:
        enc = payload[5:]
        if len(enc) >= 16 and len(enc) % 16 == 0:
            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            pt = dec.update(enc) + dec.finalize()
            pad = pt[-1]
            if 1 <= pad <= 16 and pt[-pad:] == bytes([pad]) * pad:
                return payload[:5] + pt[:-pad]
    return payload


class RtmpDecryptServer:
    """Background RTMP 0x04 -> 0x03 AES-128-CBC decrypting shim -> MediaMTX."""

    def __init__(
        self,
        listen_port: int = 8600,
        mtx_host: str = "mediamtx",
        mtx_port: int = 1935,
        stream_path: str = "vacuum",
    ) -> None:
        self.listen_port = listen_port
        self.mtx_host = mtx_host
        self.mtx_port = mtx_port
        self.stream_path = stream_path
        self._lock = threading.Lock()
        self._key = base64.b64decode(DEFAULT_KEY_B64) if DEFAULT_KEY_B64 else b""
        self._iv = base64.b64decode(DEFAULT_IV_B64) if DEFAULT_IV_B64 else b""
        self._active_socks: set[socket.socket] = set()
        self._connected = False
        self._frames = 0
        self._keyframes = 0
        self._started_at = 0.0
        self._thread: threading.Thread | None = None
        self._srv: socket.socket | None = None
        self._stop_ev = threading.Event()

    def set_key(self, key: bytes | None, iv: bytes | None) -> None:
        with self._lock:
            if key and len(key) == 16:
                self._key = key
            if iv and len(iv) == 16:
                self._iv = iv

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self._thread and self._thread.is_alive()),
                "connected": self._connected,
                "frames": self._frames,
                "keyframes": self._keyframes,
                "uptime_s": round(time.time() - self._started_at, 1) if self._connected and self._started_at else 0.0,
            }

    def close_active(self) -> None:
        with self._lock:
            socks = list(self._active_socks)
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._serve, name="rtmp-decrypt-shim", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self.close_active()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None

    def _serve(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("0.0.0.0", self.listen_port))
            srv.listen(8)
        except OSError as exc:
            log.warning("RTMP decrypt shim failed to bind :%d: %s", self.listen_port, exc)
            srv.close()
            return
        self._srv = srv
        log.info(
            "RTMP decrypt shim listening on 0.0.0.0:%d -> %s:%d/%s",
            self.listen_port,
            self.mtx_host,
            self.mtx_port,
            self.stream_path,
        )
        while not self._stop_ev.is_set():
            try:
                conn, addr = srv.accept()
            except OSError as exc:
                if self._stop_ev.is_set():
                    break
                log.warning("RTMP shim accept error: %s", exc)
                time.sleep(1)
                continue
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()

    def _handle(self, c: socket.socket, addr: tuple[str, int]) -> None:
        log.info("RTMP robot connected from %s:%d", addr[0], addr[1])
        try:
            u = socket.create_connection((self.mtx_host, self.mtx_port), timeout=10)
            u.settimeout(None)
        except OSError as exc:
            log.warning("MediaMTX connect failed (%s:%d): %s", self.mtx_host, self.mtx_port, exc)
            c.close()
            return

        with self._lock:
            self._active_socks.add(c)
            self._active_socks.add(u)
            self._connected = True
            self._frames = 0
            self._keyframes = 0
            self._started_at = time.time()

        c_lock = threading.Lock()
        try:
            c0 = _recv_exact(c, 1)
            _recv_exact(c, HS)
            with c_lock:
                c.sendall(c0 + _mk_s1())

            u.sendall(b"\x03" + _mk_s1())
            _recv_exact(u, 1)
            s1_mtx = _recv_exact(u, HS)
            _recv_exact(u, HS)
            u.sendall(s1_mtx)

            out_cs = 65536
            u.sendall(_encode_rtmp_message(2, 0, 1, 0, out_cs.to_bytes(4, "big"), out_cs))

            def m2r() -> None:
                injected = False
                seen = b""
                try:
                    while True:
                        d = u.recv(65536)
                        if not d:
                            break
                        if not injected:
                            seen += d
                            if b"Publish.Start" in seen:
                                with c_lock:
                                    c.sendall(ALIYUN_C2R)
                                injected = True
                                seen = b""
                                log.info("RTMP Publish.Start -> LinkVisual c2r + ForceIFrame sent")
                except OSError:
                    pass
                for s in (c, u):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

            threading.Thread(target=m2r, daemon=True).start()

            in_cs = 65536
            cs_state: dict[int, dict[str, Any]] = {}
            ts_base: int | None = None

            while True:
                b0 = _recv_exact(c, 1)[0]
                fmt = (b0 >> 6) & 3
                csid = b0 & 0x3F
                if csid == 0:
                    csid = 64 + _recv_exact(c, 1)[0]
                elif csid == 1:
                    ext_id = _recv_exact(c, 2)
                    csid = 64 + ext_id[0] + 256 * ext_id[1]
                st = cs_state.setdefault(
                    csid,
                    {"ts": 0, "td": 0, "mlen": 0, "mt": 0, "msid": 0, "buf": bytearray(), "ext": False},
                )
                if fmt == 0:
                    hdr = _recv_exact(c, 11)
                    ts = int.from_bytes(hdr[0:3], "big")
                    st["mlen"] = int.from_bytes(hdr[3:6], "big")
                    st["mt"] = hdr[6]
                    st["msid"] = int.from_bytes(hdr[7:11], "little")
                    st["ext"] = ts == 0xFFFFFF
                    if st["ext"]:
                        ts = int.from_bytes(_recv_exact(c, 4), "big")
                    st["ts"] = ts
                    st["td"] = 0
                elif fmt == 1:
                    hdr = _recv_exact(c, 7)
                    td = int.from_bytes(hdr[0:3], "big")
                    st["mlen"] = int.from_bytes(hdr[3:6], "big")
                    st["mt"] = hdr[6]
                    st["ext"] = td == 0xFFFFFF
                    if st["ext"]:
                        td = int.from_bytes(_recv_exact(c, 4), "big")
                    st["td"] = td
                    st["ts"] += td
                elif fmt == 2:
                    hdr = _recv_exact(c, 3)
                    td = int.from_bytes(hdr[0:3], "big")
                    st["ext"] = td == 0xFFFFFF
                    if st["ext"]:
                        td = int.from_bytes(_recv_exact(c, 4), "big")
                    st["td"] = td
                    st["ts"] += td
                elif fmt == 3:
                    if len(st["buf"]) == 0:
                        if st["ext"]:
                            td = int.from_bytes(_recv_exact(c, 4), "big")
                            st["ts"] += td
                        else:
                            st["ts"] += st["td"]

                take = min(st["mlen"] - len(st["buf"]), in_cs)
                if take > 0:
                    st["buf"].extend(_recv_exact(c, take))
                if len(st["buf"]) < st["mlen"]:
                    continue

                pl = bytes(st["buf"])
                st["buf"].clear()
                mt = st["mt"]
                ts = st["ts"]
                msid = st["msid"]

                if mt == 1 and len(pl) == 4:
                    in_cs = int.from_bytes(pl, "big")
                    continue
                if mt == 20:
                    if pl.startswith(b"\x02\x00\x07connect"):
                        pl = _build_connect_cmd(
                            self.stream_path, f"rtmp://{self.mtx_host}:{self.mtx_port}/{self.stream_path}"
                        )
                    elif pl.startswith(b"\x02\x00\x07publish"):
                        pl = _build_publish_cmd("")
                    elif b"NetStream.Ping.Start" in pl:
                        with c_lock:
                            c.sendall(PING_RESPONSE)
                        continue
                elif mt == 9:
                    if ts_base is None:
                        ts_base = ts
                    ts_rel = max(0, ts - ts_base)
                    with self._lock:
                        key, iv = self._key, self._iv
                    is_key = bool(pl and pl[0] == 0x17)
                    if is_key:
                        pl = decrypt_video_payload(pl, key, iv)
                    with self._lock:
                        self._frames += 1
                        if is_key:
                            self._keyframes += 1
                    u.sendall(_encode_rtmp_message(csid, ts_rel, mt, msid, pl, out_cs))
                    continue

                u.sendall(_encode_rtmp_message(csid, ts, mt, msid, pl, out_cs))
        except (EOFError, OSError) as exc:
            log.info("RTMP robot session ended (%s)", exc)
        finally:
            with self._lock:
                self._active_socks.discard(c)
                self._active_socks.discard(u)
                if not self._active_socks:
                    self._connected = False
            for s in (c, u):
                try:
                    s.close()
                except OSError:
                    pass
