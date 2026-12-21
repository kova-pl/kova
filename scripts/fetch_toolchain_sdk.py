#!/usr/bin/env python3
"""Fetch, verify, and expose a pinned kova-toolchain SDK or host-tools release."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import ExitStack
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import stat
import string
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCKFILE = ROOT / "toolchain-sdk.lock.json"
HOST_TOOLS_LOCKFILE = ROOT / "toolchain-host-tools.lock.json"
MARKER = ".kova-sdk-sha256"
HOST_TOOLS_MARKER = ".kova-host-tools-sha256"
AWS_LC_ARTIFACTS = (
    "include/openssl/base.h",
    "include/openssl/service_indicator.h",
    "share/licenses/AWS-LC.txt",
)
TARGET_ALIASES = {
    "linux-x86_64": "linux-x86_64",
    "linux-x64": "linux-x86_64",
    "linux-aarch64": "linux-aarch64",
    "linux-arm64": "linux-aarch64",
    "macos-arm64": "macos-arm64",
    "windows-x86_64": "windows-x86_64",
    "windows-x64": "windows-x86_64",
}
SHA256_LENGTH = 64
DOWNLOAD_ATTEMPT_TIMEOUT_SECONDS = 900.0
DOWNLOAD_SOCKET_TIMEOUT_SECONDS = 30.0
DOWNLOAD_CHUNK_SIZE = 1024 * 1024


class SdkError(Exception):
    """Raised when the SDK lockfile, archive, or extracted tree is invalid."""


def normalize_target(value: str) -> str:
    target = TARGET_ALIASES.get(value)
    if target is None:
        raise SdkError(
            f"unsupported target {value!r}; expected one of "
            + ", ".join(sorted(TARGET_ALIASES))
        )
    return target


def load_lockfile(path: Path, *, host_tools: bool = False) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SdkError(f"cannot read lockfile {path}: {error}") from error
    if not isinstance(document, dict):
        raise SdkError("lockfile must be a JSON object")
    required_keys = ("schema_version", "repo", "tag", "targets")
    if not host_tools:
        required_keys += ("llvm_version",)
    for key in required_keys:
        if key not in document:
            raise SdkError(f"lockfile is missing {key}")
    if document["schema_version"] != 1:
        raise SdkError("lockfile schema_version must be 1")
    if document["repo"] != "kova-pl/kova-toolchain":
        raise SdkError("lockfile repo must be kova-pl/kova-toolchain")
    targets = document["targets"]
    if not isinstance(targets, dict):
        raise SdkError("lockfile targets must be an object")
    expected = {"linux-x86_64", "linux-aarch64", "macos-arm64"}
    if not host_tools:
        expected.add("windows-x86_64")
    if set(targets) != expected:
        raise SdkError(f"lockfile targets must be {sorted(expected)}")
    for target, record in targets.items():
        validate_target_record(target, record, document["tag"])
        if host_tools and not re.fullmatch(r"\d+\.\d+\.\d+", str(record.get("llvm_version", ""))):
            raise SdkError(f"target {target} must have an LLVM version")
    return document


def validate_target_record(target: str, record: object, tag: str) -> None:
    if not isinstance(record, dict):
        raise SdkError(f"target {target} must be an object")
    for key in ("archive", "url", "sha256", "bytes", "required_artifacts"):
        if key not in record:
            raise SdkError(f"target {target} is missing {key}")
    archive = record["archive"]
    url = record["url"]
    sha256 = record["sha256"]
    size = record["bytes"]
    artifacts = record["required_artifacts"]
    if not isinstance(archive, str) or not archive:
        raise SdkError(f"target {target} archive must be a nonempty string")
    expected_url = (
        "https://github.com/kova-pl/kova-toolchain/releases/download/"
        f"{tag}/{archive}"
    )
    if url != expected_url:
        raise SdkError(f"target {target} URL must be {expected_url}")
    if not isinstance(sha256, str) or len(sha256) != SHA256_LENGTH:
        raise SdkError(f"target {target} sha256 must be 64 hex characters")
    try:
        int(sha256, 16)
    except ValueError as error:
        raise SdkError(f"target {target} sha256 must be 64 hex characters") from error
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise SdkError(f"target {target} bytes must be a positive integer")
    if not isinstance(artifacts, list) or not artifacts:
        raise SdkError(f"target {target} required_artifacts must be a nonempty list")
    for artifact in artifacts:
        if not isinstance(artifact, str) or not artifact:
            raise SdkError(f"target {target} has an invalid required artifact")
        relative = Path(artifact)
        if relative.is_absolute() or ".." in relative.parts:
            raise SdkError(f"target {target} has an unsafe required artifact {artifact!r}")


def resolve_destination(target: str, value: str | None, *, host_tools: bool = False) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    root = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    prefix = "kova-host-tools" if host_tools else "kova-toolchain-sdk"
    return (Path(root) / f"{prefix}-{target}").resolve()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def metadata_target(document: dict) -> str | None:
    value = document.get("target")
    if isinstance(value, str):
        return value
    versions = document.get("versions")
    if isinstance(versions, dict) and isinstance(versions.get("target"), str):
        return versions["target"]
    return None


def validate_sdk(dest: Path, target: str, lock: dict, record: dict) -> None:
    validate_marker(dest, MARKER, record)
    metadata_path = dest / "sdk-metadata.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SdkError(f"SDK at {dest} has no valid sdk-metadata.json: {error}") from error
    if not isinstance(metadata, dict):
        raise SdkError("sdk-metadata.json must be an object")
    if metadata.get("tag") != lock["tag"]:
        raise SdkError(
            f"sdk-metadata.json tag {metadata.get('tag')!r} does not match {lock['tag']!r}"
        )
    actual_target = metadata_target(metadata)
    if actual_target != target:
        raise SdkError(
            f"sdk-metadata.json target {actual_target!r} does not match {target!r}"
        )
    artifacts = record["required_artifacts"]
    aws_lc = metadata.get("schema_version") == 2 or AWS_LC_ARTIFACTS[0] in artifacts
    provider_artifacts = AWS_LC_ARTIFACTS if aws_lc else ()
    for artifact in dict.fromkeys((*artifacts, *provider_artifacts)):
        path = dest / artifact
        if not path.is_file():
            raise SdkError(f"SDK at {dest} is missing {artifact}")
    headers = dest / "include" / "openssl"
    if aws_lc:
        if not header_defines(headers / "base.h", "OPENSSL_IS_AWSLC"):
            raise SdkError(f"SDK at {dest} lacks OPENSSL_IS_AWSLC in include/openssl/base.h")
        # For these desktop targets, AWS-LC enables threads in target.h.
        config = headers / "opensslconf.h"
        no_threads = "OPENSSL_NO_THREADS_CORRUPT_MEMORY_AND_LEAK_SECRETS_IF_THREADED"
        if header_defines(config, no_threads) or not (
            header_defines(config, "OPENSSL_THREADS")
            or header_defines(headers / "target.h", "OPENSSL_THREADS")
        ):
            raise SdkError(f"SDK at {dest} lacks AWS-LC thread support (OPENSSL_THREADS)")
    elif target.startswith("linux-") and not header_defines(headers / "configuration.h", "OPENSSL_THREADS"):
        raise SdkError(f"SDK at {dest} lacks OPENSSL_THREADS")


def validate_marker(dest: Path, name: str, record: dict) -> None:
    marker = dest / name
    try:
        recorded = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as error:
        raise SdkError(f"toolchain at {dest} has no valid {name}: {error}") from error
    if recorded != record["sha256"]:
        raise SdkError(
            f"toolchain marker at {dest} does not match lockfile sha256 "
            f"({recorded!r} != {record['sha256']!r})"
        )


def validate_host_tools(dest: Path, record: dict) -> None:
    validate_marker(dest, HOST_TOOLS_MARKER, record)
    for artifact in record["required_artifacts"]:
        path = dest / artifact
        if artifact == "lib/clang":
            present = path.is_dir()
        else:
            present = path.is_file() and os.access(path, os.X_OK)
        if not present:
            raise SdkError(f"host tools at {dest} are missing a usable {artifact}")


def clang_version(executable: Path) -> str:
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as error:
        raise SdkError(f"cannot execute {executable}: {error}") from error
    if completed.returncode != 0:
        raise SdkError(f"{executable} --version failed with exit code {completed.returncode}")
    match = re.search(r"\bversion\s+(\d+\.\d+\.\d+)", completed.stdout)
    if match is None:
        raise SdkError(f"cannot determine LLVM version from {executable} --version")
    return match.group(1)


def validate_reusable_host_tools(dest: Path, record: dict) -> None:
    for name in ("clang", "clang++"):
        executable = dest / "bin" / name
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise SdkError(f"reusable host tools at {dest} are missing {executable}")
    actual = clang_version(dest / "bin" / "clang")
    expected = record["llvm_version"]
    if actual != expected:
        raise SdkError(f"reusable host tools at {dest} use LLVM {actual}, expected {expected}")


def llvm_config_version(config: Path) -> str:
    try:
        text = config.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SdkError(f"cannot read LLVMConfig.cmake at {config}: {error}") from error
    package = re.search(r'set\(LLVM_PACKAGE_VERSION\s+"([^"]+)"\)', text)
    if package:
        return package.group(1)
    parts = {}
    for name in ("MAJOR", "MINOR", "PATCH"):
        match = re.search(rf"set\(LLVM_VERSION_{name}\s+(\d+)\)", text)
        if match is None:
            raise SdkError(f"LLVMConfig.cmake at {config} has no LLVM package version")
        parts[name] = match.group(1)
    return ".".join(parts[name] for name in ("MAJOR", "MINOR", "PATCH"))


def validate_reusable_sdk(dest: Path, lock: dict) -> None:
    config = dest / "lib" / "cmake" / "llvm" / "LLVMConfig.cmake"
    libc = dest / "sysroot" / "lib" / "libc.a"
    if not config.is_file() or not libc.is_file():
        raise SdkError(f"reusable SDK at {dest} lacks LLVMConfig.cmake or sysroot/lib/libc.a")
    actual = llvm_config_version(config)
    expected = lock["llvm_version"]
    if actual != expected:
        raise SdkError(f"reusable SDK at {dest} uses LLVM {actual}, expected {expected}")


def header_defines(path: Path, name: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return re.search(rf"^[ \t]*#[ \t]*define[ \t]+{name}\b", text, re.MULTILINE) is not None


class _DeadlineReader(io.RawIOBase):
    def __init__(self, raw, sock, socket_timeout: Callable[[], float]):
        self.raw = raw
        self.sock = sock
        self.socket_timeout = socket_timeout

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(self.socket_timeout())
        return self.raw.readinto(buffer)

    def close(self):
        try:
            super().close()
        finally:
            self.raw.close()


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, *, socket_timeout: Callable[[], float], **kwargs):
        super().__init__(host, **kwargs)
        self.socket_timeout = socket_timeout
        self._create_connection = self._connect_socket

    def _connect_socket(self, address, _timeout, source_address):
        # As in socket.create_connection, try the resolved addresses in order.
        # Give each candidate the remaining budget instead of a fresh timeout.
        last_error = OSError("getaddrinfo returns an empty list")
        for family, kind, proto, _, peer in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            try:
                with ExitStack() as cleanup:
                    sock = socket.socket(family, kind, proto)
                    cleanup.callback(sock.close)
                    if source_address:
                        sock.bind(source_address)
                    sock.settimeout(self.socket_timeout())
                    sock.connect(peer)
                    sock.settimeout(self.socket_timeout())
                    cleanup.pop_all()
                    return sock
            except OSError as error:
                last_error = error
        raise last_error

    def _tunnel(self):
        super()._tunnel()
        # HTTPSConnection uses the socket timeout for the entire TLS handshake.
        self.sock.settimeout(self.socket_timeout())

    def send(self, data):
        if self.sock is None and self.auto_open:
            self.connect()
        if self.sock is not None:
            self.sock.settimeout(self.socket_timeout())
        super().send(data)

    def response_class(self, sock, *args, **kwargs):
        response = http.client.HTTPResponse(sock, *args, **kwargs)
        # One buffered readline can make many socket reads, including when
        # parsing the proxy's CONNECT response. Apply the timeout below it.
        raw = response.fp.detach()
        response.fp = io.BufferedReader(_DeadlineReader(raw, sock, self.socket_timeout))
        return response


class _DeadlineHTTPSConnection(_DeadlineHTTPConnection, http.client.HTTPSConnection):
    pass


class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, socket_timeout: Callable[[], float]):
        super().__init__()
        self.socket_timeout = socket_timeout

    def http_open(self, request):
        return self.do_open(_DeadlineHTTPConnection, request, socket_timeout=self.socket_timeout)


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, socket_timeout: Callable[[], float]):
        super().__init__()
        self.socket_timeout = socket_timeout

    def https_open(self, request):
        return self.do_open(
            _DeadlineHTTPSConnection, request, socket_timeout=self.socket_timeout, context=self._context
        )


class _DeadlineRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, socket_timeout: Callable[[], float]):
        self.socket_timeout = socket_timeout

    def http_request(self, request: urllib.request.Request) -> urllib.request.Request:
        # urllib propagates the previous request's timeout when it opens a redirect.
        request.timeout = self.socket_timeout()
        return request

    https_request = ftp_request = http_request

    def http_error_302(self, request, fp, code, message, headers):
        # Keep urllib's URL validation and redirect limits, then release the
        # old connection before opening the next hop.
        try:
            location = headers.get("Location", headers.get("URI"))
            if location is None:
                return None

            parts = urllib.parse.urlparse(location)
            if parts.scheme not in ("http", "https", "ftp", ""):
                raise urllib.error.HTTPError(
                    location, code, f"{message} - Redirection to url '{location}' is not allowed", headers, fp
                )
            if not parts.path and parts.netloc:
                parts = parts._replace(path="/")
            # HTTP headers decode as ISO-8859-1. Quote the original bytes.
            location = urllib.parse.quote(
                urllib.parse.urlunparse(parts), encoding="iso-8859-1", safe=string.punctuation
            )
            new_url = urllib.parse.urljoin(request.full_url, location)
            redirected = self.redirect_request(request, fp, code, message, headers, new_url)
            if redirected is None:
                return None

            visited = getattr(request, "redirect_dict", None)
            if visited is None:
                visited = request.redirect_dict = {}
            elif visited.get(new_url, 0) >= self.max_repeats or len(visited) >= self.max_redirections:
                raise urllib.error.HTTPError(request.full_url, code, self.inf_msg + message, headers, fp)
            redirected.redirect_dict = visited
            visited[new_url] = visited.get(new_url, 0) + 1
        finally:
            fp.close()

        return self.parent.open(redirected, timeout=request.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def download_record(
    record: dict,
    destination: Path,
    *,
    attempt_timeout: float = DOWNLOAD_ATTEMPT_TIMEOUT_SECONDS,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = record["url"]
    origin = urllib.parse.urlsplit(url)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    clock = time.monotonic

    def timeout_error() -> TimeoutError:
        return TimeoutError(
            f"download attempt exceeded {attempt_timeout:g}-second wall-clock deadline"
        )

    def socket_timeout() -> float:
        remaining = deadline - clock()
        if remaining <= 0:
            raise timeout_error()
        return min(DOWNLOAD_SOCKET_TIMEOUT_SECONDS, remaining)

    opener = urllib.request.build_opener(
        _DeadlineHTTPHandler(socket_timeout),
        _DeadlineHTTPSHandler(socket_timeout),
        _DeadlineRedirectHandler(socket_timeout),
    )
    for attempt in range(4):
        request = urllib.request.Request(url)
        if token and origin.scheme == "https" and origin.netloc in {"github.com", "api.github.com"}:
            # urllib copies ordinary headers to redirects, including cross-host redirects.
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        deadline = clock() + attempt_timeout
        try:
            with opener.open(request) as response:
                if clock() >= deadline:
                    raise timeout_error()
                with destination.open("wb") as stream:
                    read_chunk = getattr(response, "read1", response.read)
                    while True:
                        socket_timeout()
                        chunk = read_chunk(DOWNLOAD_CHUNK_SIZE)
                        if clock() > deadline:
                            raise timeout_error()
                        if not chunk:
                            break
                        stream.write(chunk)
                    content_length = response.headers.get("Content-Length")
                    if content_length and stream.tell() < int(content_length):
                        raise ConnectionError("incomplete HTTP response")
            return
        except urllib.error.HTTPError as error:
            error.close()
            retry = error.code in (408, 429) or 500 <= error.code < 600
            detail = str(error)
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError) as error:
            retry = True
            detail = str(error)
        except (OSError, ValueError) as error:
            retry = False
            detail = str(error)
        destination.unlink(missing_ok=True)
        if not retry or attempt == 3:
            raise SdkError(f"cannot download {url}: {detail}")
        time.sleep(2 ** attempt)


def find_zstd() -> str | None:
    for name in ("zstd.exe", "zstd"):
        executable = shutil.which(name)
        if executable:
            return executable
    for candidate in (Path("/opt/homebrew/bin/zstd"), Path("/usr/local/bin/zstd")):
        if candidate.is_file():
            return str(candidate)
    return None


def extract_archive(archive: Path, destination: Path, zstd: str) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    tar = shutil.which("tar")
    if not tar:
        raise SdkError("tar is required to extract the SDK")
    descriptor, decompressed_name = tempfile.mkstemp(
        prefix="kova-sdk-", suffix=".tar", dir=destination.parent
    )
    os.close(descriptor)
    decompressed = Path(decompressed_name)
    try:
        with decompressed.open("wb") as stream:
            completed = subprocess.run(
                [zstd, "-d", "-c", str(archive)],
                stdout=stream,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        if completed.returncode != 0:
            raise SdkError(
                f"zstd failed for {archive.name}: {completed.stderr.strip()}"
            )
        completed = subprocess.run(
            [tar, "-x", "-f", str(decompressed), "-C", str(destination)],
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if completed.returncode != 0:
            raise SdkError(
                f"tar failed for {archive.name}: {completed.stderr.strip()}"
            )
    finally:
        decompressed.unlink(missing_ok=True)


def _rmtree_force(path: Path) -> None:
    """Remove an SDK tree, allowing for read-only entries and transient locks."""

    def clear_read_only_and_retry(operation, filename, error):
        if isinstance(error, FileNotFoundError):
            return
        if not isinstance(error, PermissionError):
            raise error
        entry = Path(filename)
        # POSIX also requires write permission on the parent to remove an entry.
        if os.name != "nt" and entry != path:
            entry.parent.chmod(entry.parent.stat().st_mode | stat.S_IRWXU)
        info = entry.lstat()
        reparse_point = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if not stat.S_ISLNK(info.st_mode) and not reparse_point:
            entry.chmod(0o700 if stat.S_ISDIR(info.st_mode) else stat.S_IWRITE | stat.S_IREAD)
        if operation in (os.unlink, os.rmdir):
            operation(filename)
        else:
            # Retry the traversal after restoring access to a directory.
            raise error

    def legacy_onerror(operation, filename, exc_info):
        clear_read_only_and_retry(operation, filename, exc_info[1])

    for attempt in range(3):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=clear_read_only_and_retry)
            else:
                shutil.rmtree(path, onerror=legacy_onerror)
            return
        except OSError as error:
            if isinstance(error, FileNotFoundError) and not path.exists():
                return
            if attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))


def extract_and_verify(
    archive: Path,
    destination: Path,
    target: str,
    lock: dict,
    record: dict,
    zstd: str,
    *,
    host_tools: bool = False,
) -> None:
    staging: Path | None = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent)
        )
        extract_archive(archive, staging, zstd)
        source = staging
        if not host_tools and not (source / "sdk-metadata.json").is_file():
            candidates = [
                path
                for path in source.iterdir()
                if path.is_dir() and (path / "sdk-metadata.json").is_file()
            ]
            if len(candidates) != 1:
                raise SdkError("archive must contain an SDK root with sdk-metadata.json")
            source = candidates[0]
        marker = source / (HOST_TOOLS_MARKER if host_tools else MARKER)
        marker.write_text(record["sha256"] + "\n", encoding="utf-8")
        if host_tools:
            validate_host_tools(source, record)
        else:
            validate_sdk(source, target, lock, record)

        backup: Path | None = None
        if destination.exists():
            backup = destination.with_name(
                f".{destination.name}.old-{os.getpid()}-{uuid4().hex[:8]}"
            )
            destination.replace(backup)
        try:
            source.replace(destination)
        except OSError as error:
            if backup is not None and not destination.exists():
                try:
                    backup.replace(destination)
                except OSError as restore_error:
                    raise SdkError(
                        f"cannot install SDK at {destination}: {error}; "
                        f"could not restore previous SDK from {backup}: {restore_error}"
                    ) from restore_error
            raise
        if backup is not None:
            try:
                _rmtree_force(backup)
            except OSError as error:
                print(
                    f"warning: installed SDK at {destination} but could not remove backup {backup}: {error}",
                    file=sys.stderr,
                )
    except OSError as error:
        raise SdkError(f"cannot install SDK at {destination}: {error}") from error
    finally:
        if staging is not None:
            try:
                _rmtree_force(staging)
            except OSError as error:
                print(
                    f"warning: could not remove SDK staging directory {staging}: {error}",
                    file=sys.stderr,
                )


def github_paths(args: argparse.Namespace) -> tuple[Path | None, Path | None]:
    if not args.github_env:
        return None, None
    env_path = Path(os.environ["GITHUB_ENV"]) if os.environ.get("GITHUB_ENV") else None
    path_file = Path(os.environ["GITHUB_PATH"]) if os.environ.get("GITHUB_PATH") else None
    if env_path is None:
        raise SdkError("--github-env requires GITHUB_ENV")
    return env_path, path_file


def emit_github_env(
    dest: Path,
    target: str,
    env_path: Path | None,
    path_file: Path | None,
    *,
    host_tools: dict | None = None,
    sdk_sha256: str | None = None,
) -> None:
    if host_tools is not None:
        values = [
            ("CC", dest / "bin" / "clang"),
            ("CXX", dest / "bin" / "clang++"),
            ("HOST_CLANG_SHA256", host_tools["sha256"]),
            ("HOST_CLANG_VERSION", host_tools["llvm_version"]),
            ("KOVA_HOST_TOOLS_DIR", dest),
        ]
    else:
        values = [
            ("LLVM_ROOT", dest),
            ("KOVA_STATIC_TOOLCHAIN", "ON"),
            ("KOVA_SDK_SHA256", sdk_sha256 or ""),
        ]
        if target.startswith("linux-"):
            values.append(("KOVA_MUSL_SYSROOT", dest / "sysroot"))
            values.append(("KOVA_STATIC_TOOLCHAIN_SYSROOT", dest / "sysroot" / "lib"))
        if target == "windows-x86_64":
            values.append(("VCPKG_INSTALLED_DIR", dest / "vcpkg-installed"))
            installation_root = os.environ.get("VCPKG_INSTALLATION_ROOT")
            if installation_root:
                toolchain = Path(installation_root) / "scripts" / "buildsystems" / "vcpkg.cmake"
                if toolchain.is_file():
                    values.append(("KEEL_VCPKG_TOOLCHAIN", toolchain))
    if env_path:
        with env_path.open("a", encoding="utf-8") as stream:
            for key, value in values:
                normalized = str(value).replace("\\", "/")
                stream.write(f"{key}={normalized}\n")
    if path_file and (host_tools is not None or (dest / "bin").is_dir()):
        with path_file.open("a", encoding="utf-8") as stream:
            value = str((dest / "bin").resolve()).replace(os.sep, "/").replace("\\", "/")
            stream.write(f"{value}\n")


def print_plan(target: str, dest: Path, lock: dict, record: dict, *, host_tools: bool = False) -> None:
    plan = {
        "target": target,
        "dest": str(dest),
        "tag": lock["tag"],
        "llvm_version": record["llvm_version"] if host_tools else lock["llvm_version"],
        "archive": record["archive"],
        "url": record["url"],
        "sha256": record["sha256"],
        "bytes": record["bytes"],
        "required_artifacts": record["required_artifacts"],
        "marker": str(dest / (HOST_TOOLS_MARKER if host_tools else MARKER)),
    }
    if not host_tools:
        plan["metadata"] = str(dest / "sdk-metadata.json")
    print(json.dumps(plan, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=sorted(TARGET_ALIASES))
    parser.add_argument("--dest")
    parser.add_argument("--reuse-existing", type=Path)
    parser.add_argument("--lockfile", type=Path)
    parser.add_argument("--host-tools", action="store_true", help="fetch Clang tools instead of the SDK")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--github-env", action="store_true")
    parser.add_argument("--print-plan", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        target = normalize_target(args.target)
        default_lockfile = HOST_TOOLS_LOCKFILE if args.host_tools else DEFAULT_LOCKFILE
        lock = load_lockfile(args.lockfile or default_lockfile, host_tools=args.host_tools)
        if target not in lock["targets"]:
            raise SdkError(f"release {lock['tag']} does not support {target}")
        record = lock["targets"][target]
        dest = resolve_destination(target, args.dest, host_tools=args.host_tools)
        if args.print_plan:
            print_plan(target, dest, lock, record, host_tools=args.host_tools)
            return 0
        env_path, path_file = github_paths(args)

        selected = dest
        reuse_valid = False
        if args.reuse_existing:
            reusable = args.reuse_existing.expanduser().resolve()
            try:
                if args.host_tools:
                    validate_reusable_host_tools(reusable, record)
                else:
                    validate_reusable_sdk(reusable, lock)
                selected = reusable
                reuse_valid = True
                if not args.host_tools:
                    try:
                        marker = selected / MARKER
                        if not marker.exists():
                            marker.write_text(f"{record['sha256']}\n", encoding="utf-8")
                    except OSError:
                        pass
            except SdkError:
                pass

        try:
            if not reuse_valid:
                if args.host_tools:
                    validate_host_tools(dest, record)
                else:
                    validate_sdk(dest, target, lock, record)
        except SdkError:
            if args.verify_only:
                raise
            zstd = find_zstd()
            if not zstd:
                raise SdkError("zstd is required to extract the SDK")
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, archive_name = tempfile.mkstemp(
                prefix=f".{record['archive']}.", suffix=".part", dir=dest.parent
            )
            archive = Path(archive_name)
            try:
                os.close(fd)
                download_record(record, archive)
                if archive.stat().st_size != record["bytes"]:
                    raise SdkError(
                        f"archive size mismatch for {record['archive']}: "
                        f"{archive.stat().st_size} != {record['bytes']}"
                    )
                actual_sha = sha256_file(archive)
                if actual_sha != record["sha256"]:
                    raise SdkError(
                        f"archive SHA-256 mismatch for {record['archive']}: "
                        f"{actual_sha} != {record['sha256']}"
                    )
                extract_and_verify(archive, dest, target, lock, record, zstd, host_tools=args.host_tools)
            finally:
                archive.unlink(missing_ok=True)
        if args.github_env:
            emit_github_env(
                selected,
                target,
                env_path,
                path_file,
                host_tools=record if args.host_tools else None,
                sdk_sha256=None if args.host_tools else record["sha256"],
            )
        if args.verify_only:
            package = "host tools" if args.host_tools else "SDK"
            print(f"verified {target} {package} at {dest}", file=sys.stderr)
        return 0
    except (SdkError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
