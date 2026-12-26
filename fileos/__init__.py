"""FileOS builders and helpers.

The disk-editing SDK/CLI is Go (`cmd/vmfilemod`, `internal/filemod`); the Python package only
contains the additive from-empty-disk builders (`fileos/builder/fileos_scratch.py`), the
kernel build scripts and the evcore asset fetcher. The e2e boot/verify flows are Go too
(`cmd/fileos-e2e`).
"""
__version__ = "0.1.0"
