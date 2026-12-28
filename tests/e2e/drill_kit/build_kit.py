#!/usr/bin/env python3
"""Build the v1.0 release-drill archive (#476, #474; owner decisions 2026-11-02).

One test archive with the default label prefix and two repositories:

- ``photos``    — its password is SPLIT 2-of-3 into share cards, set in its
                  own ``[repos.photos]`` table (#587);
- ``documents`` — an ordinary password, with a password card.

The corpus (corpus.py) is fixed and non-personal: generated from ``--seed``,
so every build has the same files.  It holds the names, links, modes,
folders and file sizes that restores get wrong (#834); ``--profile windows``
(the default) keeps to names NTFS can store, ``--profile posix`` adds the
rest.

The kit has the shape of an owner's real archive (#1223):

- the first backup goes onto the first burn session's disc;
- the META disc is built then, from the drill config and catalog (owner
  decision Q19), and labelled ``LCSAS_META`` (#588).  It is the release's
  META disc, kept while later discs are burned, so it holds only the
  first snapshot;
- the second backup goes onto the second session's disc, the newest data
  disc.  It is the backup a restore must bring back, and manifest.json
  is written from the corpus as that backup saw it;
- a third backup is made and never staged, as a nightly backup after the
  last burn: it is on no disc.

So a restore that takes "latest" from the META disc's copy, not from the
newest data disc, brings back the first backup and fails
verify_restore.py.  The third backup is on no disc, so no restore can
bring it back.

It drives the real CLI (``python3 -m lcsas`` from ``--project-root``) the
way an owner would: rustic init/backup, ``init``, ``repo add``,
``password split``, ``password card``, ``scan``, ``stage --media CD700``;
``meta build`` + ``meta verify --strict`` and xorriso for the META ISO;
then a second rustic backup, ``scan`` and ``stage``; ``estate card``; and
the third rustic backup.

``--real-media`` (#473, recovery/docs/PHYSICAL_DISC_VALIDATION.txt) stops
after the first burn session: one backup, staged on ``--media`` and NOT
recorded as burned, for ``lcsas burn`` to write to a real disc; no META
disc, no second or third backup, and manifest.json from that one backup.
Not yet run against a real writer: unvalidated until the next physical
drill.  ``--fill PERCENT`` (with ``--real-media`` only) adds files until
the backup takes that much of the disc's room for packs, so the drill
burns, reads and damages a full disc.

Everything lands in ``--workdir``, which must be OUTSIDE this checkout: it
holds passwords and share cards, and the repo is public (HANDOFF rule 1).
Build from a clean worktree of the rc being drilled and run it under the
lab's build lock; see README.md.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))

import corpus  # noqa: E402  (tests/e2e/drill_kit/corpus.py)

SPLIT_K, SPLIT_N = 2, 3

# The documents password starts with a letter that is not ASCII (#1223):
# #476 restores with one, typed and through LCSAS_PASSWORD, since wine
# cannot check restore.bat's code page switch for it (#1062).  Written as
# an escape so no editor can change its form.  photos stays ASCII: its
# password is split into share cards.
DOCUMENTS_PASSWORD_PREFIX = "J\u00fcrgen-"


def new_password(repo: str) -> str:
    """A new random password for *repo*."""
    if repo == "documents":
        return DOCUMENTS_PASSWORD_PREFIX + secrets.token_urlsafe(16)
    return secrets.token_urlsafe(32)


def log(msg: str) -> None:
    print(f"[drill-kit] {msg}", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    log("$ " + " ".join("<script>" if "\n" in a else a for a in cmd))
    return subprocess.run(cmd, check=True, **kw)


# `lcsas burn` without a disc writer: burn_session(skip_burn=True) records
# each volume of the session VERIFIED with a disc at the default location,
# as the test fixtures do (tests/e2e/fixture_lib.py burn_to_isos).  A
# snapshot goes on a disc only when its packs are on burned discs or on that
# session's own discs, so the first session must be "burned" before the
# second is staged, or the second session's discs would carry no snapshot.
_MARK_BURNED = """
import argparse, sys
from lcsas.burn.orchestrator import BurnOrchestrator
from lcsas.cli.common import _load_config_opt, _open_catalog
from lcsas.ecc.dvdisaster import SubprocessDVDisasterRunner
from lcsas.iso.xorriso import SubprocessXorrisoRunner
args = argparse.Namespace(config=sys.argv[1], db=None)
config = _load_config_opt(args)
with _open_catalog(args, config) as conn:
    orch = BurnOrchestrator(
        config, conn,
        SubprocessXorrisoRunner(tmpdir=config.staging_path),
        SubprocessDVDisasterRunner(tmpdir=config.staging_path),
    )
    receipts = orch.burn_session(
        "latest", location=config.default_location, skip_burn=True,
        interactive=False,
    )
print("recorded as burned (no disc written):",
      ", ".join(r.volume_label for r in receipts))
"""


def use_small_corpus() -> None:
    """--small: a few small bulk files instead of ~670 MiB of them, for a
    quick local check of the kit.  The big file (over 100 MB) stays."""
    corpus.CORPUS = tuple((repo, n_text, 2, corpus.MiB)
                          for repo, n_text, _n, _size in corpus.CORPUS)
    corpus.ADDED = tuple((repo, 1, corpus.MiB) for repo, _n, _s in corpus.ADDED)


#: --fill at most: rustic adds a little to the files' own bytes, and all
#: the packs must go on one disc.
MAX_FILL = 98


def pack_room(usable_bytes: int, reserve_bytes: int) -> int:
    """The bytes of packs one disc takes: what the media type leaves for
    data after the ECC, less the metadata reserve."""
    return usable_bytes - reserve_bytes


def fill_bytes(percent: float, room: int, have: int) -> int:
    """How many bytes to add to a corpus of *have* bytes so that it takes
    *percent* of *room*.  ValueError when it already takes more."""
    want = int(room * percent / 100)
    if want < have:
        raise ValueError(
            f"the corpus alone is {have:,} bytes, more than {percent:g}% of "
            f"the {room:,} bytes one disc takes")
    return want - have


def media_pack_room(root: Path, media: str) -> int:
    """``pack_room`` of *media* with the default metadata reserve (the
    drill config sets no other), from the code under *root*."""
    sys.path.insert(0, str(root / "src"))
    from lcsas.config.media import MediaType
    from lcsas.config.settings import LCSASConfig

    reserve = LCSASConfig.__dataclass_fields__["metadata_reserve_bytes"].default
    return pack_room(MediaType[media].usable_bytes, reserve)


def write_config(work: Path) -> Path:
    cfg = work / "drill.toml"
    repos = []
    for repo, *_ in corpus.CORPUS:
        repos += [
            f"[repos.{repo}]",
            f'mirror_path = "{work / "mirror" / repo}"',
            f'password_file = "{work / "secrets" / f"{repo}.pw"}"',
        ]
        if repo == "photos":
            repos += [
                "split = true",
                f"split_threshold = {SPLIT_K}",
                f"split_shares = {SPLIT_N}",
            ]
        repos.append("")
    cfg.write_text("\n".join([
        "# LCSAS release-drill archive: TEST DATA ONLY (tests/e2e/drill_kit).",
        "[paths]",
        f'mirror_base = "{work / "mirror"}"',
        f'staging = "{work / "staging"}"',
        f'catalog = "{work / "catalog.db"}"',
        "",
        "[defaults]",
        'media_type = "CD700"',
        'label_prefix = "LCSAS"',
        'location = "Drill_Shelf"',
        # #1322: no extra copies: the second session's disc would hold the
        # first session's packs too, and the drill is about changing discs.
        "fill_last_volume = false",
        "",
        "[survivability]",
        'archive_owner = "the drill organiser (this is a TEST archive)"',
        'archive_description = "Test files for an LCSAS restore drill: '
        'no personal data"',
        'password_hints = "For this drill, the cards you need were handed '
        'to you with the discs."',
        'technical_contact = "The person running this drill"',
        "",
        *repos,
    ]))
    return cfg


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workdir", type=Path, required=True,
                    help="Empty directory OUTSIDE this checkout.")
    ap.add_argument("--project-root", type=Path, default=REPO_ROOT,
                    help="Checkout whose code builds the discs "
                         "(default: the one holding this script).")
    ap.add_argument("--seed", default="lcsas-drill-v1",
                    help="Corpus seed (default: %(default)s).")
    ap.add_argument("--media", default="CD700")
    ap.add_argument("--profile", choices=corpus.PROFILES, default="windows",
                    help="windows (default): names NTFS can store, for the "
                         "Windows drills; posix: also the names, links and "
                         "long path only Linux/macOS can hold.")
    ap.add_argument("--real-media", action="store_true",
                    help="For #473 (PHYSICAL_DISC_VALIDATION.txt): stop "
                         "after one backup staged on --media, NOT recorded "
                         "as burned, for `lcsas burn` to write to a real "
                         "disc. No META disc, no second or third backup. "
                         "Unvalidated until the next physical drill.")
    ap.add_argument("--fill", type=float, metavar="PERCENT",
                    help="With --real-media only: add test files until the "
                         "backup takes PERCENT of the room for packs on one "
                         f"disc of --media (at most {MAX_FILL}), so the "
                         "drill uses a full disc.")
    ap.add_argument("--small", action="store_true",
                    help="Few small bulk files (the big file stays): a quick "
                         "local check of the kit, not a drill kit.")
    args = ap.parse_args()
    if args.fill is not None:
        if not args.real_media:
            ap.error("--fill needs --real-media")
        if not 0 < args.fill <= MAX_FILL:
            ap.error(f"--fill must be more than 0 and at most {MAX_FILL}")

    work = args.workdir.resolve()
    root = args.project_root.resolve()
    if work == root or work.is_relative_to(root) or work.is_relative_to(REPO_ROOT):
        sys.exit("refusing: --workdir must be outside the checkout "
                 "(it will hold passwords and share cards; the repo is public)")
    if work.exists() and any(work.iterdir()):
        sys.exit(f"refusing: {work} is not empty")
    for tool in ("rustic", "xorriso", "dvdisaster"):
        if shutil.which(tool) is None:
            sys.exit(f"missing tool: {tool}")

    env = {**os.environ, "PYTHONPATH": str(root / "src")}

    def lcsas(*a: str) -> None:
        run([sys.executable, "-m", "lcsas", "--config", str(cfg), *a],
            env=env, cwd=work)

    def rustic_env(repo: str) -> dict[str, str]:
        return {**os.environ, "RUSTIC_REPOSITORY": str(work / "mirror" / repo),
                "RUSTIC_PASSWORD_FILE": str(work / "secrets" / f"{repo}.pw")}

    def backup(src: Path) -> None:
        for repo, *_ in corpus.CORPUS:
            # --as-path/--host: the snapshot says /photos on host "drill",
            # not the lab's path and hostname.
            run(["rustic", "backup", str(src / repo),
                 "--as-path", f"/{repo}", "--host", "drill"],
                env=rustic_env(repo))

    def stage(mark_burned: bool = True) -> list[Path]:
        """One burn session: `lcsas stage`, then record its volumes as
        burned (no disc is written) unless *mark_burned* is False, for a
        real burn.  Returns its ISOs."""
        before = set((work / "staging").rglob("*.iso"))
        lcsas("stage", "--media", args.media)
        new = sorted(set((work / "staging").rglob("*.iso")) - before,
                     key=lambda p: p.name)
        if not new:
            sys.exit("stage produced no ISO")
        if mark_burned:
            run([sys.executable, "-c", _MARK_BURNED, str(cfg)], env=env,
                cwd=work)
        return new

    log(f"workdir {work}; code from {root}")
    for sub in ("corpus", "mirror", "staging", "secrets", "cards", "iso"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    os.chmod(work / "secrets", 0o700)
    os.chmod(work / "cards", 0o700)

    log(f"1. corpus (profile {args.profile})")
    if args.small:
        use_small_corpus()
    src = work / "corpus"
    corpus.build_corpus(src, args.seed, args.profile)
    if args.fill is not None:
        room = media_pack_room(root, args.media)
        try:
            extra = fill_bytes(args.fill, room, corpus.corpus_bytes(src))
        except ValueError as exc:
            sys.exit(f"--fill {args.fill:g}: {exc}")
        log(f"   filling to {args.fill:g}% of {room:,} bytes of packs: "
            f"{extra:,} bytes more")
        corpus.write_fill(src, args.seed, extra)
    first = corpus.scan_sets(src)
    log(f"   {sum(len(v) for v in first.values())} items")

    log("2. passwords, rustic repositories, first backup")
    for repo, *_ in corpus.CORPUS:
        pw = work / "secrets" / f"{repo}.pw"
        pw.write_text(new_password(repo) + "\n", encoding="utf-8")
        os.chmod(pw, 0o600)
        run(["rustic", "init"], env=rustic_env(repo))
    backup(src)

    log("3. catalog, repositories, split, cards")
    cfg = write_config(work)
    lcsas("init")
    for repo, *_ in corpus.CORPUS:
        lcsas("repo", "add", repo, str(work / "mirror" / repo))
    lcsas("password", "split", "--repo", "photos",
          "--output", str(work / "cards" / "photos-shares"))
    lcsas("password", "card", "--repo", "documents",
          "--output", str(work / "cards" / "documents-password-card.txt"))
    lcsas("scan")

    log(f"4. first burn session: stage the data discs ({args.media})")
    first_isos = stage(mark_burned=not args.real_media)
    if args.fill is not None and len(first_isos) != 1:
        sys.exit(f"--fill {args.fill:g}: the backup went on "
                 f"{len(first_isos)} discs, not one; use a lower percentage")
    if args.real_media:
        return real_media_done(work, cfg, src, first, args, first_isos)

    # The release's META disc, built before the second backup (#1223): it
    # holds only the first snapshot (a META disc copies the snapshots on
    # burned discs, #1176), as an owner's META disc is older than the
    # data discs burned after it.
    log("5. META disc (from the drill config and catalog), "
        "older than the newest data disc")
    meta = work / "meta-tree"
    lcsas("meta", "build", "--project-root", str(root), "--output", str(meta))
    lcsas("meta", "verify", "--strict", str(meta))
    run(["xorriso", "-as", "mkisofs", "-r", "-J", "-joliet-long",
         "-iso-level", "3", "-V", "LCSAS_META",
         "-o", str(work / "iso" / "LCSAS_META.iso"), str(meta)])

    log("6. change the corpus, second backup, second burn session")
    corpus.change_corpus(src, args.seed)
    backup(src)
    lcsas("scan")
    second_isos = stage()
    if any(i.name in {f.name for f in first_isos} for i in second_isos):
        sys.exit("the second session reused a disc label of the first")
    isos = first_isos + second_isos
    for iso in isos:
        shutil.copy2(iso, work / "iso" / iso.name)
    log(f"   {len(first_isos)} + {len(second_isos)} data disc(s): "
        f"{', '.join(i.name for i in isos)}")

    # Before the third backup changes the corpus: the second backup, on
    # the newest data disc, is the one a restore must bring back.
    log("7. manifest (from the corpus as the second backup saw it)")
    manifest = corpus.make_manifest(src, first, profile=args.profile,
                                    seed=args.seed)
    corpus.write_manifest(work / "manifest.json", manifest)

    log("8. estate card")
    lcsas("estate", "card", "--output", str(work / "cards" / "estate-card.txt"))

    # A nightly backup after the last burn: in the mirror, on no disc.
    # Never scanned or staged.
    log("9. a third backup, never staged (on no disc)")
    corpus.change_after_last_burn(src)
    backup(src)

    shares = sorted((work / "cards" / "photos-shares").glob("*-card.txt"))
    log("done.")
    print(f"\nDiscs (insert as virtual CD media): {work / 'iso'}")
    for iso in sorted((work / "iso").glob("*.iso")):
        print(f"  {iso.name}")
    print("Hand the stand-in (#474) these printouts, and nothing else:")
    print(f"  {work / 'cards' / 'estate-card.txt'}")
    print(f"    (it counts the {len(isos)} data discs; the meta disc comes with them)")
    for card in shares[:SPLIT_K]:
        print(f"  {card}")
    print(f"  {work / 'cards' / 'documents-password-card.txt'}")
    print(f"    (write the password from {work / 'secrets' / 'documents.pw'} "
          "into its box.  It starts with \"Jurgen-\" spelt with a "
          "u-umlaut (U+00FC) for the u: write that letter, not u or ue)")
    print("Check a restore with:")
    print(f"  python3 {HERE / 'verify_restore.py'} {work / 'manifest.json'} "
          "<restored dir>")
    return 0


def real_media_done(work: Path, cfg: Path, src: Path,
                    first: dict[str, dict[str, dict]],
                    args: argparse.Namespace, isos: list[Path]) -> int:
    """--real-media: write the manifest of the one backup and say what to
    do next (recovery/docs/PHYSICAL_DISC_VALIDATION.txt)."""
    log("5. manifest (from the corpus as the one backup saw it)")
    corpus.write_manifest(work / "manifest.json", corpus.make_manifest(
        src, first, profile=args.profile, seed=args.seed))
    log("done (--real-media: staged, not burned).")
    print(f"\nStaged for a real burn ({args.media}): "
          f"{', '.join(i.name for i in isos)}")
    print("Next, as recovery/docs/PHYSICAL_DISC_VALIDATION.txt says "
          "(unvalidated until the next physical drill):")
    print(f"  lcsas --config {cfg} burn --session latest")
    print("  then the rest of its STEP 2: two more copies to damage, and "
          "the META disc")
    print("Check each restore with:")
    print(f"  python3 {HERE / 'verify_restore.py'} {work / 'manifest.json'} "
          "<restored dir>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
