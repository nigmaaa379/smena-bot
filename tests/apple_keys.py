"""Тестовый RSA-ключ (2048 бит) для проверки подписи токенов Apple. Только для тестов."""
import base64
import hashlib
import json

from smena_bot.services.apple import SHA256_PREFIX

N = int(
    "b56cde359cef2d7d3b8fe984ce65500383681bc58277f63ae91d6b8dcd2fd936d1b980779d802f11a11dcfedf124a72d"
    "de877fab1ebc8a0be71e3102527a91500f56d66c657383ec179aafd5590a792ab75477dfaf4778380c4985889443be29"
    "436ec7d1a100b5147c18a3a641d5e1c646c7aa2223339e746c05e6c9d395e3a03b1c5683171935b0f9a4f932bb8ca5e9"
    "e033a5380763130cbb0581792201b0acf6923ed47f62bd8a08a498824473deab8cd692f4a5667b46d8f041f0ea4dfb07"
    "bb0650d6e6437feb4472b3950e5e0a7fed079a5a16f4a20f1357c7dda316456039da855eba73a8a47b823e1368aedc79"
    "5dd3380d2c675840e7adb1c45387f871", 16)
D = int(
    "31284bc2806b2e0ad3560312964f4d317bd6d19a353d0687f51ca0efcdbb9142114164ab04649f06f528d16b74a8ac6e"
    "4e9aad8a52cc5dd08126e510995881d70cd0f2a31c3a031cb7fde9cc07a6ec286ed42c46d22f589b97235f531fc3db2f"
    "edb2d936d64662ca2775baf7140f926fd998700e1fe0f4a631941d1c6d2ac7d49b0aedb9340225cab9e05d232ffd4e6d"
    "fef80eddd3757bc1dabb1b5d6b9131d2ca3cac6e928953afdda95fc226ade525d147d8f091f6bd5a07bbbd97451f97ac"
    "f57b2c2aa844c67244416c2e0bb9412a48bcc95540ba081ff3ad971fe069ebff10ed1d09d4f3a51c5156adaf447e1fab"
    "a5b211e407b12d50c8594615858a1f9", 16)
E = 65537
KID = "test-kid"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwks(kid: str = KID) -> list[dict]:
    return [{"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig",
             "n": _b64(N.to_bytes(256, "big")), "e": _b64(E.to_bytes(3, "big"))}]


def sign(claims: dict, kid: str = KID) -> str:
    head = _b64(json.dumps({"alg": "RS256", "kid": kid}).encode())
    body = _b64(json.dumps(claims).encode())
    digest_info = SHA256_PREFIX + hashlib.sha256(f"{head}.{body}".encode()).digest()
    block = b"\x00\x01" + b"\xff" * (256 - len(digest_info) - 3) + b"\x00" + digest_info
    signature = pow(int.from_bytes(block, "big"), D, N).to_bytes(256, "big")
    return f"{head}.{body}.{_b64(signature)}"
