"""Unit tests for local offline camera (oss_upload_url, AES-256-CBC) and RTMP decryption."""
import asyncio
import hashlib
import importlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
camera = importlib.import_module("camera")
camera_hybrid = importlib.import_module("camera_hybrid")
Device = importlib.import_module("device").Device
Web = importlib.import_module("web").Web


def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def _encrypt_obstacle_jpeg(jpg: bytes, key_str: str) -> bytes:
    key = hashlib.md5(key_str.encode("utf-8")).hexdigest().encode("ascii")
    enc = Cipher(algorithms.AES(key), modes.CBC(camera.PHOTO_AES_IV)).encryptor()
    return enc.update(_pkcs7_pad(jpg)) + enc.finalize()


def _encrypt_h264_keyframe(body: bytes, key: bytes, iv: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return b"\x17\x01\x00\x00\x00" + enc.update(_pkcs7_pad(body)) + enc.finalize()


class CameraCryptoTests(unittest.TestCase):
    def test_decrypt_obstacle_photo_roundtrip(self):
        plain = b"\xff\xd8\xff\xe0" + b"synthetic-jpeg-data" * 5 + b"\xff\xd9"
        key_str = "a1b2c3d4e5f60718"
        encrypted = _encrypt_obstacle_jpeg(plain, key_str)
        self.assertNotEqual(encrypted[:3], b"\xff\xd8\xff")
        self.assertEqual(camera.decrypt_obstacle_photo(encrypted, key_str), plain)

    def test_decrypt_obstacle_photo_passthrough_on_plain_or_wrong_key(self):
        plain = b"\xff\xd8\xff\xe0plain-jpeg\xff\xd9"
        self.assertEqual(camera.decrypt_obstacle_photo(plain, "anykey"), plain)
        encrypted = _encrypt_obstacle_jpeg(plain, "correct-key-1234")
        self.assertEqual(camera.decrypt_obstacle_photo(encrypted, "wrong-key-999999"), encrypted)
        self.assertEqual(camera.decrypt_obstacle_photo(encrypted, ""), encrypted)

    def test_resolve_verify_oldcode(self):
        expected = hashlib.sha256(b"1234").hexdigest()
        self.assertEqual(camera.resolve_verify_oldcode(pin="1234"), expected)
        self.assertEqual(camera.resolve_verify_oldcode(pin="1234", oldcode="customhash"), "customhash")
        self.assertEqual(camera.resolve_verify_oldcode(), "")

    def test_decrypt_video_payload_keyframe_and_pframe(self):
        key = b"0123456789abcdef"
        iv = b"0123456789:;<=>?"
        nal_body = b"\x00\x00\x00\x10\x65" + b"\xaa" * 24
        enc_keyframe = _encrypt_h264_keyframe(nal_body, key, iv)
        self.assertEqual(
            camera_hybrid.decrypt_video_payload(enc_keyframe, key, iv),
            b"\x17\x01\x00\x00\x00" + nal_body,
        )
        # P-frames (0x27) are already plaintext and must pass through unchanged
        pframe = b"\x27\x01\x00\x00\x00" + b"\xbb" * 32
        self.assertEqual(camera_hybrid.decrypt_video_payload(pframe, key, iv), pframe)
        # Missing key leaves payload unchanged
        self.assertEqual(camera_hybrid.decrypt_video_payload(enc_keyframe, b"", iv), enc_keyframe)


class CameraDeviceAndWebTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.published: list[tuple[str, dict]] = []

        async def _pub(topic: str, payload: str) -> int:
            self.published.append((topic, json.loads(payload)))
            return 1

        self.dev = Device(
            "SYNTHETIC_DID",
            "SYNTHETIC_UID",
            "dreame.vacuum.r2253c",
            "eu",
            _pub,
            upload_base="http://127.0.0.1:19980",
            data_dir=self.root,
        )
        self.dev.online = True
        self.web = Web(
            self.dev,
            data_dir=self.root,
            opts={"camera_pin": "1234", "lan_ip": "127.0.0.1", "camera_rtmp": False},
        )

    async def test_oss_upload_url_wraps_in_url_msg_and_stores_key(self):
        query = json.dumps(
            {
                "id": 77,
                "data": {
                    "method": "oss_upload_url",
                    "params": {"filename": "/data/record/snap_01.jpg", "key": "0123456789abcdef"},
                },
            }
        ).encode()
        await self.dev._handle_query(query)
        self.assertEqual(len(self.published), 1)
        topic, body = self.published[0]
        self.assertEqual(topic, self.dev.result_topic)
        self.assertEqual(body["id"], 77)
        url_msg = body["result"]["urlMsg"]
        self.assertTrue(url_msg["ok"])
        self.assertEqual(url_msg["method"], "PUT")
        self.assertIn("/upload/obstacles/snap_01.jpg?", url_msg["url"])
        self.assertEqual(url_msg["pwd"], "0123456789abcdef")
        self.assertEqual(self.dev.photo_keys.get("snap_01.jpg"), "0123456789abcdef")

    async def test_handle_obstacle_upload_decrypts_notifies_and_prunes(self):
        obs_dir = self.root / "uploads" / "obstacles"
        obs_dir.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            p = obs_dir / f"old_{i:02d}.jpg"
            p.write_bytes(b"\xff\xd8\xffold")

        plain = b"\xff\xd8\xff\xe0fresh-photo\xff\xd9"
        self.dev.photo_keys["latest.jpg"] = "deadbeef12345678"
        target = obs_dir / "latest.jpg"
        target.write_bytes(_encrypt_obstacle_jpeg(plain, "deadbeef12345678"))

        fut: asyncio.Future[tuple[str, bytes]] = asyncio.get_running_loop().create_future()
        self.dev.photo_waiters.append(fut)

        size = camera.handle_obstacle_upload(self.dev, target, "obstacles/latest.jpg", max_keep=3)
        self.assertEqual(size, len(plain))
        self.assertEqual(target.read_bytes(), plain)
        self.assertTrue(fut.done())
        self.assertEqual(fut.result(), ("latest.jpg", plain))
        self.assertEqual(len(list(obs_dir.glob("*.jpg"))), 3)

    async def test_camera_routes_and_offline_snapshot(self):
        plain = b"\xff\xd8\xff\xe0live-snap\xff\xd9"
        calls: list[tuple[int, int, list]] = []

        async def fake_raw_action(siid: int, aiid: int, in_params=None):
            calls.append((siid, aiid, in_params or []))
            if siid == camera.SIID and aiid == camera.AIID_STREAM_VIDEO:
                for p in in_params or []:
                    if p.get("piid") == camera.PIID_TAKE_PHOTO:
                        # Simulate local robot HTTP PUT arriving shortly after TAKE_PHOTO
                        for fut in list(self.dev.photo_waiters):
                            if not fut.done():
                                fut.set_result(("snap_live.jpg", plain))
                        self.dev.photo_waiters.clear()
            return {"code": 0}

        self.dev.raw_action = fake_raw_action

        async with TestClient(TestServer(self.web.app)) as client:
            # Viewer HTML
            r_page = await client.get("/camera")
            self.assertEqual(r_page.status, 200)
            self.assertIn("Offline-Stream", await r_page.text())

            # Status
            r_status = await client.get("/api/camera/status")
            self.assertEqual(r_status.status, 200)
            st = await r_status.json()
            self.assertTrue(st["ok"])
            self.assertTrue(st["configured"])
            self.assertFalse(st["rtmp_enabled"])
            self.assertTrue(st["mediamtx"]["disabled"])

            # Offline snapshot with ?save=1
            r_snap = await client.get("/api/camera/snapshot.jpg?save=1")
            self.assertEqual(r_snap.status, 200)
            self.assertEqual(r_snap.content_type, "image/jpeg")
            self.assertEqual(await r_snap.read(), plain)
            self.assertEqual(len(calls), 3)  # session + verify + take_photo

            # Saved photo listed and downloadable
            r_list = await client.get("/api/camera/recordings")
            listed = await r_list.json()
            self.assertEqual(len(listed["photos"]), 1)
            self.assertEqual(listed["photos"][0]["name"], "snap_live.jpg")

            r_photo = await client.get("/api/camera/photos/snap_live.jpg")
            self.assertEqual(r_photo.status, 200)
            self.assertEqual(await r_photo.read(), plain)

            # Path traversal is rejected
            r_trav = await client.get("/api/camera/photos/..%2Fsecret.txt")
            self.assertEqual(r_trav.status, 404)
            r_trav2 = await client.get("/api/camera/recordings/..%2Fsecret.txt")
            self.assertEqual(r_trav2.status, 404)

            # MediaMTX auth hook always returns 200 OK
            r_auth = await client.post("/api/camera/mtx-auth", json={"action": "publish", "path": "vacuum"})
            self.assertEqual(r_auth.status, 200)


if __name__ == "__main__":
    unittest.main()
