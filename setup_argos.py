"""Explicit, checksum-pinned model setup. Never called during compilation."""

import argparse
import hashlib
import json
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

import requests
from dotenv import load_dotenv

from src.translation import PROJECT_ROOT, TranslationError, packages_dir, translation_status


def install_model(archive_path, entry, destination):
    digest = hashlib.sha256()
    with archive_path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != entry["sha256"]:
        raise ValueError(f"Checksum mismatch for {entry['filename']}; nothing was installed")
    name = f"{entry['from_code']}_{entry['to_code']}"
    target = destination / name
    if target.exists():
        marker = target / ".archive-sha256"
        if marker.is_file() and marker.read_text().strip() == entry["sha256"]:
            return
        raise ValueError(f"Model directory already exists: {target}. Inspect it or use a different ARGOS_PACKAGES_DIR; setup will not overwrite it.")
    with tempfile.TemporaryDirectory(prefix=".install-", dir=destination) as temporary:
        staging = Path(temporary)
        with zipfile.ZipFile(archive_path) as archive:
            total = 0
            seen = set()
            for info in archive.infolist():
                path = PurePosixPath(info.filename)
                if (
                    path.is_absolute() or "\\" in info.filename
                    or any(p in (".", "..") or ":" in p for p in path.parts)
                    or not path.parts or path.parts[0] != name
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or info.filename.casefold() in seen
                ):
                    raise ValueError("Unsafe or unexpected model archive layout")
                seen.add(info.filename.casefold())
                total += info.file_size
                if total > 1024 * 1024 * 1024:
                    raise ValueError("Model archive is larger than expected")
            archive.extractall(staging)
        model = staging / name
        metadata = json.loads((model / "metadata.json").read_text(encoding="utf-8"))
        if any(str(metadata.get(k)) != str(entry[k]) for k in ("from_code", "to_code", "package_version")):
            raise ValueError("Model metadata does not match its pinned direction/version")
        if not (model / "model/model.bin").is_file() or not (model / "sentencepiece.model").is_file():
            raise ValueError("Model archive is incomplete")
        (model / ".archive-sha256").write_text(entry["sha256"], encoding="ascii")
        model.replace(target)


def main(argv=None):
    load_dotenv(PROJECT_ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--download", action="store_true", help="Explicitly download and install both pinned v1 model packages")
    action.add_argument("--from-dir", type=Path, help="Install the two pinned .argosmodel files from a local folder (offline)")
    action.add_argument("--check", action="store_true", help="Report readiness without downloading anything")
    args = parser.parse_args(argv)
    if args.check:
        status = translation_status()
        print(json.dumps(status, ensure_ascii=True, indent=2))
        return 0 if all(d["ready"] for d in status["directions"].values()) else 1
    destination = packages_dir()
    destination.mkdir(parents=True, exist_ok=True)
    entries = json.loads((PROJECT_ROOT / "config/argos-models.json").read_text(encoding="utf-8"))["models"]
    try:
        with tempfile.TemporaryDirectory(prefix=".downloads-", dir=destination) as temporary:
            for entry in entries:
                archive = args.from_dir / entry["filename"] if args.from_dir else Path(temporary) / entry["filename"]
                if args.download:
                    print(f"Downloading {entry['filename']}", flush=True)
                    with requests.get(entry["url"], headers={"User-Agent": "Mozilla/5.0"}, stream=True, timeout=90) as response:
                        response.raise_for_status()
                        downloaded = 0
                        with archive.open("wb") as output:
                            for chunk in response.iter_content(1024 * 1024):
                                downloaded += len(chunk)
                                if downloaded > 512 * 1024 * 1024:
                                    raise ValueError("Model download exceeds the setup limit")
                                output.write(chunk)
                install_model(archive, entry, destination)
                print(f"Installed/verified {entry['from_code']}->{entry['to_code']} v{entry['package_version']}")
    except (OSError, ValueError, zipfile.BadZipFile, requests.RequestException, TranslationError) as exc:
        parser.exit(1, f"Model setup failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
