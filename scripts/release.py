"""Build and verify standalone archives using one platform-independent boundary."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    "linux-x86_64": "ubuntu-24.04",
    "linux-arm64": "ubuntu-24.04-arm",
    "macos-x86_64": "macos-15-intel",
    "macos-arm64": "macos-15",
    "windows-x86_64": "windows-2025",
}
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
BUILD_VERSION = VERSION + r"(?:\.dev(?:0|[1-9][0-9]*))?"  # main between releases; never a tag
BACKEND_PIN = ROOT / "src/apmx/apm-backend.json"
NATIVE_NOTICE_SCHEMA = "apmx-native-notices/1"
NATIVE_NOTICE_MANIFEST = "LICENSES/native-manifest.json"
LIBFFI_NOTICES = {
    "ubuntu-source-copyright.txt": {
        "sha256": "737ff68f0eb104d3b0d96b291c3a8f40a775a3ec2b53f9b2e4bcfe3188bde118",
        "source": "https://changelogs.ubuntu.com/changelogs/pool/main/libf/libffi/libffi_3.4.6-1build1/copyright",
    },
    "upstream-v3.4.6-LICENSE.txt": {
        "sha256": "67894089811f93fca47a76f85e017da6f8582d4ba0905963c6e0f1ad6df7a195",
        "source": "https://raw.githubusercontent.com/libffi/libffi/v3.4.6/LICENSE",
    },
}
LIBFFI_IDENTITIES = {
    "linux-x86_64": {
        "sha256": "00f593fe192f2851b8ce23b25cec2488d769beb5a8f63e8c9e563071e1075153",
        "package": "libffi8_3.4.6-1build1_amd64.deb",
        "package_sha256": "637e6a7744de08cd331a41f4efd0d24e6ea9064843dea9d1c6ca87bdb5f038a2",
        "package_member": "usr/lib/x86_64-linux-gnu/libffi.so.8.1.4",
    },
    "linux-arm64": {
        "sha256": "9dd873a938c4d7df76912d01f6a28aa4aa73d583bd20485a0dbfe5aa9673a191",
        "package": "libffi8_3.4.6-1build1_arm64.deb",
        "package_sha256": "a4d4607144bc599328a913d7312761fd8f4a650d67c7d5058f1f3667d771d37c",
        "package_member": "usr/lib/aarch64-linux-gnu/libffi.so.8.1.4",
    },
}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_backend_pin(path: Path = BACKEND_PIN) -> dict:
    pin = json.loads(path.read_text(encoding="utf-8"))
    if (
        pin.get("schema") != "apmx-apm-backend/1"
        or pin.get("repository") != "microsoft/apm"
        or not re.fullmatch(VERSION, pin.get("version", ""))
        or not re.fullmatch(r"[0-9a-f]{40}", pin.get("source_commit", ""))
        or set(pin.get("assets", {})) != set(TARGETS)
    ):
        raise ValueError("Invalid APM backend pin")
    for target, asset in pin["assets"].items():
        root = "apm-" + target.replace("macos-", "darwin-")
        windows = target.startswith("windows-")
        expected_output = f"Agent Package Manager (APM) CLI version {pin['version']}"
        if not windows:
            expected_output += f" ({pin['source_commit'][:7]})"
        if (
            asset.get("root") != root
            or asset.get("archive") != root + (".zip" if windows else ".tar.gz")
            or asset.get("executable") != ("apm.exe" if windows else "apm")
            or not re.fullmatch(r"[0-9a-f]{64}", asset.get("sha256", ""))
            or asset.get("version_output") != expected_output
        ):
            raise ValueError(f"Invalid APM backend asset pin: {target}")
    return pin


def check_backend(backend: Path, pin: dict, target: str) -> Path:
    executable = backend / pin["assets"][target]["executable"]
    license_path = backend / f"_internal/apm_cli-{pin['version']}.dist-info/licenses/LICENSE"
    if not executable.is_file() or executable.is_symlink() or not license_path.is_file():
        raise ValueError("Missing APM backend executable, runtime or upstream license")
    with executable.open("rb") as stream:
        header = stream.read(4)
    valid_header = (
        header[:2] == b"MZ" if target.startswith("windows-")
        else header == b"\x7fELF" if target.startswith("linux-")
        else header in {b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}
    )
    if not valid_header:
        raise ValueError("APM backend must be a native executable for the target")
    if os.name != "nt" and not target.startswith("windows-") and not executable.stat().st_mode & 0o111:
        raise ValueError("APM backend is not executable")
    for path in backend.rglob("*"):
        if not path.resolve().is_relative_to(backend.resolve()):
            raise ValueError("APM backend symlink escapes its runtime root")
        if not (path.is_file() or path.is_dir()):
            raise ValueError("Unsupported file in APM backend")
    return executable


def probe_backend(executable: Path, pin: dict, target: str) -> str:
    with tempfile.TemporaryDirectory(prefix="apmx-apm-version-") as temporary:
        system_keys = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE"}
        env = {key: value for key, value in os.environ.items() if key.upper() in system_keys}
        env.update({
            key: temporary for key in (
                "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
                "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR", "TMP", "TEMP",
            )
        })
        env.update({"NO_COLOR": "1", "TERM": "dumb", "PYINSTALLER_RESET_ENVIRONMENT": "1"})
        result = subprocess.run(
            [str(executable.resolve()), "--version"], cwd=temporary, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=30, check=True,
        )
    output = result.stdout.removesuffix("\n").removesuffix("\r")
    if output != pin["assets"][target]["version_output"]:
        raise ValueError(f"APM backend version/source mismatch: {output!r}")
    return output


def backend_provenance(backend: Path, pin: dict, target: str) -> dict:
    executable = check_backend(backend, pin, target)
    asset = pin["assets"][target]
    return {
        "version": pin["version"], "source_commit": pin["source_commit"],
        "target": target, "archive": asset["archive"], "archive_sha256": asset["sha256"],
        "executable": f"libexec/apm/{asset['executable']}",
        "executable_sha256": digest(executable),
    }


RENAME_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0)


def rename_with_retry(
    source: Path,
    destination: Path,
    *,
    windows: bool | None = None,
    delays: tuple[float, ...] = RENAME_DELAYS,
    sleep=time.sleep,
) -> None:
    """Rename a freshly extracted tree, retrying only Windows sharing violations.

    On Windows an antivirus or indexer can briefly hold a handle on new files, so
    renaming their directory fails with PermissionError (WinError 5 or 32).
    Retry with backoff a bounded number of times, then re-raise the last
    PermissionError unchanged. Nothing is retried elsewhere, or for other errors.
    """
    if windows is None:
        windows = sys.platform == "win32"
    for delay in (*delays, None) if windows else (None,):
        try:
            source.rename(destination)
            return
        except PermissionError:
            if delay is None:
                raise
            sleep(delay)


def provision_backend(target: str, destination: Path) -> dict:
    """Download verified official bytes, preserving the complete upstream onedir."""
    if destination.exists():
        raise ValueError("APM provisioning requires a new destination")
    pin = read_backend_pin()
    asset = pin["assets"][target]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".apm-download-", dir=destination.parent) as temporary:
        work = Path(temporary)
        archive = work / asset["archive"]
        url = (
            f"https://github.com/{pin['repository']}/releases/download/"
            f"v{pin['version']}/{asset['archive']}"
        )
        request = Request(url, headers={"User-Agent": "apmx-pinned-backend-build"})
        with urlopen(request, timeout=60) as response, archive.open("xb") as stream:
            if urlsplit(response.geturl()).scheme != "https":
                raise ValueError("APM backend download redirected away from HTTPS")
            size = 0
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > 256 * 1024**2:
                    raise ValueError("APM backend download exceeds size limit")
                stream.write(chunk)
        if digest(archive) != asset["sha256"]:
            raise ValueError("APM backend archive checksum mismatch")
        extracted = _extract_payload(archive, work / "extracted", target, asset["root"])
        executable = check_backend(extracted, pin, target)
        if native_target() == target:
            probe_backend(executable, pin, target)
        provenance = backend_provenance(extracted, pin, target)
        rename_with_retry(extracted, destination)
    return provenance


def check_backend_metadata(bundle: Path, target: str) -> dict:
    pin_path = bundle / "apm-backend.json"
    pin = read_backend_pin(pin_path)
    metadata = json.loads((bundle / "RELEASE.json").read_text(encoding="utf-8"))
    if (
        metadata.get("target") != target
        or metadata.get("apm_backend_pin_sha256") != digest(pin_path)
        or metadata.get("apm_backend") != backend_provenance(bundle / "libexec/apm", pin, target)
    ):
        raise ValueError("Bundled APM backend provenance/hash mismatch")
    packaged_pin = bundle / "_internal/apmx/apm-backend.json"
    if not packaged_pin.is_file() or packaged_pin.read_bytes() != pin_path.read_bytes():
        raise ValueError("Runtime APM backend pin differs from release pin")
    return pin


def read_project(root: Path, tag: str | None = None) -> str:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    if project["name"] != "apmx" or not re.fullmatch(BUILD_VERSION, version):
        raise ValueError("Expected standalone apmx with a major.minor.patch[.devN] version")
    if tag is not None and not re.fullmatch(VERSION, version):
        raise ValueError(f"A development version can't be released: {version}")
    if project.get("scripts", {}).get("apmx") != "apmx.cli:main":
        raise ValueError("Expected apmx.cli:main console entrypoint")
    extras = project.get("optional-dependencies", {})
    if not extras.get("dev") or not any(
        re.match(r"pyinstaller(?:[<=>!~;\[\s]|$)", dep, re.IGNORECASE)
        for dep in extras.get("build", [])
    ):
        raise ValueError("Expected dev and PyInstaller build extras")
    if tag is not None and tag != f"v{version}":
        raise ValueError("Release tag must exactly match the project version")
    return version


def validate_lock(path: Path) -> None:
    packages = tomllib.loads(path.read_text(encoding="utf-8"))["package"]
    if not packages:
        raise ValueError("Empty dependency lock")
    for package in packages:
        source = package["source"]
        local = package["name"] == "apmx" and source == {"editable": "."}
        if not local and source != {"registry": "https://pypi.org/simple"}:
            raise ValueError(f"Non-public dependency source for {package['name']}")
        for item in [*package.get("wheels", []), *([package["sdist"]] if "sdist" in package else [])]:
            url = urlsplit(item["url"])
            if (
                url.scheme != "https"
                or url.netloc != "files.pythonhosted.org"
                or url.username
                or url.password
                or url.query
            ):
                raise ValueError(f"Non-public distribution URL for {package['name']}")


def archive_name(version: str, target: str) -> str:
    if not re.fullmatch(BUILD_VERSION, version) or target not in TARGETS:
        raise ValueError("Invalid release version or target")
    suffix = ".zip" if target.startswith("windows-") else ".tar.gz"
    return f"apmx-{version}-{target}{suffix}"


def check_bundle(bundle: Path, target: str) -> None:
    executable = "apmx.exe" if target.startswith("windows-") else "apmx"
    for name in (executable, "LICENSE", "NOTICE", "LICENSES/Python-LICENSE.txt", "LICENSES/manifest.json"):
        if not (bundle / name).is_file():
            raise ValueError(f"Missing archive file: {name}")
    if not (bundle / "_internal").is_dir() or not any(
        path.is_file() for path in (bundle / "_internal").rglob("*")
    ):
        raise ValueError("Missing bundled runtime")
    for path in bundle.rglob("*"):
        if not path.resolve().is_relative_to(bundle.resolve()):
            raise ValueError("Bundle symlink escapes archive root")
        if not (path.is_file() or path.is_dir()):
            raise ValueError("Unsupported file in bundle")
    check_backend_metadata(bundle, target)
    check_native_notices(bundle, target)


def archive_bundle(bundle: Path, output: Path, version: str, target: str) -> Path:
    if bundle.name != f"apmx-{target}":
        raise ValueError("Unexpected bundle directory name")
    check_bundle(bundle, target)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / archive_name(version, target)
    if archive.exists():
        raise ValueError(f"Refusing to overwrite existing archive: {archive}")
    paths = [bundle, *sorted(bundle.rglob("*"))]
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as stream:
            for path in paths:
                if path.is_symlink():
                    raise ValueError("Windows archives must not contain symlinks")
                stream.write(path, path.relative_to(bundle.parent).as_posix())
    else:
        with tarfile.open(archive, "w:gz", dereference=False) as stream:
            for path in paths:
                # Represent every regular file independently, never as a tar hardlink.
                stream.inodes.clear()
                stream.add(path, arcname=path.relative_to(bundle.parent).as_posix(), recursive=False)
    archive.with_name(archive.name + ".sha256").write_text(
        f"{digest(archive)}  {archive.name}\n", encoding="ascii"
    )
    return archive


def verify_archive(archive: Path, expected: str | None = None) -> None:
    actual = digest(archive)
    checksum = archive.with_name(archive.name + ".sha256").read_text(encoding="ascii")
    if checksum != f"{actual}  {archive.name}\n" or (expected is not None and actual != expected):
        raise ValueError(f"Release checksum mismatch: {archive.name}")


def _member_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or ":" in name
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
    ):
        raise ValueError(f"Unsafe archive path: {name!r}")
    return path


def _validate_members(
    entries: list[tuple[str, str | None]], target: str, root: str | None = None,
) -> None:
    paths: set[PurePosixPath] = set()
    folded: set[str] = set()
    links: set[PurePosixPath] = set()
    root = root or f"apmx-{target}"
    for name, link in entries:
        path = _member_path(name)
        if path.parts[0] != root or path in paths:
            raise ValueError("Unexpected archive root or duplicate member")
        if target.startswith("windows") and str(path).casefold() in folded:
            raise ValueError("Case-colliding Windows archive members")
        if target.startswith("windows") and any(
            part != part.rstrip(" .")
            or re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part, re.IGNORECASE)
            or any(ord(character) < 32 or character in '<>"|?*' for character in part)
            for part in path.parts
        ):
            raise ValueError("Unsafe Windows archive member")
        paths.add(path)
        folded.add(str(path).casefold())
        if link is not None:
            if not link or "\\" in link or ":" in link or PurePosixPath(link).is_absolute():
                raise ValueError("Unsafe archive symlink")
            parts = list(path.parent.parts)
            for part in PurePosixPath(link).parts:
                if part == "..":
                    if len(parts) <= 1:
                        raise ValueError("Archive symlink escapes root")
                    parts.pop()
                elif part != ".":
                    parts.append(part)
            links.add(path)
    if any(parent in links for path in paths for parent in path.parents):
        raise ValueError("Archive member traverses another member's symlink")


def extract_archive(archive: Path, destination: Path) -> Path:
    target = next(
        (name for name in TARGETS if archive.name.endswith(name + (".zip" if name.startswith("windows") else ".tar.gz"))),
        None,
    )
    bundle = _extract_payload(archive, destination, target)
    check_bundle(bundle, bundle.name.removeprefix("apmx-"))
    return bundle


def _extract_payload(
    archive: Path, destination: Path, target: str | None, root: str | None = None,
) -> Path:
    if destination.exists():
        raise ValueError("Extraction requires a new destination")
    # Tests and manual inspection may use an arbitrary archive filename.
    with zipfile.ZipFile(archive) if archive.suffix == ".zip" else tarfile.open(archive, "r:gz") as stream:
        if isinstance(stream, zipfile.ZipFile):
            members = stream.infolist()
            if any(stat.S_ISLNK(member.external_attr >> 16) for member in members):
                raise ValueError("Zip symlinks are not supported")
            if any(
                stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
                for member in members
            ):
                raise ValueError("Zip special files are not supported")
            entries = [(member.filename, None) for member in members]
            expanded = sum(member.file_size for member in members)
        else:
            members = stream.getmembers()
            if any(not (member.isfile() or member.isdir() or member.issym()) for member in members):
                raise ValueError("Special files and hardlinks are not supported")
            entries = [(member.name, member.linkname if member.issym() else None) for member in members]
            expanded = sum(member.size for member in members)
        if not entries or len(entries) > 100_000 or expanded > 2 * 1024**3:
            raise ValueError("Archive exceeds extraction limits or is empty")
        if target is None:
            root = _member_path(entries[0][0]).parts[0]
            target = root.removeprefix("apmx-")
            if target not in TARGETS:
                raise ValueError("Unknown archive target")
        root = root or f"apmx-{target}"
        _validate_members(entries, target, root)
        destination.mkdir(parents=True)
        if isinstance(stream, zipfile.ZipFile):
            stream.extractall(destination)
        else:
            stream.extractall(destination, filter="data")
    return destination / root


def make_manifest(assets: Path, version: str, commit: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Expected full candidate commit SHA")
    expected = {archive_name(version, target) for target in TARGETS}
    actual = {path.name for path in assets.iterdir()}
    allowed = expected | {name + ".sha256" for name in expected}
    if actual - {"release-manifest.json"} != allowed:
        raise ValueError("Release assets must contain exactly five archives and checksums")
    hashes = {}
    for name in sorted(expected):
        verify_archive(assets / name)
        hashes[name] = digest(assets / name)
    path = assets / "release-manifest.json"
    path.write_text(
        json.dumps(
            {"schema": "apmx-release/1", "version": version, "commit": commit, "archives": hashes},
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    return path


def native_target() -> str:
    system = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}[platform.system()]
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}[machine]
    return f"{system}-{arch}"


def validate_notice_sources() -> None:
    for name, notice in LIBFFI_NOTICES.items():
        path = ROOT / "build/notices/libffi" / name
        if not path.is_file() or path.is_symlink() or digest(path) != notice["sha256"]:
            raise ValueError(f"Missing or changed reviewed libffi notice source: {name}")


def macho_ffi_symbols(data: bytes, *, require_symbols: bool = False) -> set[str]:
    """Inspect bounded Mach-O symbol tables without executing platform binaries."""
    thin_formats = {
        b"\xcf\xfa\xed\xfe": ("<", 64), b"\xfe\xed\xfa\xcf": (">", 64),
        b"\xce\xfa\xed\xfe": ("<", 32), b"\xfe\xed\xfa\xce": (">", 32),
    }
    fat_formats = {
        b"\xca\xfe\xba\xbe": (">", 32), b"\xbe\xba\xfe\xca": ("<", 32),
        b"\xca\xfe\xba\xbf": (">", 64), b"\xbf\xba\xfe\xca": ("<", 64),
    }

    def read(blob: bytes, fmt: str, offset: int):
        if offset < 0 or offset + struct.calcsize(fmt) > len(blob):
            raise ValueError("Malformed Mach-O native notice evidence")
        return struct.unpack_from(fmt, blob, offset)

    def thin(blob: bytes) -> set[str]:
        if blob[:4] not in thin_formats:
            raise ValueError("Unsupported Mach-O slice in native notice evidence")
        endian, bits = thin_formats[blob[:4]]
        header_size = 32 if bits == 64 else 28
        count, command_size = read(blob, endian + "II", 16)
        end = header_size + command_size
        if end > len(blob) or count > command_size // 8:
            raise ValueError("Malformed Mach-O load commands")
        cursor = header_size
        table = None
        for _ in range(count):
            command, size = read(blob, endian + "II", cursor)
            if size < 8 or cursor + size > end:
                raise ValueError("Malformed Mach-O load command size")
            if command == 2:  # LC_SYMTAB
                if table is not None or size != 24:
                    raise ValueError("Malformed Mach-O symbol table command")
                table = read(blob, endian + "IIII", cursor + 8)
            cursor += size
        if cursor != end:
            raise ValueError("Malformed Mach-O load command extent")
        if table is None:
            if require_symbols:
                raise ValueError("Unsupported Mach-O Python runtime without symbol evidence")
            return set()
        symoff, symbol_count, stroff, string_size = table
        symbol_size = 16 if bits == 64 else 12
        if (
            symoff < end or symoff + symbol_count * symbol_size > len(blob)
            or stroff < end or stroff + string_size > len(blob)
            or (require_symbols and symbol_count == 0)
        ):
            raise ValueError("Malformed or missing Mach-O symbol evidence")
        strings = blob[stroff:stroff + string_size]
        found = set()
        for index in range(symbol_count):
            string_index, kind, _, _, _ = read(
                blob, endian + ("IBBHQ" if bits == 64 else "IBBHI"),
                symoff + index * symbol_size,
            )
            if string_index >= len(strings):
                raise ValueError("Malformed Mach-O symbol string offset")
            terminator = strings.find(b"\0", string_index)
            if terminator < 0:
                raise ValueError("Malformed Mach-O symbol string")
            name = strings[string_index:terminator]
            # N_SECT definitions count; N_UNDF imports and debugging records do not.
            if not kind & 0xE0 and kind & 0x0E == 0x0E and name.startswith(b"_ffi_"):
                try:
                    found.add(name[1:].decode("ascii"))
                except UnicodeError as error:
                    raise ValueError("Malformed Mach-O libffi symbol name") from error
        return found

    if data[:4] not in fat_formats:
        return thin(data)
    endian, bits = fat_formats[data[:4]]
    count, = read(data, endian + "I", 4)
    entry_size = 32 if bits == 64 else 20
    table_end = 8 + count * entry_size
    if count == 0 or table_end > len(data):
        raise ValueError("Malformed Mach-O universal architecture table")
    spans = []
    found = set()
    for index in range(count):
        values = read(data, endian + ("iiQQII" if bits == 64 else "iiIII"), 8 + index * entry_size)
        offset, size = values[2:4]
        if offset < table_end or size < 28 or offset + size > len(data):
            raise ValueError("Malformed Mach-O universal slice")
        if any(offset < previous_end and previous_start < offset + size for previous_start, previous_end in spans):
            raise ValueError("Overlapping Mach-O universal slices")
        spans.append((offset, offset + size))
        found.update(thin(data[offset:offset + size]))
    return found


def native_inventory(bundle: Path, target: str) -> dict:
    """Observe actual files; a dependency consumer is not an embedded implementation."""
    if target not in TARGETS:
        raise ValueError("Unknown native notice inventory target")
    files = []
    components = []
    # Preserve the producing target's order even when another host verifies its archive.
    path_type = PureWindowsPath if target.startswith("windows-") else PurePosixPath
    for path in sorted(bundle.rglob("*"), key=lambda item: path_type(*item.relative_to(bundle).parts)):
        if not path.resolve().is_relative_to(bundle.resolve()):
            raise ValueError("Native notice inventory path escapes bundle")
        if not path.is_file():
            continue
        relative = path.relative_to(bundle).as_posix()
        python_core = path.name == "Python" or re.fullmatch(r"libpython3[^/]*\.dylib", path.name) is not None
        with path.open("rb") as stream:
            header = stream.read(4)
        kind = (
            "ELF" if header == b"\x7fELF"
            else "PE" if header[:2] == b"MZ"
            else "Mach-O" if header in {
                b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
                b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce", b"\xbe\xba\xfe\xca",
                b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",
            }
            else None
        )
        if target.startswith("macos-") and python_core and kind != "Mach-O":
            raise ValueError(f"Unsupported Mach-O Python runtime evidence: {relative}")
        is_libffi = re.fullmatch(r"libffi[^/]*\.so(?:\.[0-9]+)*", path.name) is not None
        if kind is None and not is_libffi:
            continue
        hashed = digest(path)
        if kind == "Mach-O":
            symbols = macho_ffi_symbols(path.read_bytes(), require_symbols=python_core)
            if symbols:
                raise ValueError(
                    f"Unsupported embedded libffi implementation requires interpreter/native notice review: "
                    f"{relative} (sha256={hashed}, defined={','.join(sorted(symbols)[:5])})"
                )
        if kind:
            files.append({
                "path": relative, "sha256": hashed, "format": kind,
                "symlink": path.is_symlink(),
            })
        if not is_libffi:
            continue
        identity = LIBFFI_IDENTITIES.get(target)
        if kind != "ELF" or identity is None or hashed != identity["sha256"]:
            raise ValueError(
                f"Unsupported Linux libffi bytes require notice review: {relative} "
                f"(target={target}, sha256={hashed})"
            )
        if relative.startswith("libexec/apm/_internal/"):
            scope = "bundled-apm"
        elif relative.startswith("_internal/"):
            scope = "apmx"
        else:
            raise ValueError(f"Unexpected redistributed libffi location: {relative}")
        components.append({
            "component": "libffi", "runtime": scope, "path": relative,
            "sha256": hashed, "upstream_version": "3.4.6",
            "license_expression": "MIT",
            "distribution": "Ubuntu Noble libffi8 3.4.6-1build1",
            "identified_package": dict(identity),
            "identification": (
                "Exact library bytes match the documented distribution package member; "
                "not an original acquisition or APT signature-chain claim."
            ),
            "notices": [
                {"path": f"native/libffi/{name}", **notice}
                for name, notice in LIBFFI_NOTICES.items()
            ],
        })
    return {
        "schema": NATIVE_NOTICE_SCHEMA, "target": target,
        "scope": (
            "Actual native file signatures in both runtimes, plus required notices for "
            "each redistributed Linux libffi library; unmapped Mach-O embedded libffi "
            "definitions refuse distribution. Not a runtime dependency-resolution "
            "trace or a substitute for Python/package license inventories."
        ),
        "source_notice_scope": (
            "The complete Ubuntu source copyright file retains file-scoped holders and "
            "grants. Its separate build/test-tool licenses are not relabeled as the "
            "runtime library's MIT license."
        ),
        "native_files": files, "required_components": components,
    }


def collect_native_notices(bundle: Path, target: str) -> Path:
    validate_notice_sources()
    inventory = native_inventory(bundle, target)
    destination = bundle / "LICENSES"
    destination.mkdir(exist_ok=True)
    if inventory["required_components"]:
        notices = destination / "native/libffi"
        notices.mkdir(parents=True)
        for name in LIBFFI_NOTICES:
            shutil.copyfile(ROOT / "build/notices/libffi" / name, notices / name)
    manifest = bundle / NATIVE_NOTICE_MANIFEST
    if manifest.exists():
        raise ValueError("Native notice collection requires a fresh inventory")
    manifest.write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def check_native_notices(bundle: Path, target: str) -> None:
    manifest = bundle / NATIVE_NOTICE_MANIFEST
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError("Missing required native notice inventory")
    try:
        inventory = json.loads(manifest.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Malformed native notice inventory") from error
    if inventory != native_inventory(bundle, target):
        raise ValueError("Native notice inventory differs from actual redistributed files")
    for component in inventory["required_components"]:
        for notice in component["notices"]:
            path = bundle / "LICENSES" / notice["path"]
            if not path.is_file() or path.is_symlink() or digest(path) != notice["sha256"]:
                raise ValueError(f"Missing or malformed required libffi notice: {notice['path']}")
    metadata = json.loads((bundle / "RELEASE.json").read_text(encoding="utf-8"))
    if metadata.get("native_notice_manifest_sha256") != digest(manifest):
        raise ValueError("Release metadata does not bind the native notice inventory")
    profile = metadata.get("build_interpreter")
    if (
        not isinstance(profile, dict)
        or profile.get("schema") != "apmx-build-interpreter/1"
        or profile.get("implementation") != "CPython"
        or profile.get("selection_verified") is not True
        or not isinstance(profile.get("version"), str)
        or not re.fullmatch(VERSION, profile["version"])
        or not isinstance(profile.get("executable_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", profile["executable_sha256"])
        or (target.startswith("macos-") and profile.get("framework") != "Python")
    ):
        raise ValueError("Missing or unsupported recorded build interpreter profile")


def source_commit(root: Path = ROOT) -> str:
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True, encoding="utf-8",
    ).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Expected immutable build source commit")
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=root, text=True, encoding="utf-8",
    )
    if status:
        raise ValueError("Native release build requires a clean committed source tree")
    return commit


def interpreter_identity() -> dict:
    actual = Path(sys._base_executable).resolve()
    selected = os.environ.get("APMX_BUILD_PYTHON")
    selected_path = Path(selected).resolve() if selected else None
    if (
        (selected_path and (not selected_path.is_file() or not actual.samefile(selected_path)))
        or (os.environ.get("GITHUB_ACTIONS") == "true" and not selected)
    ):
        raise ValueError("Python does not match the explicitly selected build interpreter")
    return {
        "schema": "apmx-build-interpreter/1",
        "implementation": platform.python_implementation(),
        "version": platform.python_version(), "build": list(platform.python_build()),
        "executable_sha256": digest(actual), "selection_verified": bool(selected),
        "framework": sysconfig.get_config_var("PYTHONFRAMEWORK") or None,
    }


def build_interpreter(target: str) -> dict:
    identity = interpreter_identity()
    if identity["implementation"] != "CPython":
        raise ValueError("Native release builds require CPython")
    if target.startswith("macos-") and identity["framework"] != "Python":
        raise ValueError(
            "macOS native builds require a selected framework Python; unsupported static "
            "install-only runtimes need their complete verified native licenses, not a generic Python LICENSE"
        )
    if not identity["selection_verified"]:
        raise ValueError("Native builds require an explicitly selected build interpreter in APMX_BUILD_PYTHON")
    return identity


def collect_licenses(bundle: Path) -> None:
    """Preserve installed notices; inventory the build-environment superset honestly."""
    destination = bundle / "LICENSES"
    destination.mkdir()
    prefix = Path(sys.base_prefix)
    python_license = next(
        (
            path for path in (
                prefix / "LICENSE.txt",
                Path(sysconfig.get_path("stdlib")) / "LICENSE.txt",
                prefix / "LICENSE",
            )
            if path.is_file()
        ),
        None,
    )
    if python_license is None:
        raise ValueError("The build interpreter's Python license could not be found")
    shutil.copyfile(python_license, destination / "Python-LICENSE.txt")
    runtime_notices = []
    for directory in (prefix / "licenses", prefix / "share/licenses"):
        if directory.is_dir():
            for path in sorted(directory.rglob("*")):
                if path.is_file():
                    relative = Path("python-runtime") / directory.relative_to(prefix) / path.relative_to(directory)
                    target = destination / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
                    runtime_notices.append(relative.as_posix())
    distributions = []
    for distribution in sorted(
        importlib.metadata.distributions(), key=lambda item: item.metadata["Name"].lower(),
    ):
        name = distribution.metadata["Name"]
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", normalized):
            raise ValueError(f"Unsafe installed distribution name: {name}")
        copied = []
        for source in distribution.files or []:
            source_path = Path(str(source))
            if not (
                source_path.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "COPYRIGHT", "NOTICE"))
                or any(part.lower() in {"licenses", "licences"} for part in source_path.parts)
            ):
                continue
            installed = Path(distribution.locate_file(source))
            if not installed.is_file():
                raise ValueError(f"Declared installed license is missing: {name}/{source}")
            relative = Path(normalized) / f"{len(copied):03d}-{source_path.name}"
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(installed, target)
            copied.append(relative.as_posix())
        metadata_license = distribution.metadata.get("License-Expression") or distribution.metadata.get("License")
        status = "files-copied" if copied else "metadata-only" if metadata_license else "not-provided"
        if status == "not-provided":
            print(f"License notice not provided by installed distribution: {name}", file=sys.stderr)
        distributions.append({
            "name": name, "version": distribution.version, "files": copied,
            "license_metadata": metadata_license, "status": status,
        })
    (destination / "manifest.json").write_text(
        json.dumps({
            "scope": "Installed build-environment distributions; a superset, not an exact bundled dependency audit",
            "python_version": platform.python_version(),
            "python_license": "Python-LICENSE.txt",
            "additional_runtime_notices": runtime_notices,
            "distributions": distributions,
        }, indent=2) + "\n",
        encoding="utf-8",
    )


def build(target: str, output: Path) -> Path:
    if native_target() != target:
        raise ValueError("Build target must match the native runner architecture")
    version = read_project(ROOT)
    validate_lock(ROOT / "uv.lock")
    validate_notice_sources()
    interpreter = build_interpreter(target)
    commit = source_commit()
    bundle = output / f"apmx-{target}"
    if bundle.exists():
        raise ValueError("Build destination already exists; use a fresh output directory")
    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
            "--distpath", str(output), "--workpath", str(output / "work"),
            str(ROOT / "build/apmx.spec"),
        ],
        cwd=ROOT,
        check=True,
    )
    (output / "apmx").rename(bundle)
    for name in ("LICENSE", "NOTICE"):
        shutil.copyfile(ROOT / name, bundle / name)
    collect_licenses(bundle)
    provenance = provision_backend(target, bundle / "libexec/apm")
    shutil.copyfile(BACKEND_PIN, bundle / "apm-backend.json")
    native_notices = collect_native_notices(bundle, target)
    (bundle / "RELEASE.json").write_text(
        json.dumps({
            "version": version, "target": target, "source_commit": commit,
            "build_interpreter": interpreter,
            "publisher_signed": False, "apple_notarized": False,
            "external_prerequisites": ["Git", "Copilot CLI", "contract-declared checker tools"],
            "test_actor": "hermetic Copilot JSONL protocol fixture, not live inference",
            "license_inventory": "LICENSES/manifest.json",
            "native_notice_inventory": NATIVE_NOTICE_MANIFEST,
            "native_notice_manifest_sha256": digest(native_notices),
            "apm_backend_pin_sha256": digest(BACKEND_PIN),
            "apm_backend": provenance,
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    return archive_bundle(bundle, output / "assets", version, target)


def output_values(**values: str) -> None:
    for key, value in values.items():
        print(f"{key}={value}")
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            for key, value in values.items():
                if "\n" in value or "\r" in value:
                    raise ValueError("Invalid multiline workflow output")
                stream.write(f"{key}={value}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate")
    validate.add_argument("--tag")
    validate.add_argument("--require-native-notices", action="store_true")
    builder = commands.add_parser("build")
    builder.add_argument("--target", choices=TARGETS, required=True)
    builder.add_argument("--output", type=Path, default=ROOT / "dist")
    provision = commands.add_parser("provision-apm")
    provision.add_argument("--target", choices=TARGETS, required=True)
    provision.add_argument("--output", type=Path, required=True)
    manifest = commands.add_parser("manifest")
    manifest.add_argument("--assets", type=Path, required=True)
    manifest.add_argument("--version", required=True)
    manifest.add_argument("--commit", required=True)
    extract = commands.add_parser("extract")
    extract.add_argument("--archive", type=Path, required=True)
    extract.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "validate":
        version = read_project(ROOT, args.tag)
        validate_lock(ROOT / "uv.lock")
        read_backend_pin()
        if args.require_native_notices:
            validate_notice_sources()
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        if args.tag:
            tagged = subprocess.check_output(
                ["git", "rev-parse", "--verify", f"refs/tags/{args.tag}^{{commit}}"],
                cwd=ROOT, text=True,
            ).strip()
            if tagged != sha:
                raise ValueError("Candidate HEAD does not match the release tag")
        matrix = json.dumps({"include": [{"target": key, "os": value} for key, value in TARGETS.items()]})
        output_values(version=version, sha=sha, matrix=matrix)
    elif args.command == "build":
        archive = build(args.target, args.output.resolve())
        output_values(archive=str(archive))
    elif args.command == "provision-apm":
        output = args.output.resolve()
        provenance = provision_backend(args.target, output)
        output_values(backend=str(output / Path(provenance["executable"]).name))
    elif args.command == "manifest":
        output_values(manifest_sha=digest(make_manifest(args.assets, args.version, args.commit)))
    else:
        verify_archive(args.archive)
        output_values(bundle=str(extract_archive(args.archive, args.destination)))


if __name__ == "__main__":
    main()
