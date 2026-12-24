"""
Download Spider Dataset

Downloads the Spider benchmark dataset directly from the official GitHub repository.
"""

import argparse
import hashlib
import shutil
import urllib.request
import zipfile
from pathlib import Path


# Official Spider dataset URLs from GitHub
SPIDER_DEV_URL = "https://raw.githubusercontent.com/taoyds/spider/master/evaluation_examples/examples/dev.json"
SPIDER_TABLES_URL = "https://raw.githubusercontent.com/taoyds/spider/master/evaluation_examples/examples/tables.json"


# Official release archive (the Google Drive link on https://yale-lily.github.io/spider), about 200 MB
SPIDER_ARCHIVE_URL = (
    "https://drive.usercontent.google.com/download?id=1403EGqzIDoHMdQF4c9Bkyl7dZLZ5Wt6J&export=download&confirm=t"
)
SPIDER_ARCHIVE_SHA256 = "00636695dabed6b5f4b8328a16b13e069a2f16591d5efcce57660669c85b121b"


def download_databases(output_dir: Path) -> bool:
    """Fetch the release archive, verify it, and extract the SQLite databases and training questions."""
    archive = output_dir / "spider_data.zip"
    if not archive.exists() and not download_file(SPIDER_ARCHIVE_URL, archive):
        return False
    with archive.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if digest != SPIDER_ARCHIVE_SHA256:
        print(f"  [ERROR] Unexpected checksum {digest}; delete {archive} and retry")
        return False
    extract_databases(archive, output_dir)
    print(f"  [OK] Databases extracted to {output_dir / 'database'}")
    return True


def extract_databases(archive: Path, output_dir: Path) -> None:
    root = output_dir.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            name = member.removeprefix("spider_data/")
            wanted = name == "train_spider.json" or (name.startswith("database/") and name.endswith(".sqlite"))
            target = (root / name).resolve()
            if not wanted or not target.is_relative_to(root):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, target.open("wb") as destination:
                shutil.copyfileobj(source, destination)


def download_file(url: str, output_path: Path) -> bool:
    """Download a file from URL."""
    try:
        print(f"Downloading: {url}")
        urllib.request.urlretrieve(url, output_path)
        size_kb = output_path.stat().st_size / 1024
        print(f"  [OK] Saved: {output_path.name} ({size_kb:.1f} KB)")
        return True
    except Exception as e:
        print(f"  [ERROR] {e}")
        return False


def main():
    """Download Spider dataset files."""
    parser = argparse.ArgumentParser(description="Download the Spider dataset")
    parser.add_argument("--databases", action="store_true",
                        help="Also download the SQLite databases needed for execution accuracy (~200 MB)")
    args = parser.parse_args()

    # Setup output directory
    script_dir = Path(__file__).parent
    output_dir = script_dir / "spider"
    output_dir.mkdir(parents=True, exist_ok=True)
    
    print("\n" + "=" * 50)
    print("Spider Dataset Download")
    print("=" * 50 + "\n")
    
    # Download files
    dev_path = output_dir / "dev.json"
    tables_path = output_dir / "tables.json"
    
    success = True
    success &= download_file(SPIDER_DEV_URL, dev_path)
    success &= download_file(SPIDER_TABLES_URL, tables_path)
    
    if args.databases:
        success &= download_databases(output_dir)

    if success:
        # Verify downloads
        import json
        with open(dev_path) as f:
            dev_count = len(json.load(f))
        with open(tables_path) as f:
            tables_count = len(json.load(f))
        
        print("\n" + "=" * 50)
        print("Download Complete!")
        print(f"  - dev.json: {dev_count} examples")
        print(f"  - tables.json: {tables_count} database schemas")
        print("=" * 50 + "\n")
    else:
        print("\n[ERROR] Download failed. Please check your internet connection.")
        return 1
    
    return 0


if __name__ == "__main__":
    exit(main())
