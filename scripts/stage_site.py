"""Stage the public site bundle into site/dist for Qoder Sites publishing.

Copies the static bundle only. Refuses to stage when the snapshot carries the account
number or secret-looking strings. Publishing itself happens in the separate "Publish
desk site" automation, never inside a trading run.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from desk_common import MissingData, read_text
from load_config import load_config
from tracking_snapshot import SITE_DIR

FILES = (
    "index.html", "app.js", "style.css", "snapshot.json", "manifest.webmanifest",
    "icon-180.png", "icon-192.png", "icon-512.png",
    "fonts/dm-sans.woff2", "fonts/source-serif-4-roman.woff2",
    "fonts/ibm-plex-mono-400.woff2", "fonts/ibm-plex-mono-500.woff2",
    "fonts/OFL-DM-Sans.txt", "fonts/OFL-Source-Serif-4.txt", "fonts/OFL-IBM-Plex-Mono.txt",
    "assets/moomoo-logo.svg", "assets/qoder-logo.png",
)
FORBIDDEN = ("webhook", "token", "secret", "acc_id", "authorization")


def stage(site_dir: Path = SITE_DIR, dist_dir: Path | None = None) -> Path:
    site = Path(site_dir)
    dist = Path(dist_dir) if dist_dir else site / "dist"
    missing = [name for name in FILES if not (site / name).is_file()]
    if missing:
        raise MissingData(f"site files missing: {', '.join(missing)}")
    snapshot = read_text(site / "snapshot.json")
    account_id = load_config().account_id
    if account_id and account_id != "unconfirmed" and account_id in snapshot:
        raise MissingData("snapshot names the competition account")
    lowered = snapshot.lower()
    leaked = [word for word in FORBIDDEN if word in lowered]
    if leaked:
        raise MissingData(f"snapshot carries secret-looking text: {', '.join(leaked)}")
    for name in FILES:
        target = dist / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(site / name, target)
    return dist


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site-dir", default=str(SITE_DIR))
    p.add_argument("--dist-dir", default=None)
    args = p.parse_args(argv)
    try:
        print(stage(Path(args.site_dir), Path(args.dist_dir) if args.dist_dir else None))
    except MissingData as exc:
        print(f"refused: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
