"""``lcsas password``: split, unsplit, combine, verify, card.

The card text itself is in :mod:`lcsas.cli.main`.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from lcsas.cli.common import (
    _confirm,
    _load_config_opt,
    _log_no_config,
    _open_catalog,
    _resolve_db_path,
    _typed_globals,
    estate_card_reminder,
)
from lcsas.exceptions import InputError
from lcsas.log import get_logger, log_to_stderr

if TYPE_CHECKING:
    from lcsas.config.settings import LCSASConfig
    from lcsas.config.table_join import TableJoin
    from lcsas.db.models import Repository
    from lcsas.db.password_state import Split, SplitDate

logger = get_logger()


def _write_private_file(path: Path, data: bytes) -> None:
    """Write *data* to *path* with owner-only (0600) permissions, TOCTOU-safe.

    The file is created with ``O_CREAT | O_EXCL`` and mode 0600 so it is never
    even briefly readable by other accounts (mirrors ``db/connection.py``).  An
    existing file is a hard error rather than a silent overwrite — share files
    are sensitive and clobbering them could destroy the only copy.
    """
    if path.is_dir():
        raise InputError(f"{path} is a folder: give the file's name too, for "
                         f"example {path / 'password-card.txt'}.")
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise InputError(
            f"{path} already exists, and a file with a password, a card or a "
            f"share is never overwritten. Move the old one away (destroy it "
            f"if it is out of date), or give another name.") from None
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _read_password_file(path: Path) -> bytes:
    """The password in *path*: its first line, as rustic reads it (#641).

    The same rule as tiers 1 and 3 (``read_password_file`` in the tier-3
    reader), so a card or split never carries a password the readers
    disagree on.  Lines after the first are not part of the password;
    ``validate_config`` warns about them.
    """
    from lcsas.restore.restic_fallback import read_password_file

    return read_password_file(path)


def cmd_key_card(args: argparse.Namespace) -> int:
    """Print (or check) a paper password card for an archive whose password is not split."""
    # The card text is frozen in main.py; imported here, not at the top,
    # because main.py imports this module.
    from lcsas.cli.main import _check_code, _recovery_card_text

    # ── Check mode: recompute the check code from a typed password file ───
    if args.check is not None:
        if args.code is None:
            logger.error("--check requires --code (the code printed on the card).")
            return 1
        check_file: Path = args.check
        if not check_file.exists():
            logger.error("Password file does not exist: %s", check_file)
            return 1
        # The one password-file rule (#641): the first line, as rustic reads it.
        password = _read_password_file(check_file)
        computed = _check_code(password)
        expected = args.code.strip().lower()
        if computed == expected:
            print(f"MATCH: {computed}")
            return 0
        print(f"MISMATCH: typed file -> {computed}, card -> {expected}")
        return 1

    if args.code is not None:
        logger.error("--code is only valid with --check (check mode).")
        return 1

    # ── Render mode ──────────────────────────────────────────────────────
    from datetime import date


    config = _load_config_opt(args)
    if config is None:
        _log_no_config("password card")
        return 1
    # #1144: no card with the template's EDIT ME hint on it.
    from lcsas.config.owner_text import PrintedOn, require_owner_text

    owner_text = require_owner_text(config, PrintedOn.PASSWORD_CARD)

    repo_name = args.repo
    if repo_name is None:
        if len(config.repositories) != 1:
            logger.error(
                "--repo is required (config defines %d repositories).",
                len(config.repositories),
            )
            return 1
        repo_name = next(iter(config.repositories))

    repo_cfg = config.repositories.get(repo_name)
    if repo_cfg is None:
        logger.error(
            "Repository '%s' is not defined in the config file.", repo_name
        )
        return 1
    if repo_cfg.password_file is None:
        logger.error(
            "Repository '%s' has no password_file configured.", repo_name
        )
        return 1

    check_code: str | None = None
    pw_file = repo_cfg.password_file
    if not args.no_check_code and not pw_file.exists():
        logger.error(
            "Password file does not exist: %s (use --no-check-code to "
            "render a card without a transcription check).", pw_file,
        )
        return 1
    # Said on stderr: with no --output the card itself is on stdout.
    with log_to_stderr():
        _say_card_split(args, config, repo_name)
        if pw_file.exists():
            password = _read_password_file(pw_file)
            # #1213: what the heir cannot type back, and whether the
            # password opens the repository, before the card certifies it.
            _say_password_typing(repo_name, pw_file)
            _check_card_password(args, repo_name, repo_cfg.mirror_path,
                                 pw_file, password)
            if not args.no_check_code:
                check_code = _check_code(password)

    card = _recovery_card_text(
        repo=_card_set_name(args, config, repo_name),
        key_file_name=repo_cfg.password_file.name,
        # #1160 decision 11: a hint of blanks prints the fill-in blank.
        storage_hints=owner_text.password_hints,
        card_date=date.today().isoformat(),
        label_prefix=config.label_prefix,
        check_code=check_code,
        owner=owner_text.archive_owner,
        archive=owner_text.archive_description,
    )

    if args.out is not None:
        _write_private_file(args.out, card.encode("utf-8"))
        print(f"Wrote password card for repository '{repo_name}' to {args.out}")
        print(
            "  Mode 0600. The password is NOT on the card — write it in by "
            "hand and store the card separate from the discs.",
            file=sys.stderr,
        )
    else:
        print(card, end="")
    return 0


def _say_password_typing(repo: str, pw_file: Path) -> None:
    """#1213: the #968 warnings ``config check`` gives, for the password
    a card is made for: a second line, and what a person cannot type
    back from paper (a byte-order mark, a space at either end, a tab, a
    letter outside ASCII)."""
    from lcsas.config.settings import (
        password_file_lines_warning,
        password_typing_warnings,
    )

    note = password_file_lines_warning(pw_file)
    if note is not None:
        logger.warning("repository '%s': %s", repo, note)
    for typing_note in password_typing_warnings(
            pw_file, multi_line=note is not None):
        logger.warning("repository '%s': %s", repo, typing_note)


def _check_card_password(
    args: argparse.Namespace, repo: str, mirror: Path, pw_file: Path,
    password: bytes,
) -> None:
    """#1213: a password card only for a password that opens the
    repository.  Raises :class:`PasswordRefusedError` when the mirror's
    key files reject it, or cannot be read; warns, and lets the card be
    made, when the mirror's keys/ is not there to check against.
    ``--no-verify-repo`` skips the check."""
    from lcsas.exceptions import PasswordRefusedError

    if getattr(args, "no_verify_repo", False):
        logger.warning(
            "Skipping the check that the password in %s opens repository "
            "'%s' (--no-verify-repo).", pw_file, repo,
        )
        return
    keys_dir = mirror / "keys"
    try:
        present = keys_dir.is_dir() and any(
            p.is_file() for p in keys_dir.iterdir())
    except OSError:
        present = False
    if not present:
        logger.warning(
            "The password in %s was NOT checked against repository '%s': "
            "%s holds no key file. Once the mirror is there, check it: "
            "lcsas%s password verify --repo %s --password-file %s",
            pw_file, repo, keys_dir, _typed_globals(args), repo, pw_file,
        )
        return
    err = _verify_password_unlocks_repo(
        keys_dir, password, repo, for_split=False,
        source=f"The password in {pw_file}", card=_typed_globals(args),
    )
    if err is not None:
        raise PasswordRefusedError(err)


def _card_set_name(
    args: argparse.Namespace, config: LCSASConfig | None, repo: str,
) -> str:
    """The backup set's name on its card: *repo*, the ``--repo`` word, but
    for a catalog ID (a table named by it, or the word for a repository
    with no table) the name the discs give the set (#1217): the restore
    asks for the set by that name, never by a UUID.  *repo* too when
    there is no catalog, or it cannot be read."""
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import password_states
    from lcsas.exceptions import LcsasError

    if config is None:
        return repo
    db_path = _resolve_db_path(args, config)
    if not db_path.exists():
        return repo
    try:
        with _open_catalog(args, config, mode="read", db_path=db_path) as conn:
            join = TableJoin.of(conn, config, reads=Reads.NONE)
            found = join.find(repo)
            if found is None or found.repo_id != repo:
                return repo
            names = password_states(conn, config, join).shown_names()
    except (LcsasError, sqlite3.Error, ValueError, OSError) as e:
        logger.debug("No set name for the card from the catalog: %s", e)
        return repo
    return names.get(repo, repo)


def _say_card_split(
    args: argparse.Namespace, config: LCSASConfig, repo: str,
) -> None:
    """#1212: a password card for a backup set whose split the catalog
    records says so.  The discs send the heir to its share cards, and a
    password card is a whole copy of the password.  Silent when there is
    no catalog, or it cannot be read."""
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import password_states
    from lcsas.exceptions import LcsasError

    db_path = _resolve_db_path(args, config)
    if not db_path.exists():
        return
    try:
        with _open_catalog(args, config, mode="read", db_path=db_path) as conn:
            found = TableJoin.of(conn, config, reads=Reads.NONE).find(repo)
            record = (password_states(conn).record_for(found.repo_id)
                      if found is not None else None)
    except (LcsasError, sqlite3.Error, ValueError, OSError) as e:
        logger.debug("No split check for the password card: %s", e)
        return
    if record is None:
        return
    logger.warning(
        "The catalog records a %d-of-%d split of repository '%s' (split ID "
        "%05d): its discs tell the heir to rebuild the password from share "
        "cards. A password card holds the whole password: keep it as safe "
        "as all of the share cards together.",
        record.k, record.n, repo, record.split_id,
    )


def _verify_password_unlocks_repo(
    keys_dir: Path, password: bytes, repo: str, *, for_split: bool = True,
    source: str = "the password in this file", card: str | None = None,
) -> str | None:
    """Authenticate *password* against a repo's ``keys/`` directory.

    Returns ``None`` on success; otherwise a human-readable error string
    naming the repo and the keys dir.  Fails closed: a missing or empty
    ``keys/`` is an error (a split is exactly where "probably fine" is
    wrong).  For ``password split`` (*for_split*) the error names the
    ``--no-verify-repo`` override; ``password verify`` has none, and says
    instead that a password which does not open the repository is most
    often the one from before a password change (#956).  *source* names
    the password checked: a file's, or the one the shares rebuild (#968).
    *card*, for ``password card`` (#1213), is the ``--config``/
    ``--catalog`` the owner typed: the error then says what to fix in
    lcsas.toml and names the card's own ``--no-verify-repo``.
    """
    from lcsas.restore.restic_fallback import (
        IntegrityError,
        NoKeyUnlockedError,
        try_keys,
    )

    card_skip = (" To make the card without this check, add "
                 "--no-verify-repo. No card was printed.")

    def skip(dangerous: str) -> str:
        if card is not None:
            return card_skip
        return f" Pass --no-verify-repo to skip ({dangerous})." if for_split else ""

    if not keys_dir.is_dir():
        return (
            f"keys directory not found for repository '{repo}': {keys_dir}. "
            "Cannot verify that the password unlocks the repo. Make the "
            "mirror's keys/ reachable."
            + skip("splitting an unchecked password is dangerous")
        )
    if not any(p.is_file() for p in keys_dir.iterdir()):
        return (
            f"no key files under {keys_dir} for repository '{repo}'. "
            "Cannot verify that the password unlocks the repo."
            + skip("dangerous")
        )
    try:
        try_keys(keys_dir, password)
    except NoKeyUnlockedError as e:
        damaged = "; ".join(why for _, why in e.corrupt)
        if not e.rejected:
            # #481: no key file could even be read, so this says nothing
            # about the password.  Calling it "wrong" would send the owner
            # hunting for a different password instead of the damage.
            return (
                f"cannot check the password for repository '{repo}': "
                f"every key file under {keys_dir} is unreadable or corrupt "
                f"({damaged}). Repair the mirror's keys/."
                + skip("dangerous")
            )
        msg = (
            f"{source} does NOT unlock repository "
            f"'{repo}' ({len(e.rejected)} key file(s) checked under "
            f"{keys_dir}). "
        )
        if e.corrupt:
            msg += (
                f"{len(e.corrupt)} more could not be read, so were not "
                f"checked: {damaged}. "
            )
        if card is not None:
            # #1244 review: a key file that could not be read may be the
            # one this password opens: repair first, before looking for
            # another password (#481).
            repair = ("Repair the mirror's keys/ first: the key file this "
                      "password opens may be one that could not be read. "
                      if e.corrupt else "")
            return msg + (
                f"{repair}A card of it would not open the discs. "
                f"password_file under [repos.{repo}] in lcsas.toml must "
                f"name the file of the password that opens the repository "
                f"now. Check a file with: lcsas{card} password verify "
                f"--repo {repo} --password-file <file>.{card_skip}"
            )
        if for_split:
            return msg + (
                "You were about to split a wrong password. If you really "
                "intend this, pass --no-verify-repo."
            )
        from lcsas.db.password_state import KEEP_OLD_PASSWORD
        return msg + (
            "Check for a typing error or the wrong file first. "
            f"If the password of '{repo}' was changed (rustic key add and "
            f"key remove), this is the old one; if it is split, share cards "
            f"made before the change rebuild it too: split the new password "
            f"(lcsas password split --repo {repo}) and hand out new cards. "
            f"{KEEP_OLD_PASSWORD}"
        )
    except IntegrityError as e:
        if card is None:
            return f"cannot check the password for repository '{repo}': {e}"
        return (f"cannot check the password for repository '{repo}': "
                f"{str(e).rstrip('.')}.{card_skip}")
    return None


def _unlocking_key_file(keys_dir: Path, password: bytes) -> str | None:
    """The name of the first key file in *keys_dir* that *password* opens.

    Tried in the order :func:`try_keys` tries them; None when none opens
    (or *keys_dir* cannot be read).  ``password split`` records it (#956).
    Each key file is tried alone through the reader's public ``try_keys``,
    from a private folder holding a copy of it: the restore path stays as
    it is.
    """
    import shutil
    import tempfile

    from lcsas.restore.restic_fallback import IntegrityError, try_keys

    try:
        key_files = sorted(p for p in keys_dir.iterdir() if p.is_file())
    except OSError:
        return None
    with tempfile.TemporaryDirectory(prefix="lcsas-key-") as tmp:
        one = Path(tmp)
        for kf in key_files:
            for old in one.iterdir():
                old.unlink()
            try:
                shutil.copyfile(kf, one / kf.name)
                try_keys(one, password)
            except (IntegrityError, OSError):
                continue
            return kf.name
    return None


def _recombine_roundtrip_error(
    mnemonics: list[str], expected: bytes,
) -> str | None:
    """Recombine K-subsets of *mnemonics* and confirm they reproduce *expected*.

    Returns ``None`` on success, else an error naming the failing subset.
    Bounds the C(N,K) blow-up at 64 subsets.  *mnemonics[0]*'s threshold is
    read from the share metadata so this works without the caller passing K.
    """
    from itertools import combinations

    from lcsas.keyshare import KeyShareError, decode_master_secret, recover_secret
    from lcsas.keyshare.slip39 import Share

    # Read K from share metadata.  A corrupted/short mnemonic here is itself a
    # verification failure (its checksum won't parse).
    threshold: int | None = None
    for i, mn in enumerate(mnemonics):
        try:
            threshold = Share.from_mnemonic(mn).member_threshold
            break
        except KeyShareError as e:
            return f"share {i + 1} is not a valid SLIP-0039 share: {e}"
    assert threshold is not None  # mnemonics is non-empty; loop above returns
    subsets = list(combinations(range(len(mnemonics)), threshold))
    if len(subsets) > 64:
        subsets = subsets[:64]
    for idx in subsets:
        subset = [mnemonics[i] for i in idx]
        try:
            got = decode_master_secret(recover_secret(subset))
        except KeyShareError as e:
            return (
                f"shares {[i + 1 for i in idx]} failed to reconstruct: {e}"
            )
        if got != expected:
            return (
                f"shares {[i + 1 for i in idx]} do not reconstruct the input "
                "password"
            )
    return None


def _estimate_password_bits(password: bytes) -> float:
    """Rough Shannon-style entropy estimate for an advisory check.

    Deliberately conservative and character-class based — this is a
    "is this obviously too weak?" gate, not a real strength meter.  It
    never blocks; it only decides whether to print the FUP-03 warning.
    """
    try:
        text = password.decode("utf-8", errors="replace")
    except Exception:  # pragma: no cover - decode with replace never raises
        text = ""
    pool = 0
    if any(c.islower() for c in text):
        pool += 26
    if any(c.isupper() for c in text):
        pool += 26
    if any(c.isdigit() for c in text):
        pool += 10
    if any(not c.isalnum() for c in text):
        pool += 32
    if pool == 0:
        return 0.0
    import math

    return len(text) * math.log2(pool)


def _warn_if_weak_password(password: bytes) -> None:
    """Print a non-blocking weak-password advisory (FUP-03).

    Burned discs carry the password-locked key files forever, so the
    password faces unlimited offline scrypt guessing.  Warn when it is
    short (<16 chars) or low-entropy (<60 bits estimated).
    """
    chars = len(password.decode("utf-8", errors="replace"))
    bits = _estimate_password_bits(password)
    if chars < 16 or bits < 60.0:
        logger.warning(
            "Weak password: ~%d chars / ~%.0f bits estimated. Every burned "
            "disc carries the password-locked key files, so a disc thief can "
            "brute-force this password offline forever. Use a "
            "generated diceware passphrase of 7+ words. See "
            "docs/DISC_CONFIDENTIALITY.md.",
            chars, bits,
        )


def _check_split_repo_registered(
    args: argparse.Namespace, config: LCSASConfig
) -> tuple[TableJoin, Repository, Split | None]:
    """Refuse a split whose repository is not in the catalog (#571).

    ``password split`` records the split under the catalog repo_id that
    ``repo add`` assigned, because that is the ID the burn pipeline looks
    it up by.  Raises ValueError (the message to print) when there is no
    catalog, when it cannot be opened the way the record step opens it
    (locked, its schema checked: a damaged file, a newer schema, #968), or
    when the repository is not registered in it, so the caller can stop
    before any share exists.  Returns the config join and the row, for
    the key-file check once the password is read
    (:func:`_split_key_doubt`), and the split the catalog already records
    for it, if any (#1211).
    """
    from lcsas.config.table_join import Reads, TableJoin, TableRefusedError
    from lcsas.db.password_state import password_states
    from lcsas.db.schema import WedgedMigrationError
    from lcsas.exceptions import (
        CatalogError,
        CatalogLockTimeout,
        CatalogUnreadableError,
    )

    name = args.repo
    repo_cfg = config.repositories.get(name)
    mirror = str(repo_cfg.mirror_path) if repo_cfg is not None else "<mirror_path>"
    db_path = _resolve_db_path(args, config)
    try:
        with _open_catalog(args, mode="write-existing", db_path=db_path) as conn:
            join = TableJoin.of(conn, config, reads=Reads.NONE)
            repo = join.find(name)
            recorded = (password_states(conn).record_for(repo.repo_id)
                        if repo is not None else None)
    except CatalogLockTimeout:
        raise  # main() names the holder; nothing was written
    except (CatalogUnreadableError, WedgedMigrationError) as e:
        # The file is there, damaged or half migrated: not missing.
        raise InputError(_unopenable_catalog(db_path, e)) from None
    except CatalogError:  # no file, or never initialised
        # An unmounted drive looks the same as a new archive here, so the
        # mount check comes first: 'init' on an empty mount point would
        # make a second catalog.
        raise InputError(
            f"No catalog at {db_path}, so the split would not be recorded. "
            f"If the catalog is on a drive that is not mounted, mount it and "
            f"split again. If this is a new archive, run 'lcsas --config ... "
            f"init', then 'lcsas --config ... repo add {name} {mirror}', then "
            f"split again. No shares were written."
        ) from None
    except TableRefusedError as e:  # its own sentence names the candidates
        # A refusal of two rows of one name or path (not a table's own
        # "[repos.X]: ..." sentence) is two candidates, as below.
        two = ("" if str(e).startswith("[repos.") else
               " The split cannot tell which one to record.")
        raise InputError(f"{e}{two} No shares were written.") from None
    except ValueError as e:  # two repositories share the name
        raise InputError(
            f"{e} The split cannot tell which one to record. No shares were "
            f"written."
        ) from None
    # #968: a catalog the record step could not open either (a newer
    # schema, a failed integrity check): refused before any share exists,
    # where it used to split first and then fail to record.
    except (sqlite3.Error, OSError, RuntimeError) as e:
        raise InputError(_unopenable_catalog(db_path, e)) from None
    if repo is None:
        raise InputError(
            f"Repository '{name}' is not registered in the catalog at "
            f"{db_path}. Register it first with 'lcsas --config ... repo add "
            f"{name} {mirror}', then split again. No shares were written."
        )
    return join, repo, recorded


def _split_key_doubt(
    join: TableJoin, name: str, repo: Repository, key_file: str | None,
    checked: bool,
) -> str | None:
    """Why recording a split of *name* on *repo* would be a guess by the
    key file its password opens (:meth:`TableJoin.key_file_doubt`), or
    None.  *checked* False: which key file it opens is not known."""
    return join.key_file_doubt(
        name, repo,
        [key_file] if key_file else (None if not checked else []),
        opened=True)


def _unopenable_catalog(db_path: Path, exc: BaseException) -> str:
    """The refusal for a split whose catalog cannot be opened (#968)."""
    hint = getattr(exc, "recovery_hint", "")
    return (
        f"Could not open the catalog at {db_path}: {exc}"
        + (f" {hint}" if hint else "")
        + " The split would not be recorded, so it was not made. No shares "
        "were written."
    )


def _password_changed(recorded_key: str, mirror_path: Path | None) -> bool:
    """True when the key file recorded for a repository is no longer in
    its mirror at *mirror_path*: its password was changed since.  The
    test ``stage`` makes (#956)."""
    from lcsas.utils.fs import read_repo_key_ids

    if mirror_path is None or not recorded_key:
        return False
    try:
        keys = read_repo_key_ids(mirror_path)
    except OSError:
        return False
    return bool(keys) and recorded_key not in keys


def _say_old_discs_need_old_password(
    name: str, recorded_key: str, mirror_path: Path | None,
) -> None:
    """#1003: when the password of *name* changed, say that the discs
    burned before the change still need the old one.

    The test is the one ``stage`` makes (#956): the recorded key file is
    no longer in the mirror.  Called just before a split records the key
    file its password opens; after that, nothing shows the change.
    """
    from lcsas.db.password_state import KEEP_OLD_PASSWORD

    if _password_changed(recorded_key, mirror_path):
        logger.warning(
            "The password of '%s' changed since its key file was recorded. "
            "%s", name, KEEP_OLD_PASSWORD,
        )


def _confirm_replacing_split(
    args: argparse.Namespace, repo: Repository, old: Split,
    mirror_path: Path | None,
) -> bool:
    """#1211: before a new split replaces the split the catalog records
    for *repo*, say what that does to the share cards handed out, and ask.

    True when the split may go on, False when the owner does not type
    'yes'.  Raises :class:`PasswordRefusedError` when there is no
    terminal to ask on and no ``--yes``.  It asks after a password change
    too (#1244 review): ``encryption_key_id`` is not the key file of the
    recorded split after a ``--no-verify-repo`` split, so a recorded key
    file gone from the mirror does not prove that the cards handed out
    are of an old password.  It only changes what is said.
    """
    from lcsas.exceptions import PasswordRefusedError

    was = (f"a {old.k}-of-{old.n} split of repository "
           f"'{repo.name}' (split ID {old.split_id:05d}, split on "
           f"{old.made.on_day if old.made is not None else None})")
    if _password_changed(repo.encryption_key_id, mirror_path):
        logger.warning(
            "The catalog already records %s. The key file recorded for "
            "the repository is no longer in the mirror: its password was "
            "changed, or that key file was removed. A new split replaces "
            "the recorded one: discs staged from now on name the new split "
            "ID, and the new share cards cannot be combined with the old "
            "ones, so give every share holder a new card. Keep the old "
            "cards until a disc staged after the new split is burned and a "
            "restore from it has passed: older discs may open only with "
            "the old password. See ROTATION in docs/ESTATE_PLANNING.md.",
            was,
        )
    else:
        logger.warning(
            "The catalog already records %s. A new split replaces that "
            "record: discs staged from now on name the new split ID, and "
            "the new share cards cannot be combined with the old ones, so "
            "give every share holder a new card. The old cards still "
            "rebuild a password that opens the repository: keep them until "
            "a disc staged after the new split is burned and a restore "
            "from it has passed, then take them back and destroy them. A "
            "new split cannot replace one lost card of the old split: see "
            "\"A SHARE CARD IS LOST\" in docs/ESTATE_PLANNING.md.", was,
        )
    if getattr(args, "yes", False):
        return True
    try:
        confirmed = _confirm(
            "Type 'yes' to make a new split and replace the recorded one, "
            "or anything else to cancel: "
        )
    except (EOFError, OSError):
        raise PasswordRefusedError(
            "No terminal available for confirmation (redirected input). No "
            "shares were written. Run it from a terminal, or add --yes to "
            "replace the recorded split without asking."
        ) from None
    return confirmed


def _table_mirror(join: TableJoin, repo_id: str) -> Path | None:
    """The mirror path of *repo_id*'s repository table, or None when the
    config join places no table on it."""
    cfg = join.table(repo_id)
    return cfg.mirror_path if cfg is not None else None


def _record_existing_table(
    args: argparse.Namespace, config: LCSASConfig, word: str,
) -> tuple[str | None, str, str | None] | None:
    """For ``--record-existing --repo <word>`` where *word* is no table
    name: the table the config join places on the repository it finds
    (None when none: [defaults] then gives K/N), that repository's
    catalog name, and, for a retired set whose only table has its name
    and is refused (#1160 decision 13, reached this way by its catalog
    ID), what to say if [defaults] does not say it is split (else None);
    None when the catalog does not have it.  Raises ValueError (two
    repositories of one name, or a catalog sqlite cannot read); a
    catalog that cannot be opened (missing, locked, a newer schema:
    :class:`LcsasError`) and an OSError are left to ``main()``, which
    says what is wrong."""
    from lcsas.config.table_join import Reads, TableJoin

    try:
        with _open_catalog(args, config, mode="read") as conn:
            join = TableJoin.of(conn, config, reads=Reads.NONE)
            repo = join.find(word)
            cfg = join.table(repo.repo_id) if repo is not None else None
    except sqlite3.Error as e:
        raise InputError(
            f"The catalog cannot be read to find repository '{word}': "
            f"{e}.") from None
    if repo is None:
        return None
    # The refused table its name is (one retired row's, or two of one
    # name from before #685): never "[defaults]" for it.
    named = None if cfg is not None else next(
        (t for t in sorted(join.refused)
         if any(r.repo_id == repo.repo_id for r in join.named_rows(t))),
        None)
    return ((cfg.name if cfg is not None else None), repo.name,
            None if named is None else
            _unjoined_named_table(join, repo, named))


def _unjoined_named_table(
    join: TableJoin, repo: Repository, table: str,
) -> str:
    """``--record-existing`` for the retired *repo* whose only table,
    *table*, has its name and is refused (decision 13), when [defaults]
    does not say it is split: never "set split under [defaults]"; the
    split that table says is recorded once the table is joined to *repo*
    (first a scan, while its key files are unread; ``repo activate`` if
    it is that repository), by the table's name."""
    from lcsas.config.table_join import SCAN_IF

    scan = SCAN_IF if join.named_scan(table) else ""
    return (
        f"[repos.{table}] has the name of retired repository '{repo.name}' "
        f"({repo.repo_id}), but is not joined to it: a retired repository "
        f"is never joined to a table by its name alone, so the split that "
        f"table says cannot be recorded for it. Join the table first: "
        f"{scan}if it is that retired repository, 'lcsas repo activate "
        f"{repo.repo_id}' joins it to back it up again. Once the table is "
        f"joined to '{repo.name}' ({repo.repo_id}), run the command again "
        f"with --repo {table}.")


def _record_split_by_name(
    conn: sqlite3.Connection,
    name: str,
    threshold: int,
    shares: int,
    split_id: int,
    config: LCSASConfig | None = None,
    key_file: str | None = None,
    *,
    made: SplitDate | None = None,
) -> str:
    """Record a split under the catalog repo_id of the repository *name*.

    *name* is found like every other ``--repo`` (#687), on the config
    join of *config* (:meth:`TableJoin.find`).  Also drops a record that
    an earlier build left under the name (#571), so one row stands for one
    repository.  *key_file*, the key file the split password opens, goes
    into ``repositories.encryption_key_id``: ``stage`` refuses once it is
    gone from the mirror (#956).  Returns the repository's repo_id.
    *made*: when the split was made (:class:`SplitDate`); None is now.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import Split, SplitDate, set_split
    from lcsas.db.repos import set_encryption_key_id

    join = TableJoin.of(conn, config, reads=Reads.NONE)
    repo = join.find(name)
    if repo is None:
        raise InputError(f"repository '{name}' is not registered in the catalog")
    doubt = _split_key_doubt(join, name, repo, key_file, key_file is not None)
    if doubt is not None:  # checked before any share exists; never written
        raise InputError(doubt)
    _say_old_discs_need_old_password(
        name, repo.encryption_key_id, _table_mirror(join, repo.repo_id))
    if made is None:
        made = SplitDate.now()
    # C2 later: drop the record under the catalog name (set_split's own rule).
    set_split(conn, repo.repo_id, Split(threshold, shares, split_id, made),
              legacy_key=name, commit=False)
    if key_file is not None:
        set_encryption_key_id(conn, repo.repo_id, key_file, commit=False)
    conn.commit()
    return repo.repo_id


def _existing_share_files(out_dir: Path, repo: str) -> list[Path]:
    """Files in *out_dir* named like ``password split``'s output for *repo* (#683)."""
    import glob

    if not out_dir.is_dir():
        return []
    return sorted(out_dir.glob(f"{glob.escape(repo)}-share-*"))


_CARD_SHARE_RE = re.compile(r"^\s*Share\s*:\s*(\d+)\s+of\s+(\d+)\s*$", re.M)
_CARD_SPLIT_ID_RE = re.compile(r"^\s*Split ID\s*:\s*(\d+)\s*$", re.M)
_CARD_BACKUP_SET_RE = re.compile(r"^\s*Backup set\s*:\s*(\S.*?)\s*$", re.M)
_CARD_SPLIT_ON_RE =re.compile(r"^\s*Split on\s*:\s*(\d{4}-\d\d-\d\d)\s*$", re.M)


def _record_existing_split(args: argparse.Namespace) -> int:
    """``password split --record-existing``: record a split already made,
    read from its share cards, and make no new shares (#963, L8).

    A catalog rebuilt from discs has no record of a split made after the
    newest disc was staged, and ``stage`` then refuses.  Splitting again
    would void the cards already handed out.  This reads K and the split
    ID from the share words of each card (N from the card's "Share : i of
    N" line, else lcsas.toml), checks them against each other and against
    the config, and writes the record.  With K cards it also rebuilds the
    password and checks that it unlocks the repository.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import SplitDate, password_states
    from lcsas.keyshare import (
        KeyShareError,
        check_share,
        decode_master_secret,
        decode_share_text,
        extract_mnemonic,
        recover_secret,
        share_identifier,
    )
    from lcsas.keyshare.slip39 import Share

    name = args.repo
    config = _load_config_opt(args)
    if config is None:
        _log_no_config("password split --record-existing")
        return 1
    if not args.share_files:
        logger.error(
            "password split --record-existing reads the split from its share "
            "cards: pass at least one --share-file."
        )
        return 1
    if args.threshold is not None or args.shares is not None:
        logger.error(
            "password split --record-existing reads K and N from the cards: "
            "leave out --threshold/--shares."
        )
        return 1
    # The table of the repository: the word itself, or (a catalog name or
    # ID, #1166) the table the config join places on it, if any.
    table: str | None = name
    set_names = {name}
    unjoined: str | None = None
    if name not in config.repositories:
        try:
            found = _record_existing_table(args, config, name)
        except ValueError as e:
            logger.error("%s Nothing was recorded.", e)
            return 1
        if found is None:
            logger.error(
                "Repository '%s' is not defined in the config file.", name)
            return 1
        table, catalog_name, unjoined = found
        set_names |= {catalog_name} | ({table} if table else set())
    else:
        # #1217: the cards of a table named by its catalog ID have the
        # name the discs give the set, not the --repo word.
        set_names.add(_card_set_name(args, config, name))
    section = f"[repos.{table}]" if table is not None else "[defaults]"
    split, cfg_k, cfg_n = config.repo_split(table if table is not None
                                            else name)
    if not split and unjoined is not None:
        logger.error("%s Nothing was recorded.", unjoined)
        return 1
    if not split:
        logger.error(
            "lcsas.toml says the password of repository '%s' is not split. "
            "Set split = true (with split_threshold and split_shares) under "
            "%s first, so the config and the recorded split agree. "
            "Nothing was recorded.", name, section,
        )
        return 1

    # ── Read every card ───────────────────────────────────────────────
    mnemonics: list[str] = []
    seen: set[tuple[int, int]] = set()
    card_n: set[int] = set()
    split_on: set[str] = set()
    for card in args.share_files:
        if not card.is_file():
            logger.error("Share file does not exist: %s", card)
            return 1
        # #1220: UTF-16 (PowerShell's `>`) and non-text bytes are read
        # as the combiners read them (#967).
        text = decode_share_text(card.read_bytes())
        try:
            mnemonic = extract_mnemonic(text, source=str(card))
        except KeyShareError as e:
            logger.error("%s", e)
            return 1
        problem = check_share(mnemonic)
        if problem is not None:
            logger.error("%s: %s", card, problem)
            return 1
        k = Share.from_mnemonic(mnemonic).member_threshold
        split_id = share_identifier(mnemonic)
        printed_id = _CARD_SPLIT_ID_RE.search(text)
        if printed_id is not None and int(printed_id.group(1)) != split_id:
            logger.error(
                "%s prints Split ID %s, but its share words belong to split "
                "%05d. The card is not one card of one split. Nothing was "
                "recorded.", card, printed_id.group(1), split_id,
            )
            return 1
        backup_set = _CARD_BACKUP_SET_RE.search(text)
        if (backup_set is not None
                and backup_set.group(1).strip() not in set_names):
            logger.error(
                "%s is a card of backup set '%s', not '%s'. Nothing was "
                "recorded.", card, backup_set.group(1).strip(), name,
            )
            return 1
        share_line = _CARD_SHARE_RE.search(text)
        if share_line is not None:
            card_n.add(int(share_line.group(2)))
        date_line = _CARD_SPLIT_ON_RE.search(text)
        if date_line is not None:
            split_on.add(date_line.group(1))
        seen.add((k, split_id))
        mnemonics.append(mnemonic)
    if len(seen) != 1 or len(card_n) > 1 or len(split_on) > 1:
        logger.error(
            "These cards are of more than one split (split IDs %s). Pass "
            "cards of the split that was handed out only. Nothing was "
            "recorded.", ", ".join(f"{i:05d}" for _, i in sorted(seen)),
        )
        return 1
    ((k, split_id),) = seen
    if card_n:
        n = next(iter(card_n))
    else:
        n = cfg_n
        logger.info(
            "The card does not print how many shares were made; taking N = "
            "%d from lcsas.toml.", cfg_n,
        )

    # ── The cards against the config ──────────────────────────────────
    if (k, n) != (cfg_k, cfg_n):
        logger.error(
            "The cards are of a %d-of-%d split, but lcsas.toml says %d-of-%d "
            "for repository '%s'. Fix split_threshold/split_shares under "
            "%s to match the cards. Nothing was "
            "recorded.", k, n, cfg_k, cfg_n, name,
            f"{section} (or [defaults])" if table is not None else section,
        )
        return 1

    # ── With K cards, the password they rebuild must unlock the repo ──
    key_file: str | None = None
    if len(mnemonics) >= k and not args.no_verify_repo and table is None:
        logger.error(
            "No [repos.<name>] table is joined to repository '%s', so the "
            "password its %d cards rebuild cannot be checked against its "
            "mirror. Pass --no-verify-repo to record the split without that "
            "check. Nothing was recorded.", name, len(mnemonics),
        )
        return 1
    if len(mnemonics) >= k and not args.no_verify_repo and table is not None:
        try:
            password = decode_master_secret(recover_secret(mnemonics))
        except KeyShareError as e:
            logger.error(
                "The cards do not rebuild a password: %s. Nothing was "
                "recorded.", e,
            )
            return 1
        err = _verify_password_unlocks_repo(
            config.repositories[table].mirror_path / "keys", password, name,
        )
        if err is not None:
            logger.error("%s Nothing was recorded.", err)
            return 1
        logger.info("The %d cards rebuild the password of '%s'.", len(mnemonics), name)
        # #956: the key file the cards' password opens, for stage's check.
        key_file = _unlocking_key_file(
            config.repositories[table].mirror_path / "keys", password,
        )
    elif len(mnemonics) < k:
        logger.info(
            "%d card(s) cannot rebuild the password (it takes %d); to check "
            "the cards, run 'lcsas --config ... password verify --repo %s' "
            "with %d of them.", len(mnemonics), k, name, k,
        )

    # ── Record ────────────────────────────────────────────────────────
    with _open_catalog(args, config, mode="write-existing") as conn:
        try:
            join = TableJoin.of(conn, config, reads=Reads.NONE)
            repo = join.find(name)
        except ValueError as e:
            logger.error("%s Nothing was recorded.", e)
            return 1
        if repo is None:
            logger.error(
                "Repository '%s' is not registered in the catalog. Register "
                "it first with 'lcsas --config ... repo add %s <mirror>'. "
                "Nothing was recorded.", name, name,
            )
            return 1
        doubt = _split_key_doubt(join, name, repo, key_file,
                                 key_file is not None)
        if doubt is not None:
            logger.error("%s Nothing was recorded.", doubt)
            return 1
        record = password_states(conn).record_for(repo.repo_id)
        if record is not None:
            if (record.k, record.n, record.split_id) == (k, n, split_id):
                if key_file is not None and key_file != repo.encryption_key_id:
                    # #956: these cards open the mirror's current key file;
                    # record it, so stage does not take the split for one
                    # made before a password change.
                    from lcsas.db.repos import set_encryption_key_id
                    _say_old_discs_need_old_password(
                        name, repo.encryption_key_id,
                        _table_mirror(join, repo.repo_id))
                    set_encryption_key_id(conn, repo.repo_id, key_file)
                    logger.info(
                        "The catalog already records this %d-of-%d split "
                        "(split ID %05d) of repository '%s'; recorded that "
                        "its cards open key file %s.",
                        k, n, split_id, name, key_file,
                    )
                    return 0
                logger.info(
                    "The catalog already records this %d-of-%d split (split "
                    "ID %05d) of repository '%s'. Nothing to do.",
                    k, n, split_id, name,
                )
                return 0
            logger.error(
                "The catalog records a different split of repository '%s' "
                "(%d-of-%d, split ID %05d, on %s). If that split was "
                "abandoned, clear it with 'lcsas --config ... password "
                "unsplit --repo %s', then record these cards. Nothing was "
                "recorded.", name, record.k, record.n,
                record.split_id, str(record.made), name,
            )
            return 1
        # The split's own date: the day the cards print, else unknown;
        # either way made before now, when it is recorded (#1159).
        when = next(iter(split_on)) if split_on else None
        made = SplitDate.from_card(when)
        _record_split_by_name(
            conn, name, k, n, split_id, config, key_file, made=made,
        )

    from lcsas.utils.timestamps import utc_now
    logger.warning(
        "AUDIT %s password split --record-existing: recorded the existing "
        "%d-of-%d split of repository '%s' (split ID %05d%s) from its cards. "
        "No shares were made.",
        utc_now(), k, n, name,
        split_id, f", split on {when}" if made.precision == "day" else "",
    )
    print(
        f"Recorded the existing {k}-of-{n} split of repository '{name}' "
        f"(split ID {split_id:05d}). No shares were made: the cards already "
        "handed out stay valid, and burned discs will name this split."
    )
    return 0


#: The longest share a card may have.  The C combiner reads one of up to
#: 4095 characters (MAX_LINE in recovery/src/lcsas-keyshare/main.c, less
#: the byte that ends it).
_LONGEST_SHARE = 4094


def cmd_key_split(args: argparse.Namespace) -> int:
    """Split a repository password into K-of-N SLIP-0039 shares."""
    from datetime import date

    # #963: record a split already made, from its cards; no new shares.
    if getattr(args, "record_existing", False):
        return _record_existing_split(args)
    if getattr(args, "share_files", None):
        logger.error(
            "--share-file goes with --record-existing (record a split "
            "already made). A new split reads the password from the "
            "repository's password_file or --password-file."
        )
        return 1

    # The card text is frozen in main.py (see cmd_key_card).
    from lcsas.cli.main import _share_card_text
    from lcsas.keyshare import (
        KeyShareError,
        encode_master_secret,
        extract_mnemonic,
        share_identifier,
        split_secret,
    )

    # Resolve K/N: explicit flags override config defaults.
    threshold = args.threshold
    shares = args.shares
    repo_pw_file: Path | None = args.password_file

    config = _load_config_opt(args)
    # #587: the repository's own [repos.<name>] K/N, else [defaults].
    _, repo_k, repo_n = (
        config.repo_split(args.repo) if config is not None else (False, 2, 5)
    )
    if threshold is None:
        threshold = repo_k
    if shares is None:
        shares = repo_n
    # #682: the same K/N rule the config loader applies, for -k/-n too.
    from lcsas.config.settings import key_split_pair_error
    pair_problem = key_split_pair_error(threshold, shares)
    if pair_problem is not None:
        logger.error("Could not split password: %s.", pair_problem)
        return 1
    if shares < 2:
        # #968: the config's 1-of-1 means "not split"; as a split it
        # would hand one holder the whole password as a share card.
        logger.error(
            "Could not split password: %d-of-%d is no split. A split needs "
            "at least 2 shares (--shares N, N >= 2) and --threshold K with "
            "2 <= K <= N. To keep the password whole, do not split it.",
            threshold, shares,
        )
        return 1

    # #683: never mix two splits in one folder.  A second split with a
    # smaller N would leave the old higher-numbered cards beside the new
    # ones, and they cannot combine with them.  Checked before the password
    # is read, so nothing is written.
    out_dir: Path = args.out if args.out is not None else Path(f"./shares-{args.repo}")
    old_cards = _existing_share_files(out_dir, args.repo)
    if old_cards:
        logger.error(
            "%s already holds share files for repository '%s' from an "
            "earlier split:\n  %s\nNew cards must not sit beside them: cards "
            "of two splits cannot be combined with each other. Move these "
            "files into a dated subfolder (or destroy them, once every holder "
            "has the new cards), or pass --output with an empty folder, then "
            "split again. No shares were written.",
            out_dir, args.repo, "\n  ".join(str(p) for p in old_cards),
        )
        return 1

    if threshold == shares:
        # #1220: allowed, but the owner should know before cards exist.
        logger.warning(
            "A %d-of-%d split has no spare card: if any one card is lost, "
            "the password can never be rebuilt. For a spare, make --shares "
            "higher than --threshold.", threshold, shares,
        )

    # Resolve the password source.
    if repo_pw_file is None:
        if config is None:
            logger.error(
                "No password source: pass --password-file, or pass --config "
                "so the repo's configured password_file can be used."
            )
            return 1
        repo_cfg = config.repositories.get(args.repo)
        if repo_cfg is None:
            logger.error(
                "Repository '%s' is not defined in the config file.", args.repo
            )
            return 1
        if repo_cfg.password_file is None:
            logger.error(
                "Repository '%s' has no password_file configured; "
                "pass --password-file instead.", args.repo
            )
            return 1
        repo_pw_file = repo_cfg.password_file

    if not repo_pw_file.exists():
        logger.error("Password file does not exist: %s", repo_pw_file)
        return 1

    # The split is recorded under the repository's catalog repo_id.  Check
    # it is registered before any share exists (#571): a split the catalog
    # cannot record would have to be done again, with new share cards.
    registered: tuple[TableJoin, Repository, Split | None] | None = None
    if config is not None:
        try:
            registered = _check_split_repo_registered(args, config)
        except ValueError as e:
            logger.error("%s", e)
            return 1

    # Read the password as rustic does: the file's first line (#641).
    password = _read_password_file(repo_pw_file)

    # Weak-password advisory (FUP-03).  Every burned disc carries the
    # password-locked key files, so the password faces unlimited offline
    # scrypt guessing forever.  Warn (never block) when the password looks
    # too weak to bet decades of GPU progress against.  See
    # docs/DISC_CONFIDENTIALITY.md.
    _warn_if_weak_password(password)

    try:
        master_secret = encode_master_secret(password)
        mnemonics = split_secret(master_secret, threshold, shares)
    except (KeyShareError, ValueError) as e:
        # KeyShareError: oversized password / bad master secret.
        # ValueError: invalid threshold/shares (e.g. K>N, non-positive).
        logger.error("Could not split password: %s", e)
        return 1
    # #1220: lcsas-shares on the META disc reads lines of 4095 bytes, and
    # nobody types a card of 500 words.
    if max(map(len, mnemonics)) > _LONGEST_SHARE:
        logger.error(
            "Could not split password: at %d bytes it is too long for share "
            "cards (each would have %d words, more than the tools on the "
            "META disc read). Use a shorter password: seven random words "
            "are enough.", len(password), len(mnemonics[0].split()))
        return 1

    key_file: str | None = None
    # ── Repo-unlock verification (default on) ─────────────────────────
    # Authenticate the password against the real key files BEFORE writing
    # anything, so a failed split leaves no wrong-password card on disk.
    if args.no_verify_repo:
        logger.warning(
            "Skipping repo-unlock check (--no-verify-repo): the password "
            "in %s was NOT verified to unlock repository '%s'.",
            repo_pw_file, args.repo,
        )
    elif config is None:
        logger.warning(
            "No --config given: the password was NOT verified against any "
            "repository. Run `lcsas --config ... password verify --repo %s "
            "--password-file %s` once the mirror is reachable.",
            args.repo, repo_pw_file,
        )
    else:
        repo_cfg = config.repositories.get(args.repo)
        if repo_cfg is None:
            logger.error(
                "Repository '%s' is not defined in the config file.", args.repo
            )
            return 1
        err = _verify_password_unlocks_repo(
            repo_cfg.mirror_path / "keys", password, args.repo
        )
        if err is not None:
            logger.error("%s", err)
            return 1
        # #956: the key file this password opens; stage refuses once a
        # password change has removed it from the mirror.
        key_file = _unlocking_key_file(repo_cfg.mirror_path / "keys", password)

    # #1156 review: the key file the password opens must not say the
    # table is another repository than the one the split is recorded on.
    if registered is not None:
        join, repo, _ = registered
        doubt = _split_key_doubt(join, args.repo, repo, key_file,
                                 not args.no_verify_repo)
        if doubt is not None:
            logger.error("%s No shares were written.", doubt)
            return 1

    # ── In-memory recombine round-trip (always on) ────────────────────
    err = _recombine_roundtrip_error(mnemonics, password)
    if err is not None:
        logger.error("SPLIT FAILED VERIFICATION: %s. Nothing written.", err)
        return 1

    # #1211: a split the catalog already records is replaced only once
    # the owner has been told what that does to the cards handed out.
    replaced = registered[2] if registered is not None else None
    if registered is not None and replaced is not None:
        join, repo, _ = registered
        if not _confirm_replacing_split(
                args, repo, replaced, _table_mirror(join, repo.repo_id)):
            logger.info("Canceled: no shares were written.")
            return 0

    split_date = date.today().isoformat()
    try:
        split_id = share_identifier(mnemonics[0])
    except KeyShareError as e:  # pragma: no cover - just-built share is valid
        logger.error("Could not read share identifier: %s", e)
        return 1

    # #1220: together the files are the password, so a new folder is
    # the owner's alone.
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    # #1220: whose card it is.  Never refused: a placeholder is left out.
    from lcsas.config.owner_text import OwnerText

    owner_text = OwnerText.of(config) if config is not None else None
    set_name = _card_set_name(args, config, args.repo)
    for i, mnemonic in enumerate(mnemonics, start=1):
        share_path = out_dir / f"{args.repo}-share-{i}.txt"
        card_path = out_dir / f"{args.repo}-share-{i}-card.txt"
        _write_private_file(share_path, (mnemonic + "\n").encode("utf-8"))
        card = _share_card_text(
            set_name, i, threshold, shares, mnemonic, split_date, split_id,
            owner=owner_text.archive_owner if owner_text else "",
            archive=owner_text.archive_description if owner_text else "",
        )
        _write_private_file(card_path, card.encode("utf-8"))

    # ── Post-write round-trip (write-path check) ──────────────────────
    # Re-read the CARD files from disk and verify the printed artifact —
    # not just the bare files — reconstructs the password.  Catches a
    # corrupted/short write before any card is distributed.
    card_files = [
        out_dir / f"{args.repo}-share-{i}-card.txt"
        for i in range(1, shares + 1)
    ]
    try:
        written_mnemonics = [
            extract_mnemonic(p.read_text(encoding="utf-8"), source=str(p))
            for p in card_files
        ]
    except KeyShareError as e:
        logger.error(
            "SPLIT FAILED VERIFICATION: written card unreadable: %s. "
            "Do NOT distribute these cards.", e,
        )
        return 1
    err = _recombine_roundtrip_error(written_mnemonics, password)
    if err is not None:
        logger.error(
            "SPLIT FAILED VERIFICATION: written cards %s. Do NOT distribute "
            "these cards.", err,
        )
        return 1

    # ── Record the split durably (KEY-08) ─────────────────────────────
    # The catalog row is what the burn pipeline reconciles against and what
    # disc share-instructions are derived from.  It is keyed by the
    # repository's catalog repo_id, not its name (#571).  Without --config
    # there is no catalog to write to.
    # #1087: when the split cannot be recorded, the cards are still good
    # and may already be handed out.  Splitting again would make cards
    # that cannot be combined with these, so the advice is to record THIS
    # split from one of its cards, and the exit code is not 0.
    not_recorded: str | None = None
    if config is not None:
        try:
            with _open_catalog(args, config) as conn:
                repo_id = _record_split_by_name(
                    conn, args.repo, threshold, shares, split_id,
                    config, key_file,
                )
        except Exception as e:  # noqa: BLE001 - cards are written; say how to record them
            not_recorded = (
                f"The split was NOT recorded in the catalog: {e}."
            )
        else:
            from lcsas.utils.timestamps import utc_now
            logger.warning(
                "AUDIT %s password split: recorded a %d-of-%d split of "
                "repository '%s' (id %s, split ID %05d), %s.%s",
                utc_now(), threshold,
                shares, args.repo, repo_id, split_id,
                f"made against key file {key_file}" if key_file is not None
                else "key file not checked (--no-verify-repo): a later "
                "password change cannot be told from this split",
                "" if replaced is None else
                f" It replaces the {replaced.k}-of-"
                f"{replaced.n} split recorded on "
                f"{replaced.made.on_day if replaced.made is not None else None}"
                " (split ID "
                f"{replaced.split_id:05d}).",
            )
    else:
        not_recorded = (
            "No config was given or found: the split was NOT recorded in "
            "any catalog, and 'lcsas stage' refuses a split password until "
            "it is."
        )

    print(
        f"Wrote {shares} share(s) ({threshold}-of-{shares}) for repo "
        f"'{args.repo}' to {out_dir}"
    )
    print(
        "  Each share and its plain-language card is mode 0600.\n"
        f"  Give the {shares} shares to separate share holders.\n"
        f"  Once the cards are printed, delete {out_dir}: together these "
        "files are the password."
    )
    # #1220: only when lcsas.toml does not say it already.
    if config is None or config.repo_split(args.repo) != (
            True, threshold, shares):
        print(
            f"NEXT STEP: set split = true (and split_threshold = {threshold}, "
            f"split_shares = {shares}) under [repos.{args.repo}] in "
            "lcsas.toml, or under [defaults] if every repository is split, "
            "so burned discs print share instructions."
        )
    print(
        "SECURITY: the password was never printed. Store shares apart; any "
        f"{threshold} of {shares} reconstruct it, fewer do not reveal it.",
        file=sys.stderr,
    )
    # #1032 Q7: the estate card shows how each set's password is kept.
    # Last, so it is the last line on a terminal too.
    print(estate_card_reminder(
        args, f"so it shows set {args.repo}'s share cards"))
    if not_recorded is not None:
        # #1087: last, after NEXT STEP, so it is what the owner reads.
        logger.error("%s", _split_not_recorded_message(
            args, config, not_recorded, threshold, shares,
            out_dir / f"{args.repo}-share-1-card.txt",
        ))
        return 1
    return 0


def _split_not_recorded_message(
    args: argparse.Namespace,
    config: LCSASConfig | None,
    why: str,
    threshold: int,
    shares: int,
    card: Path,
) -> str:
    """What to do when ``password split`` wrote cards it could not record
    (#1087): keep the cards, do not split again, record this split from
    one card with ``--record-existing`` (which makes no new shares)."""
    import shlex

    name = args.repo
    globals_ = _typed_globals(args, config_loaded=config is not None)
    split, cfg_k, cfg_n = (config.repo_split(name) if config is not None
                           else (False, 0, 0))
    record = (
        f"lcsas{globals_} password split --repo {shlex.quote(name)} "
        f"--record-existing --share-file {shlex.quote(str(card))}"
    )
    if split and (cfg_k, cfg_n) == (threshold, shares):
        steps = ("Record this split from one of its cards (this makes no "
                 f"new shares): {record}")
    else:
        steps = (f"First set split = true, split_threshold = {threshold} "
                 f"and split_shares = {shares} under [repos.{name}] in "
                 "lcsas.toml (the NEXT STEP above): recording checks the "
                 "cards against them. Then record this split from one of "
                 f"its cards (this makes no new shares): {record}")
    return (
        f"{why} The {shares} cards in {card.parent} are good: keep them, "
        "and hand them out as planned. Do NOT run 'password split' again: "
        "a new split makes new cards that cannot be combined with these. "
        f"{steps}"
    )


def cmd_key_unsplit(args: argparse.Namespace) -> int:
    """Clear a repository's recorded password split (#681).

    The record (KEY-08) is what burned discs derive their share-card
    instructions from, and what the burn's drift check compares the config
    against.  When a split is abandoned (the cards were never handed out,
    or the owner went back to a single password), this is the command
    that makes the catalog agree.  It asks first, and logs one audit line
    naming what was cleared.
    """
    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import password_states, set_split

    config = _load_config_opt(args)
    db_path = _resolve_db_path(args, config)
    # No catalog: say so, don't make one.
    with _open_catalog(args, mode="write-existing", db_path=db_path) as conn:
        try:
            join = TableJoin.of(conn, config, reads=Reads.NONE)
            repo = join.find(args.repo)
        except ValueError as exc:
            logger.error("%s", exc)
            return 1
        if repo is None:
            logger.error(
                "Repository '%s' is not registered in the catalog at %s. "
                "See `lcsas repo list`.", args.repo, db_path,
            )
            return 1
        doubt = join.mirror_doubt(args.repo, repo)
        if doubt is not None:
            logger.error("%s Nothing was cleared.", doubt)
            return 1
        record = password_states(conn).record_for(repo.repo_id)
        if record is None:
            logger.info(
                "The catalog records no password split for repository '%s'. "
                "Nothing to clear.", repo.name,
            )
            return 0

        logger.warning(
            "Repository '%s' has a recorded %d-of-%d split (split ID %05d, "
            "on %s). Clearing it means burned discs will tell the heir the "
            "password is NOT split. Its share cards are not touched.",
            repo.name, record.k, record.n, record.split_id,
            str(record.made),
        )
        if not args.yes:
            try:
                confirmed = _confirm(
                    "Type 'yes' to clear the recorded split, or anything else "
                    "to cancel: "
                )
            except EOFError:
                logger.error(
                    "No terminal available for confirmation (redirected "
                    "input). Pass --yes to clear without asking."
                )
                return 1
            if not confirmed:
                logger.info("Nothing cleared.")
                return 0

        # Under the repo_id, and under the name for a record an earlier
        # build made (#571), as `repo remove` does.
        set_split(conn, repo.repo_id, None, commit=False)
        conn.commit()

    from datetime import UTC, datetime
    logger.warning(
        "AUDIT %s password unsplit: cleared the recorded %d-of-%d split of "
        "repository '%s' (id %s, split ID %05d, split on %s).",
        datetime.now(UTC).isoformat(timespec="seconds"), record.k,
        record.n, repo.name, repo.repo_id, record.split_id,
        str(record.made),
    )
    table = (
        f"[repos.{args.repo}]"
        if config is not None and args.repo in config.repositories
        else f"the repository's [repos.<name>] table ('{repo.name}' in the catalog)"
    )
    # #1291: unsplit is also the first step of recording the same split
    # again (a split recorded by rc15 or older from cards that print no
    # date), and then split must stay true: name both cases.
    import shlex

    again = (
        f"lcsas{_typed_globals(args, config_loaded=config is not None)} "
        f"password split --repo {shlex.quote(args.repo)} --record-existing "
        "--share-file <one of its cards>"
    )
    print(
        f"NEXT STEP: if the password is no longer split, make sure split is "
        f"false for this repository in lcsas.toml ({table}, else "
        f"[defaults]), so the config and the catalog agree. If you are "
        f"recording the same split again, leave split = true and record it "
        f"now from one of its cards (this makes no new shares): {again}"
    )
    return 0


def cmd_key_combine(args: argparse.Namespace) -> int:
    """Reconstruct a repository password from K SLIP-0039 share mnemonics.

    stdout carries the rebuilt password and nothing else: a script runs
    ``lcsas password combine > pw``, so every message, log line included, goes
    to stderr.  On failure stdout stays empty.
    """
    with log_to_stderr():
        return _key_combine(args)


def _key_combine(args: argparse.Namespace) -> int:
    from lcsas.keyshare import (
        KeyShareError,
        check_share,
        decode_master_secret,
        decode_share_text,
        extract_mnemonic,
        read_share_stream,
        recover_secret,
        split_shares,
    )

    mnemonics: list[str] = []
    labels: list[str] = []
    if args.share_files:
        for sf in args.share_files:
            if not sf.exists():
                logger.error("Share file does not exist: %s", sf)
                return 1
            # Each file is one share: a bare mnemonic file or a printed
            # share card.  extract_mnemonic ignores card header/prose,
            # expands 4-letter prefixes, keeps a share line with typos for
            # the check below to name, and raises KeyShareError (naming the
            # file + word count) on a truncated/prose-only file.
            # #967: UTF-16 (PowerShell's `>`) and non-text bytes are read
            # as the C combiner reads them.
            text = decode_share_text(sf.read_bytes())
            try:
                mnemonics.append(
                    extract_mnemonic(text, source=str(sf), keep_mistyped=True)
                )
            except KeyShareError as e:
                logger.error("%s", e)
                return 1
            labels.append(str(sf))
    else:
        # No --share-file: read shares from stdin, a share a line or a
        # card's rows of words.  Skip blanks and card prose so
        # `cat card1 card2 | ...` works; keep a share that is nearly all
        # share words, so a typo is named below rather than the share
        # silently dropped (the C combiner's rule).
        shares, _skipped = split_shares(read_share_stream(sys.stdin))
        for lineno, mnemonic in shares:
            mnemonics.append(mnemonic)
            labels.append(f"stdin line {lineno}")

    if not mnemonics:
        logger.error(
            "No shares supplied. Pass one or more --share-file, or pipe "
            "shares on stdin (one mnemonic per line)."
        )
        return 1

    # Per-share pre-pass: validate each share independently and print a
    # named verdict, so a single mistyped card is pinpointed (file + word
    # position + token) instead of collapsing into one generic failure.
    # Verdicts go to stderr so stdout stays password-only (the combiner's
    # raw-bytes contract); mirrors the C lcsas-shares pre-pass.
    any_bad = False
    for label, mnemonic in zip(labels, mnemonics, strict=True):
        reason = check_share(mnemonic)
        if reason is None:
            print(f"share ({label}): OK", file=sys.stderr)
        else:
            print(f"share ({label}): {reason}", file=sys.stderr)
            any_bad = True
    if any_bad:
        logger.error(
            "One or more shares failed individual validation; fix the "
            "flagged words above and retry."
        )
        return 1

    try:
        master_secret = recover_secret(mnemonics)
        password = decode_master_secret(master_secret)
    except KeyShareError as e:
        logger.error(
            "Could not reconstruct the password: %s\n"
            "Check that you supplied at least the threshold (K) of valid, "
            "uncorrupted shares from the SAME split.", e
        )
        return 1

    if args.out is not None:
        _write_private_file(args.out, password)
        print(
            f"Reconstructed password written to {args.out} (mode 0600).",
            file=sys.stderr,
        )
    else:
        # Raw bytes: a password may not be valid UTF-8 and must not gain a
        # trailing newline, or it would no longer match the original.
        sys.stdout.buffer.write(password)
        sys.stdout.buffer.flush()
    return 0


def cmd_key_verify(args: argparse.Namespace) -> int:
    """Verify that shares (or a password file) unlock a repository.

    The annual password drill (docs/development/recovery/READINESS_CHECKLIST.txt): reconstruct
    the password from the supplied shares/cards (or read --password-file), then
    authenticate it against the repo's real ``keys/`` files.  Exit code is the
    contract — rc 0 only when the password actually unlocks the repo.
    """
    from lcsas.keyshare import (
        KeyShareError,
        decode_master_secret,
        decode_share_text,
        extract_mnemonic,
        recover_secret,
        share_identifier,
    )
    from lcsas.utils.fs import read_repo_key_ids

    config = _load_config_opt(args)
    if config is None:
        _log_no_config("password verify")
        return 1
    if bool(args.share_files) == bool(args.password_file):
        logger.error(
            "Pass EITHER one or more --share-file (to reconstruct), OR a "
            "single --password-file (to test directly)."
        )
        return 1

    repo_cfg = config.repositories.get(args.repo)
    if repo_cfg is None:
        logger.error(
            "Repository '%s' is not defined in the config file.", args.repo
        )
        return 1

    # Resolve the candidate password.
    if args.password_file is not None:
        if not args.password_file.exists():
            logger.error("Password file does not exist: %s", args.password_file)
            return 1
        password = _read_password_file(args.password_file)
        n_shares = 0
    else:
        mnemonics: list[str] = []
        for sf in args.share_files:
            if not sf.exists():
                logger.error("Share file does not exist: %s", sf)
                return 1
            try:
                # #1220: read as the combiners read a card (#967).
                mnemonics.append(
                    extract_mnemonic(
                        decode_share_text(sf.read_bytes()), source=str(sf)
                    )
                )
            except KeyShareError as e:
                logger.error("%s", e)
                return 1
        try:
            password = decode_master_secret(recover_secret(mnemonics))
        except KeyShareError as e:
            logger.error(
                "Reconstruction failed: %s\n"
                "Supply at least the threshold (K) of valid shares from the "
                "SAME split.", e,
            )
            return 1
        n_shares = len(mnemonics)

    keys_dir = repo_cfg.mirror_path / "keys"
    err = _verify_password_unlocks_repo(
        keys_dir, password, args.repo, for_split=False,
        source=("the password in this file" if not n_shares else
                f"the password these {n_shares} share(s) rebuild"),
    )
    if err is not None:
        logger.error("%s", err)
        return 1

    if n_shares:
        # #1211: cards of a split other than the one the discs name.
        _say_other_split(args, config, share_identifier(mnemonics[0]))
    # #1220: not a stray file beside them (.DS_Store).
    n_keys = len(read_repo_key_ids(repo_cfg.mirror_path))
    # #1003: say what was checked.  The mirror holds today's key files.
    checked = (
        f"({n_keys} key file(s) checked against the mirror; a disc burned "
        "before a password change opens only with the password of its day)."
    )
    if n_shares:
        print(
            f"OK: these {n_shares} share(s) reconstruct the password that "
            f"unlocks '{args.repo}' {checked}"
        )
    else:
        print(f"OK: the password unlocks '{args.repo}' {checked}")
    return 0


def _say_other_split(
    args: argparse.Namespace, config: LCSASConfig, split_id: int,
) -> None:
    """#1211: warn when the cards ``password verify`` was given are of
    another split than the one the catalog records for ``--repo``: discs
    staged since name the recorded split ID, and cards of two splits do
    not combine.  Silent when there is no catalog, it cannot be read, or
    it records no split."""
    import shlex

    from lcsas.config.table_join import Reads, TableJoin
    from lcsas.db.password_state import password_states
    from lcsas.exceptions import LcsasError

    db_path = _resolve_db_path(args, config)
    if not db_path.exists():
        return
    try:
        with _open_catalog(args, config, mode="read", db_path=db_path) as conn:
            repo = TableJoin.of(conn, config, reads=Reads.NONE).find(args.repo)
            record = (password_states(conn).record_for(repo.repo_id)
                      if repo is not None else None)
    except (LcsasError, sqlite3.Error, ValueError, OSError) as e:
        logger.debug("No split ID check: %s", e)
        return
    if record is None or record.split_id == split_id:
        return
    globals_ = _typed_globals(args)
    name = shlex.quote(args.repo)
    logger.warning(
        "These cards are of split %05d, but the catalog records split %05d "
        "of repository '%s' (%d-of-%d, split on %s): discs staged since "
        "then name split ID %05d, and cards of two splits cannot be combined. "
        "Make sure every share holder has a card of split %05d. If no card "
        "of split %05d was handed out, record the split of these cards "
        "instead, leaving split = true in lcsas.toml: lcsas%s password "
        "unsplit --repo %s, then lcsas%s password split --repo %s "
        "--record-existing --share-file %s",
        split_id, record.split_id, args.repo, record.k,
        record.n, record.made.on_day if record.made is not None else None,
        record.split_id,
        record.split_id, record.split_id, globals_, name, globals_, name,
        shlex.quote(str(args.share_files[0])),
    )
