"""Tarball-install helper scripts bundled inside the wheel.

v0.5.49: these scripts traditionally lived only in
`scripts/tarball/` (outside the wheel) and were installed to
`/opt/netgen-server/bin/` by the tarball installer at server
install time. That created a self-update gap: improvements
shipped in the wheel never reached the installed scripts.

Now they're ALSO bundled here as package data: netgen-upgrade
continues with the one of the wheel, and at server startup
`_ensure_netgen_upgrade_script_deployed()` (in run_tgen_server.py)
copies all three into `/opt/netgen-server/bin/` when they differ
from what's already there.

Keep the files here and in `scripts/tarball/` byte-identical — a
regression test pins this.
"""
