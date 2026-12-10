"""Import item icons (texture packs) from NEI item panel dumps.

Usage:
  uv run python import_icons.py "<game dir>/dumps" --pack <name> [--base]
      Import one texture pack. Dump it with the game in Chinese, the same mods,
      and only the resource pack changed. --base (implied for the first import)
      also makes this dump the item list every pack is matched against; do it
      after a modpack update. Other packs are kept and re-matched.
  uv run python import_icons.py --list
  uv run python import_icons.py --default <name>     pack shown to new visitors
  uv run python import_icons.py --rename <old> <new>
  uv run python import_icons.py --remove <name>

The dump directory must hold itempanel.csv (CSV mode) and itempanel_icons/
(PNG mode), both dumped one after the other without touching the item panel.
NEI names each PNG after the item's display name, so the icons are matched to
the CSV rows by replaying NEI's naming: illegal characters become "_", and a
name already taken (case-insensitively, as on Windows) gets "_2", "_3", ...
A few items change their name between the two dumps; those leftovers are
paired with the remaining files by text similarity.

Layout: <data_dir>/icons/<version>/<pack>/<row>.png plus <version>/index.json
(rows of the base dump, the pack list, base and default pack), and
icons/current.txt naming the live version. Every change writes a new version
(other packs are hard-linked into it, so this is quick and takes no space) and
deletes the old one: icon URLs carry the version and are cached for good.
A pack without an icon for some row falls back to the base pack's icon.
"""

import argparse
import csv
import difflib
import json
import os
import shutil
import sys
import time
import tomllib
from pathlib import Path

from accounts import NAME_RULE, valid_name

BASE_DIR = Path(__file__).resolve().parent
ILLEGAL = {34, 60, 62, 124, 58, 42, 63, 92, 47, *range(32)}  # NEI GuiItemIconDumper
LEGACY_PACK = "default"  # icons imported before texture packs existed


def clean_file_name(name: str) -> str:
    return "".join("_" if ord(c) in ILLEGAL else c for c in name)


def data_dir() -> Path:
    """Same rule as the backend: data_dir from the config, relative to backend/."""
    cfg_path = Path(os.environ.get("AEWEB_CONFIG") or BASE_DIR / "config.toml")
    cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    path = Path(cfg.get("data_dir", "data"))
    return path if path.is_absolute() else BASE_DIR / path


def read_dump(dump: Path) -> tuple[list[dict], dict[int, Path]]:
    """CSV rows of the dump and, per row number, its icon file."""
    icon_dir = dump / "itempanel_icons"
    with (dump / "itempanel.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    files = {p.name.lower(): p for p in icon_dir.iterdir() if p.suffix.lower() == ".png"}
    print(f"{len(rows)} CSV rows, {len(files)} icon files")

    used: set[str] = set()
    matched: dict[int, Path] = {}
    unmatched_rows: list[int] = []
    for i, row in enumerate(rows):
        base = clean_file_name(row["Display Name"])
        name, n = f"{base}.png", 2
        while name.lower() in used:
            name, n = f"{base}_{n}.png", n + 1
        used.add(name.lower())
        if name.lower() in files:
            matched[i] = files[name.lower()]
        else:
            unmatched_rows.append(i)

    leftovers = [files[k] for k in files if k not in used]
    for i in unmatched_rows:
        if not leftovers:
            break
        target = clean_file_name(rows[i]["Display Name"])
        best = max(leftovers, key=lambda p: difflib.SequenceMatcher(None, target, p.stem).ratio())
        matched[i] = best
        leftovers.remove(best)
        print(f"  paired by similarity: {rows[i]['Item Name']}:{rows[i]['Item meta']} -> {best.name}")
    print(f"matched {len(matched)} / {len(rows)}, {len(leftovers)} icon files left unused")
    return rows, matched


def row_keys(rows: list[list]) -> list[tuple]:
    """(registry name, meta, display name, n-th occurrence): the same item in any dump."""
    seen: dict[tuple, int] = {}
    keys = []
    for name, meta, display, *_ in rows:
        base = (name, str(meta), display)
        seen[base] = seen.get(base, 0) + 1
        keys.append((*base, seen[base]))
    return keys


class Store:
    """The live icon version: index rows, packs and where each pack's files are."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.version = None
        self.rows: list[list] = []
        self.packs: list[str] = []
        self.base = self.default = None
        current = root / "current.txt"
        if not current.exists():
            return
        self.version = current.read_text(encoding="utf-8").strip()
        index = json.loads((root / self.version / "index.json").read_text(encoding="utf-8"))
        self.rows = index["rows"]
        self.packs = index.get("packs") or [LEGACY_PACK]
        self.base = index.get("base") or self.packs[0]
        self.default = index.get("default") or self.base
        self.legacy = "packs" not in index  # files sit right in the version folder

    def pack_dir(self, pack: str) -> Path:
        version_dir = self.root / self.version
        return version_dir if self.legacy else version_dir / pack

    def write(self, rows: list[list], packs: dict[str, dict[int, Path]], base: str, default: str) -> None:
        """Writes a new version from per-pack {row: source file} and makes it live."""
        version = time.strftime("%Y%m%d%H%M%S")
        while (self.root / version).exists() or version == self.version:
            time.sleep(1)
            version = time.strftime("%Y%m%d%H%M%S")
        target = self.root / version
        for pack, files in packs.items():
            pack_dir = target / pack
            pack_dir.mkdir(parents=True)
            for row, src in files.items():
                dst = pack_dir / f"{row}.png"
                try:
                    os.link(src, dst)  # unchanged files: hard link, no copy
                except OSError:
                    shutil.copyfile(src, dst)
        order = [default] + [p for p in packs if p != default]  # the page lists them in this order
        (target / "index.json").write_text(json.dumps(
            {"version": version, "rows": rows, "packs": order, "base": base, "default": default},
            ensure_ascii=False), encoding="utf-8")
        (self.root / "current.txt").write_text(version, encoding="utf-8")
        for old in self.root.iterdir():  # drop earlier versions
            if old.is_dir() and old.name != version:
                shutil.rmtree(old)
        print(f"icons written to {target}")
        print(f"packs: {', '.join(order)} (base {base}, default {default})")

    def pack_files(self, pack: str, row_map: dict[int, int] | None = None) -> dict[int, Path]:
        """Files of an existing pack, renumbered through row_map (old row -> new row)."""
        out = {}
        folder = self.pack_dir(pack)
        for row in range(len(self.rows)):
            src = folder / f"{row}.png"
            if not src.exists():
                continue
            new = row if row_map is None else row_map.get(row)
            if new is not None:
                out[new] = src
        return out


def import_pack(store: Store, dump: Path, pack: str, as_base: bool) -> None:
    rows, matched = read_dump(dump)
    dump_rows = [[r["Item Name"], r["Item meta"], r["Display Name"]] for r in rows]
    if as_base or not store.version:
        new_rows = [[*r, i if i in matched else None] for i, r in enumerate(dump_rows)]
        new_index = {k: i for i, k in enumerate(row_keys(new_rows))}
        old_to_new = {i: new_index[k] for i, k in enumerate(row_keys(store.rows)) if k in new_index}
        packs = {pack: matched}
        for other in store.packs:
            if other != pack:
                packs[other] = store.pack_files(other, old_to_new)
                print(f"  kept {other}: {len(packs[other])} icons re-matched")
        # icons from before texture packs are kept as LEGACY_PACK, but not as the default
        keep = store.version and not store.legacy and store.default in packs
        default = store.default if keep else pack
        store.write(new_rows, packs, pack, default)
        return

    index = {k: i for i, k in enumerate(row_keys(store.rows))}
    files, missed = {}, 0
    for i, key in enumerate(row_keys(dump_rows)):
        if i not in matched:
            continue
        if key in index:
            files[index[key]] = matched[i]
        else:
            missed += 1
    print(f"{pack}: {len(files)} / {len(store.rows)} items of the base have an icon "
          f"({missed} dumped items are not in the base; the rest use the base pack's icon)")
    if len(files) < len(store.rows) // 2:
        print("  fewer than half matched: was the game in Chinese, with the same mods as the base dump?")
    packs = {p: store.pack_files(p) for p in store.packs}
    packs[pack] = files
    store.write(store.rows, packs, store.base, store.default)


def main() -> None:
    parser = argparse.ArgumentParser(description="Import item icons (texture packs) from NEI dumps.",
                                     usage=__doc__.split("\n\n")[1])
    parser.add_argument("dump", nargs="?", type=Path)
    parser.add_argument("--pack")
    parser.add_argument("--base", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--default")
    parser.add_argument("--rename", nargs=2, metavar=("OLD", "NEW"))
    parser.add_argument("--remove")
    args = parser.parse_args()

    store = Store(data_dir() / "icons")
    store.root.mkdir(parents=True, exist_ok=True)
    if args.dump:
        if not args.pack:
            sys.exit("give the pack a name: --pack <name>")
        if not valid_name(args.pack):
            sys.exit(f"bad pack name: {NAME_RULE}")
        import_pack(store, args.dump, args.pack, args.base)
        return
    if not store.version:
        sys.exit("no icons imported yet")
    if args.list:
        print(f"version {store.version}")
        for p in store.packs:
            marks = [m for m, on in (("base", p == store.base), ("default", p == store.default)) if on]
            print(f"  {p}{'  (' + ', '.join(marks) + ')' if marks else ''}")
        return
    packs = {p: store.pack_files(p) for p in store.packs}
    base, default = store.base, store.default
    if args.default:
        if args.default not in packs:
            sys.exit(f"no pack named {args.default}")
        default = args.default
    elif args.rename:
        old, new = args.rename
        if old not in packs:
            sys.exit(f"no pack named {old}")
        if not valid_name(new) or new in packs:
            sys.exit(f"bad or taken pack name: {NAME_RULE}")
        packs = {new if p == old else p: f for p, f in packs.items()}
        base = new if base == old else base
        default = new if default == old else default
    elif args.remove:
        if args.remove not in packs:
            sys.exit(f"no pack named {args.remove}")
        if args.remove == base:
            sys.exit("the base pack cannot be removed: import another pack with --base first")
        del packs[args.remove]
        default = base if default == args.remove else default
    else:
        parser.print_usage()
        return
    store.write(store.rows, packs, base, default)


if __name__ == "__main__":
    main()
