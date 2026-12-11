import argparse
from datetime import datetime, timezone
from pathlib import Path

from config import cfg

from .storage import Database


def main():
    parser = argparse.ArgumentParser(description="Снимок базы Resell Manager")
    parser.add_argument("command", choices=["backup"])
    parser.add_argument("mode", choices=["live", "dry"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    source = Path(cfg.db_path).parent / "resell" / f"{args.mode}.db"
    if not source.is_file():
        parser.error(f"База {source} не найдена")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    destination = args.directory / f"resell-{args.mode}-{stamp}.db"
    Database(source).backup(destination)
    print(destination)


if __name__ == "__main__":
    main()
