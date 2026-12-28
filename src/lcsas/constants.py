"""LCSAS constants — volume statuses, media types, and other literals."""

from __future__ import annotations

# Volume lifecycle statuses
STATUS_STAGING = "STAGING"
STATUS_BURNING = "BURNING"
STATUS_BURNED = "BURNED"
STATUS_VERIFIED = "VERIFIED"
STATUS_CONSOLIDATING = "CONSOLIDATING"
STATUS_DEPRECATED = "DEPRECATED"
# Volume-wide DESTROYED is no longer in the status graph (#907): no
# command writes it.  It stays a valid schema value (old catalogs, and
# the tier-1 reader's filter), so readers still treat it as out of service.
STATUS_DESTROYED = "DESTROYED"

# Display-only status for a lost volume: a burned volume with no disc left
# in service.  It is never stored: the catalog records a lost volume as
# DEPRECATED with the deprecated_cause CAUSE_LAST_DISC_LOST
# (Q33, docs/adr/0003-lost-volumes-are-not-a-schema-state.md).  The one
# predicate that decides it is lcsas.db.queries.get_lost_volume_ids.
DISPLAY_STATUS_LOST = "LOST"

# volumes.deprecated_cause (schema v13, #1334): why a DEPRECATED volume is
# deprecated.  Its packs are on other volumes, or its last disc in service
# went.
CAUSE_CONSOLIDATED = "consolidated"
CAUSE_LAST_DISC_LOST = "last-disc-lost"

# Start of the NOTE event detail written when a volume's last in-service
# disc is recorded deprecated, destroyed or lost, and of the one a catalog
# rebuild writes on a volume of unknown burn state (#758).  They are for
# people; only db/old_catalogs.py reads them, in a catalog older than v13.
# Older catalogs carry "auto-deprecated: last physical copy ..." so only
# this prefix is matched.
AUTO_DEPRECATED_NOTE_PREFIX = "auto-deprecated:"
REBUILD_UNKNOWN_NOTE_PREFIX = "Catalog rebuild: burn state unknown"

# Burn session statuses
SESSION_STAGED = "STAGED"
SESSION_PARTIAL = "PARTIAL"
SESSION_COMPLETE = "COMPLETE"
SESSION_CLEANED = "CLEANED"

#: #1302: how many days a pack may wait for a disc at a location before
#: ``status``, ``scan`` and a stage that leaves it out say to stage it now,
#: however full its disc is.
PACK_WAIT_DAYS = 180

# Event types
EVENT_NOTE = "NOTE"
EVENT_VERIFY_PASS = "VERIFY_PASS"
EVENT_VERIFY_FAIL = "VERIFY_FAIL"
EVENT_VERIFY_FAIL_REBURN = "VERIFY_FAIL_REBURN"

# Common thresholds
HASH_VERIFICATION_SIZE_THRESHOLD = 500_000_000  # 500 MB
METADATA_RESERVE_DEFAULT_MB = 104_857_600  # 100 MB (in bytes)
SQLITE_BATCH_SIZE = 900  # Conservative batch size (999 - buffer)

# Default configuration
DEFAULT_MEDIA_TYPE = "MDISC100"
DEFAULT_ECC_REDUNDANCY_PCT = 20
