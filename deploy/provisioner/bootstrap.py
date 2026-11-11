#!/usr/bin/env python3
"""Stage 1 of a gpu-inference-provisioner deployment (bootstrap.yaml).

Brings everything the main stack (docker-compose.yaml) needs from NFS onto the
machine, then reports readiness and exits:

1. Copies the deployment's .env and serve_vllm.sh from the deployment directory
   on NFS into the project directory, where Compose of the main stack reads
   .env on its own and vLLM mounts serve_vllm.sh from.
2. Loads the images named in PRELOAD_IMAGES of that .env from archives in the
   image directory on NFS, skipping images the machine already has.
3. Answers 200 on http://127.0.0.1:<BOOTSTRAP_PORT>/ready for BOOTSTRAP_SERVE_SEC
   seconds, long enough for the provisioner's readiness probe, and exits 0.

It exits so that the next provisioner run repeats the copy: `up -d` starts a
stopped container again but leaves a running one alone. On any failure it exits
1 without ever answering, so the provisioner marks this stage failed and skips
the main stack.

Only the standard library and the docker CLI are used: it runs in the
provisioner's own image, which has both.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DEPLOY_DIR = Path(os.environ.get("BOOTSTRAP_DEPLOY_DIR", "/deploy"))
PROJECT_DIR = Path(os.environ.get("BOOTSTRAP_PROJECT_DIR", "/project"))
IMAGES_DIR = Path(os.environ.get("BOOTSTRAP_IMAGES_DIR", "/images"))
PORT = int(os.environ.get("BOOTSTRAP_PORT", "9898"))
SERVE_SEC = float(os.environ.get("BOOTSTRAP_SERVE_SEC", "300"))
PROGRESS_INTERVAL_SEC = 15.0
CHUNK_BYTES = 8 * 1024 * 1024

# File in the deployment directory -> mode of its copy in the project directory.
DEPLOYMENT_FILES = {".env": 0o600, "serve_vllm.sh": 0o755}


class BootstrapError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"bootstrap: {message}", flush=True)


def copy_deployment_files() -> None:
    """Copy each deployment file atomically: a half-written .env is never seen.

    All files are checked first, so a deployment directory missing one of them
    leaves the previous copies untouched rather than half replaced.
    """

    missing = [name for name in DEPLOYMENT_FILES if not (DEPLOY_DIR / name).is_file()]

    if missing:
        raise BootstrapError(
            f"missing in the deployment directory {DEPLOY_DIR}: {', '.join(missing)}"
        )

    for name, mode in DEPLOYMENT_FILES.items():
        source = DEPLOY_DIR / name
        descriptor, temporary = tempfile.mkstemp(prefix=f".{name}.", dir=PROJECT_DIR)

        try:
            with os.fdopen(descriptor, "wb") as target, source.open("rb") as stream:
                shutil.copyfileobj(stream, target)
                target.flush()
                os.fsync(target.fileno())

            os.chmod(temporary, mode)
            os.replace(temporary, PROJECT_DIR / name)

        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

        log(f"copied {source} -> {PROJECT_DIR / name}")


def env_value(path: Path, key: str) -> str:
    """Return KEY's value from a Compose .env file, or "" when it is absent.

    The file is parsed, never sourced: it holds secrets with characters a shell
    would interpret.
    """

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()

        if line.startswith("export "):
            line = line[len("export "):].lstrip()

        name, separator, value = line.partition("=")

        if separator and name.strip() == key:
            value = value.strip()

            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                return value[1:-1]

            return value.split(" #", 1)[0].strip()

    return ""


def preload_entries(spec: str) -> list[tuple[str, Path]]:
    """Parse PRELOAD_IMAGES: whitespace/comma separated `image=archive` items."""

    entries = []

    for item in spec.replace(",", " ").split():
        image, separator, archive = item.partition("=")

        if not separator or not image or not archive:
            raise BootstrapError(f"PRELOAD_IMAGES item {item!r} is not image=archive")

        relative = Path(archive)

        if relative.is_absolute() or ".." in relative.parts:
            raise BootstrapError(f"archive {archive!r} must be relative to the image directory")

        entries.append((image, IMAGES_DIR / relative))

    return entries


def image_present(image: str) -> bool:
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def format_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def load_archive(archive: Path) -> None:
    """Stream an archive into `docker load`, logging done/total, rate and ETA.

    docker load prints nothing while it reads a large archive without a TTY,
    so the progress is measured here, on the bytes fed to it.
    """

    total = archive.stat().st_size
    process = subprocess.Popen(["docker", "load"], stdin=subprocess.PIPE)
    assert process.stdin is not None

    started = last_report = time.monotonic()
    done = 0

    try:
        with archive.open("rb") as stream:
            while chunk := stream.read(CHUNK_BYTES):
                process.stdin.write(chunk)
                done += len(chunk)
                now = time.monotonic()

                if now - last_report >= PROGRESS_INTERVAL_SEC:
                    rate = done / max(now - started, 1e-6)
                    eta = (total - done) / rate if rate else 0
                    log(
                        f"  {archive.name}: {format_bytes(done)}/{format_bytes(total)} "
                        f"({100 * done / total:.0f}%), {format_bytes(rate)}/s, "
                        f"ETA {eta:.0f} s"
                    )
                    last_report = now

        process.stdin.close()

    except BaseException:
        process.kill()
        process.wait()
        raise

    if process.wait() != 0:
        raise BootstrapError(f"docker load failed for {archive}")

    log(f"  {archive.name}: loaded {format_bytes(total)} in {time.monotonic() - started:.0f} s")


def preload_images() -> None:
    entries = preload_entries(env_value(PROJECT_DIR / ".env", "PRELOAD_IMAGES"))

    if not entries:
        log("PRELOAD_IMAGES is empty: nothing to load")
        return

    for index, (image, archive) in enumerate(entries, start=1):
        prefix = f"[{index}/{len(entries)}] {image}"

        if image_present(image):
            log(f"{prefix}: already present")
            continue

        if not archive.is_file():
            raise BootstrapError(f"{prefix}: archive {archive} not found")

        log(f"{prefix}: loading {archive}")
        load_archive(archive)

        if not image_present(image):
            raise BootstrapError(f"{prefix}: not in {archive.name} after loading")


class ReadyHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status = 200 if self.path == "/ready" else 404
        body = b"ok\n" if status == 200 else b"not found\n"
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def serve_ready() -> None:
    server = HTTPServer(("127.0.0.1", PORT), ReadyHandler)
    server.timeout = 1
    deadline = time.monotonic() + SERVE_SEC
    log(f"ready: serving http://127.0.0.1:{PORT}/ready for {SERVE_SEC:.0f} s")

    with server:
        while time.monotonic() < deadline:
            server.handle_request()

    log("done")


def main() -> int:
    try:
        copy_deployment_files()
        preload_images()

    except (BootstrapError, OSError, subprocess.SubprocessError) as error:
        log(f"FAILED: {error}")
        return 1

    serve_ready()
    return 0


if __name__ == "__main__":
    sys.exit(main())
