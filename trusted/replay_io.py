"""Seal a private replay with OpenSSL CMS. Never write an unencrypted staging file."""

import json
import os
import subprocess
from pathlib import Path

CERTIFICATE = Path(__file__).with_name("replay-public.pem")
SIZE = 4 * 1024 * 1024


def openssl(*args, data=b""):
    return subprocess.run(
        ["/usr/bin/openssl", *args], input=data, capture_output=True,
        env={"PATH": "/usr/bin:/bin"}, check=True, timeout=30,
    ).stdout


def seal(bundle, output, certificate=CERTIFICATE):
    openssl("x509", "-in", certificate, "-noout", "-checkend", "86400")
    payload = json.dumps(bundle, separators=(",", ":"), allow_nan=False).encode()
    if len(payload) > SIZE:
        raise ValueError("Replay too large")
    encrypted = openssl(
        "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
        "-recip", certificate, "-keyopt", "rsa_padding_mode:oaep",
        "-keyopt", "rsa_oaep_md:sha256", data=payload.ljust(SIZE),
    )
    if len(encrypted) <= SIZE:
        raise ValueError("Incomplete encryption")
    with output.open("xb") as stream:
        stream.write(encrypted)


def unseal(archive, private_key):
    if os.environ.get("CI"):
        raise PermissionError("Local analysis only")
    if private_key.stat().st_mode & 0o077:
        raise PermissionError("Private key must be owner-only")
    if not SIZE < archive.stat().st_size <= SIZE + 8192:
        raise ValueError("Unexpected archive size")
    payload = openssl("cms", "-decrypt", "-binary", "-inform", "DER",
                      "-inkey", private_key, data=archive.read_bytes())
    if len(payload) != SIZE:
        raise ValueError("Invalid payload size")
    return json.loads(payload)
