# SPDX-License-Identifier: Apache-2.0
# SPDX-License-Identifier: Apache-2.0
"""Install a pinned Google Antigravity CLI release into the Docker image."""

import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

VERSION = "1.5.25"
# https://github.com/google-antigravity/antigravity-cli/releases/expanded_assets/1.5.25
RELEASES = {
    "x86_64": ("x64", "1b46028b579c9e14ddff352caa5d921a4e9c6bd81cdfa936ab4c48ec5c217210"),
    "aarch64": ("arm64", "b0b2245872d8d1663d62567ecb8c58138c92597aca8ebaabcdfa30b03bfb9115"),
}
MAX_BYTES = 115 * 1024 * 1024


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).netloc != "release-assets.githubusercontent.com" or urlsplit(newurl).scheme != "https":
            raise ValueError("unexpected Antigravity release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def main():
    machine = platform.machine()
    if machine not in RELEASES:
        raise SystemExit(f"Antigravity CLI has no packaged Linux build for {machine}")
    architecture, expected_sha = RELEASES[machine]
    url = ("https://github.com/google-antigravity/antigravity-cli/releases/download/"
           f"{VERSION}/agy_cli_linux_{architecture}.tar.gz")

    with tempfile.TemporaryFile() as downloaded:
        digest = hashlib.sha256()
        received = 0
        with build_opener(ReleaseRedirect()).open(url, timeout=60) as response:
            while chunk := response.read(min(1024 * 1024, MAX_BYTES - received + 1)):
                received += len(chunk)
                if received > MAX_BYTES:
                    raise ValueError("Antigravity archive exceeds its size limit")
                digest.update(chunk)
                downloaded.write(chunk)

        if digest.hexdigest() != expected_sha:
            raise ValueError("Antigravity archive SHA-256 does not match the pinned release")
        downloaded.seek(0)
        with tempfile.TemporaryDirectory(dir="/usr/local/bin") as stage, tarfile.open(fileobj=downloaded) as archive:
            member, = (entry for entry in archive if entry.isfile()
                       and entry.name.removeprefix("./") == "antigravity")
            binary = Path(stage) / "agy"
            with archive.extractfile(member) as source, binary.open("xb") as output:
                shutil.copyfileobj(source, output)
            binary.chmod(0o755)
            actual_version = subprocess.check_output([binary, "--version"], text=True).strip()
            if actual_version != VERSION:
                raise ValueError(f"unexpected Antigravity CLI version {actual_version}")
            os.replace(binary, "/usr/local/bin/agy")


if __name__ == "__main__":
    main()
