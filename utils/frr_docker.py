"""
FRR Docker Container Management for OSTG
Uses isolated bridge networking for network isolation
"""

import docker
import logging
import json
import time
import threading
import subprocess
import os
import re
import sys
from typing import Any, Dict, List, Optional

from utils import host_state
from utils.docker_outage import docker_reason, try_docker
from utils.vlan_names import vlan_interface

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_FRR_BUILD_DIR = "/opt/netgen"
_FRR_BUILD_ATTEMPTED = False  # one-shot per process — don't loop on failures

_FRR_IMAGE_TAG = "netgen-frr:latest"
_FRR_LEGACY_IMAGE_TAG = "ostg-frr:latest"

# v0.5.428: the server package carries the ready-made FRR image, so a
# server without internet access doesn't need `docker build` (which pulls
# alpine + apk packages). build-server-tarball.yml writes both files.
# Wheel-only and legacy installs don't have them.
_NETGEN_SERVER_ROOT = "/opt/netgen-server"
_FRR_IMAGE_SUBDIR = os.path.join("share", "netgen", "frr-image")
_FRR_IMAGE_ARCHIVE = "netgen-frr-image.tar.gz"
_FRR_IMAGE_META = "netgen-frr-image.json"
# docker-py's default read timeout is 60 s and the daemon sends nothing
# until the load is done; a slow disk needs longer than that.
_FRR_IMAGE_LOAD_TIMEOUT_SEC = 600

# Held while the FRR image is loaded or built. The startup refresh thread,
# device applies and DHCP starts can all get there at the same time.
# Re-entrant: _try_build_frr_image holds it around _build_frr_image_now.
_FRR_IMAGE_LOCK = threading.RLock()
_FRR_IMAGE_FAILURES = 0  # attempts of _build_frr_image_now that got no image


# v0.5.419 (audit stream-GG4 + GG5): vtysh returns rc=0 even when
# it rejects individual lines with `% Unknown command`, `% Error`,
# `% Malformed`. Pre-fix every `container.exec_run("vtysh …")` site
# in this file trusted the exit code alone — a device whose
# `_configure_interfaces` emitted `% Can't find interface vlan20`
# got logged as "success" and start_frr_container proceeded to run
# BGP/OSPF configurators against a half-configured container. Same
# marker set as v0.5.403 BGP T2, v0.5.416 OSPF EE2, v0.5.417
# ISIS FF3.
_VTYSH_ERROR_MARKERS = (
    "% Unknown command",
    "% Malformed",
    "% Configuration failed",
    "% Invalid",
    "% Ambiguous command",
    "% Incomplete command",
    "% Command incomplete",
    "% Error",
)


def _vtysh_output_has_error(output: str) -> bool:
    if not output:
        return False
    for _line in output.splitlines():
        _stripped = _line.strip()
        if not _stripped.startswith("%"):
            continue
        for _marker in _VTYSH_ERROR_MARKERS:
            if _marker in _stripped:
                return True
    return False


# v0.5.428: inbound permit-all policy for BGP neighbors.
#
# The netgen-frr image runs FRR 8.5 with `frr defaults traditional`,
# where `bgp ebgp-requires-policy` is ON: an eBGP neighbor/AF with no
# inbound policy DISCARDS every UPDATE it receives (and one with no
# outbound policy advertises nothing). `show bgp summary` shows
# "(Policy)" in State/PfxRcd while the session is Established, so the
# status API reported a healthy peer that silently dropped every route
# the DUT sent. Route pools attach RM-IMPORT-<slug> in / RM-EXPORT-<slug>
# out per AF, but a neighbor/AF with no pools had no inbound policy.
#
# Every neighbor-config generator now attaches this match-less
# permit-all route-map inbound (route-pool configure replaces it with
# RM-IMPORT-<slug>, which also accepts everything; pool cleanup puts it
# back). Outbound policy is deliberately untouched — we do NOT use
# `no bgp ebgp-requires-policy`, because configure_bgp_for_device emits
# `network <connected-subnet>` statements that would then start being
# advertised to eBGP peers that receive nothing today.
#
# A dedicated name instead of the template's PERMIT_ALL: that map has
# `match ip address PERMIT_ALL` against an access-list the template
# declares in non-FRR syntax (`ip access-list standard ...`), and an
# IPv4 match can never permit IPv6 routes. A route-map entry with no
# match clause matches every prefix of every AF. It is harmless on
# iBGP neighbors (no set clauses → no-op), so it is applied uniformly
# and the cleanup path doesn't need to know the peer type.
BGP_INBOUND_PERMIT_ALL_RM = "NETGEN-IMPORT-ALL"


def bgp_inbound_permit_all_rm_lines() -> List[str]:
    """Config-node vtysh lines that (re)define the inbound permit-all
    route-map. Idempotent: re-entering an existing entry changes
    nothing. Must be emitted in CONFIG node (e.g. right after
    `configure terminal`); leaves vtysh back in CONFIG node."""
    return [f"route-map {BGP_INBOUND_PERMIT_ALL_RM} permit 10", "exit"]


def bgp_inbound_permit_all_neighbor_line(neighbor_ip: str) -> str:
    """Address-family-node line binding the permit-all map inbound.
    FRR replaces any existing inbound route-map, so re-applying is
    idempotent."""
    return f"neighbor {neighbor_ip} route-map {BGP_INBOUND_PERMIT_ALL_RM} in"


def bgp_inbound_permit_all_afs(neighbor_ip: str) -> List[str]:
    """Unicast AFs ("ipv4" / "ipv6") a neighbor needs the inbound
    permit-all in.

    Its own family, plus ipv4 unicast for an IPv6 neighbor: with FRR's
    default `bgp default ipv4-unicast` (on under `frr defaults
    traditional`), `neighbor <v6> remote-as X` at router level also
    activates the IPv6 neighbor in ipv4 unicast. Binding only ipv6
    left that AF with no inbound policy, so a DUT negotiating IPv4
    unicast on the IPv6 session had every IPv4 route discarded. The
    activation itself is left alone (deactivating would change what
    is negotiated and advertised); binding an inbound map in an AF
    that turns out not to be activated is a no-op in FRR."""
    return ["ipv6", "ipv4"] if ":" in (neighbor_ip or "") else ["ipv4"]


# v0.5.419 (audit stream-GG2): container_name → device_id strip
# helper. Pre-fix, `configure_bgp_neighbor` and friends only
# stripped the `ostg-frr-` prefix, so DHCP-client devices
# (container name `dhcp-frr-<id>`) produced polluted device_ids
# like `dhcp-frr-<uuid>` which cascaded into VRF-probe-reports-
# absent → BGP in default VRF, and router-id fallback-to-192.168.0.2
# (GG7). This helper handles both known prefixes.
_CONTAINER_NAME_PREFIXES = ("ostg-frr-", "dhcp-frr-")


def _server_is_reached_over(iface_name: str) -> bool:
    """Would the server itself be cut off without this card or VLAN? Yes
    when that can't be told."""
    from flask import has_request_context, request
    from utils.dpdk_bind_safety import (
        SafetyCheckError, collect_address_iface, collect_management_ifaces,
        main_name,
    )
    remote = local = None
    if has_request_context():
        remote = request.remote_addr
        try:
            local = request.environ["werkzeug.socket"].getsockname()[0]
        except Exception:
            pass
    connections = [(remote, local)]
    ssh = os.environ.get("SSH_CONNECTION", "").split()
    if len(ssh) == 4:       # client, its port, this server, port
        connections.append((ssh[0], ssh[2]))
    try:
        name = main_name(iface_name) or iface_name
        for remote, local in connections:
            # The device's address is on the card by now, so a caller in
            # that network seems to come in over it. The address that was
            # called tells the card; the caller's only when that is unknown.
            known = collect_address_iface(local)
            if name in collect_management_ifaces(
                    remote_addr=None if known else remote,
                    local_addr=local):
                return True
        return False
    except SafetyCheckError as exc:
        logger.warning(f"[VRF] could not check {iface_name}: {exc}")
        return True


def is_in_table_of(iface_name: str, device_id: str) -> bool:
    """Is the card or VLAN in this device's own routing table (VRF)? Then
    nobody reaches the server over it, and a default route on it is one that
    its DHCP client left behind."""
    from utils import dpdk_bind_safety
    try:
        return os.path.basename(os.readlink(
            f"{dpdk_bind_safety.SYS_NET}/{iface_name}/master"
        )) == FRRDockerManager._vrf_name(None, device_id)
    except OSError:
        return False


def is_the_servers(iface_name: str, device_id: str = "") -> bool:
    """Must nothing be taken off this card or VLAN, because the server itself
    is reached over it?"""
    return not is_in_table_of(iface_name, device_id) \
        and _server_is_reached_over(iface_name)


def _strip_container_prefix(container_name: str) -> str:
    """Return the device_id substring of a container name, stripping
    whichever known prefix matched. If no known prefix matches, return
    the name unchanged (callers get a stable identifier instead of a
    half-stripped one)."""
    if not container_name:
        return container_name
    for _p in _CONTAINER_NAME_PREFIXES:
        if container_name.startswith(_p):
            return container_name[len(_p):]
    return container_name


# v0.5.419 (audit stream-GG6): shared threading-based timeout wrapper
# around `container.exec_run`. Pre-fix, 20+ exec_run sites in this
# file called the method with no `timeout=` kwarg (and `exec_run` has
# no such parameter in current docker-py — GG12). A stuck mgmtd /
# zebra / bgpd pinned the Flask worker that called the method until
# netgen-server itself was restarted. Same shape as the
# `exec_run_with_timeout` helper that `utils/isis.py::
# configure_isis_neighbor` already uses locally; promoted here so
# the whole module shares it.
def _exec_run_with_timeout(container, cmd, timeout_sec: float = 15.0):
    """Run `container.exec_run(cmd)` on a daemon thread; return the
    result object, or `None` if the exec hung past `timeout_sec`.
    Exceptions raised by the exec are re-raised in the caller
    thread. On timeout the thread is left running (docker-py's
    exec is not interruptible), but Flask gets its worker back."""
    _result = [None]
    _exc = [None]

    def _runner():
        try:
            _result[0] = container.exec_run(cmd)
        except Exception as _e:
            _exc[0] = _e

    _t = threading.Thread(target=_runner, daemon=True)
    _t.start()
    _t.join(timeout=timeout_sec)
    if _t.is_alive():
        logger.warning(
            f"[FRR] exec_run exceeded {timeout_sec}s timeout "
            f"(v0.5.419 audit stream-GG6); abandoning worker thread "
            f"and returning None to caller"
        )
        return None
    if _exc[0] is not None:
        raise _exc[0]
    return _result[0]


def _deploy_frr_assets_from_wheel(dest_dir=_FRR_BUILD_DIR):
    """Copy Dockerfile.frr + ostg_docker/ from the wheel-installed
    location into ``dest_dir`` so `docker build` has something to chew on.

    Why this lives here AND in install_ostg_complete.py: the §9a wheel-only
    upgrade path (`pip install --upgrade <new.whl> + systemctl restart`)
    doesn't run install_ostg_complete.py, so /opt/netgen/Dockerfile.frr
    can stay missing or stale after an upgrade. Same self-heal pattern as
    `_ensure_dpdk_tree_deployed` in run_tgen_server.py — the wheel is the
    canonical source.

    Returns True if Dockerfile.frr ends up in place, False otherwise.
    """
    import shutil
    try:
        import ostg_docker as _od
    except Exception as e:
        logger.warning(f"[FRR BUILD] ostg_docker package not importable: {e}")
        return False

    src_dir = os.path.dirname(os.path.abspath(_od.__file__))
    dockerfile_src = os.path.join(src_dir, "Dockerfile.frr")
    if not os.path.isfile(dockerfile_src):
        logger.warning(f"[FRR BUILD] {dockerfile_src} missing in wheel")
        return False

    try:
        os.makedirs(dest_dir, exist_ok=True)
        # 1. The full ostg_docker/ subtree (start-frr.sh + frr.conf.template
        #    are referenced by Dockerfile.frr's COPY directives).
        dst_pkg = os.path.join(dest_dir, "ostg_docker")
        if os.path.isdir(dst_pkg):
            shutil.rmtree(dst_pkg)
        shutil.copytree(src_dir, dst_pkg)
        for f in os.listdir(dst_pkg):
            if f.endswith(".sh"):
                os.chmod(os.path.join(dst_pkg, f), 0o755)
        # 2. Publish Dockerfile.frr + start-frr.sh + frr.conf.template
        #    at the install root — that's where `docker build -f
        #    Dockerfile.frr .` expects them when the build context
        #    is the install root.
        for f in ("Dockerfile.frr", "start-frr.sh", "frr.conf.template"):
            s = os.path.join(src_dir, f)
            if os.path.isfile(s):
                d = os.path.join(dest_dir, f)
                shutil.copy2(s, d)
                if f.endswith(".sh"):
                    os.chmod(d, 0o755)
        logger.info(f"[FRR BUILD] Deployed FRR assets from {src_dir} → {dest_dir}")
        return os.path.isfile(os.path.join(dest_dir, "Dockerfile.frr"))
    except (OSError, PermissionError) as e:
        logger.warning(f"[FRR BUILD] Deploy to {dest_dir} failed: {e}")
        return False


def _try_build_frr_image(client):
    """Last-ditch self-heal: load netgen-frr:latest from the server
    package's image archive, or build it from the wheel's bundled
    Dockerfile.frr, when no FRR image is present locally.

    Without this, the very first BGP/OSPF apply on a freshly-installed
    server fails with "Failed to create FRR container — FRR manager
    returned None" because docker tries to pull `ostg-frr:latest` from
    Docker Hub (no such public image exists) and gets a 404. The
    operator then has to SSH in and `docker build` by hand — a
    documented step the install dialog used to do, but which the
    §9a wheel-only upgrade path silently skipped.

    ⚠ Call from ``start_frr_container`` only — NEVER from
    ``_resolve_frr_image`` / ``FRRDockerManager.__init__``. v0.2.18
    learned this the hard way: monitors (bgp/ospf/isis) instantiate
    FRRDockerManager at server startup, which called this helper,
    which blocked Flask from binding port 5050 for 2-3 minutes
    while the build ran. By the time the operator hit the GUI the
    server looked offline.

    Build can take 2–3 minutes (alpine apk install of frr + tools).
    Runs at most once per process (``_FRR_BUILD_ATTEMPTED`` guard) —
    if it fails, subsequent FRR-start calls return None immediately
    rather than retrying a multi-minute build on every device apply.
    A call that arrives while the first attempt is still running waits
    for it and then uses its image.

    The build runs with ``--network=host`` semantics (network_mode='host')
    so the apk fetch inside the build container inherits the host's
    /etc/resolv.conf. Without this, docker's default bridge DNS can
    fail to resolve Alpine CDN mirrors on hosts behind corporate
    DNS (e.g. Juniper internal). Confirmed on svl-hp-ai-srv02:
    APKINDEX fetch failed with "temporary error (try again later)"
    repeatedly until `--network=host` was added.

    Returns the tag string ("netgen-frr:latest") on success, None on
    failure.
    """
    global _FRR_BUILD_ATTEMPTED
    with _FRR_IMAGE_LOCK:
        if _FRR_BUILD_ATTEMPTED:
            try:
                client.images.get(_FRR_IMAGE_TAG)
                return _FRR_IMAGE_TAG
            except Exception:
                return None
        _FRR_BUILD_ATTEMPTED = True
        return _build_frr_image_now(client, reason="no FRR image found locally")


# Docker image labels that record what the image was built from. They let
# the startup self-heal detect a wheel upgrade that changed the image's
# files (e.g. v0.2.27 adding dhclient/dnsmasq) and rebuild the image,
# instead of silently keeping the stale one.
#
# dockerfile_sha covers Dockerfile.frr only, so it missed fixes that were
# made in frr.conf.template or start-frr.sh. context_sha (v0.5.428) covers
# all files that go into the image. Same list and hash in
# scripts/tarball/netgen-install and build-server-tarball.yml.
_FRR_DOCKERFILE_LABEL = "netgen.dockerfile_sha"
_FRR_CONTEXT_LABEL = "netgen.context_sha"
_FRR_CONTEXT_FILES = ("Dockerfile.frr", "frr.conf.template", "start-frr.sh")


def _dockerfile_sha(path):
    """SHA-256 of a Dockerfile's bytes, or None if unreadable."""
    import hashlib
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except Exception:
        return None


def _frr_image_labels(context_dir):
    """The labels of an image built from `context_dir`; {} when its
    Dockerfile.frr can't be read. context_sha is the same as
    `sha256sum Dockerfile.frr frr.conf.template start-frr.sh | sha256sum`."""
    import hashlib
    shas = [_dockerfile_sha(os.path.join(context_dir, f)) for f in _FRR_CONTEXT_FILES]
    if not shas[0]:
        return {}
    labels = {_FRR_DOCKERFILE_LABEL: shas[0]}
    if all(shas):
        listing = "".join(f"{sha}  {f}\n" for sha, f in zip(shas, _FRR_CONTEXT_FILES))
        labels[_FRR_CONTEXT_LABEL] = hashlib.sha256(listing.encode()).hexdigest()
    return labels


def _find_bundled_frr_image():
    """The FRR image archive that came with the server package, as
    {"archive": path, "archive_sha256": …, "context_sha": …}, or None
    (wheel-only and legacy installs, or an unreadable description).

    Looked up under the install root this process runs from
    (<root>/netgen-venv), then /opt/netgen — netgen-install symlinks it
    to the install root — then the documented /opt/netgen-server.
    """
    roots = []
    venv = os.path.normpath(sys.prefix)
    if os.path.basename(venv) == "netgen-venv":
        roots.append(os.path.dirname(venv))
    roots += [_FRR_BUILD_DIR, _NETGEN_SERVER_ROOT]
    for root in roots:
        image_dir = os.path.join(root, _FRR_IMAGE_SUBDIR)
        archive = os.path.join(image_dir, _FRR_IMAGE_ARCHIVE)
        if not os.path.isfile(archive):
            continue
        try:
            with open(os.path.join(image_dir, _FRR_IMAGE_META), encoding="utf-8") as f:
                meta = json.load(f)
            return {
                "archive": archive,
                "archive_sha256": str(meta["archive_sha256"]),
                "context_sha": str(meta["context_sha"]),
            }
        except Exception as e:
            logger.warning(f"[FRR IMAGE] Ignoring {archive}: its description is unusable ({e!r})")
    return None


def _local_frr_image(client):
    """The local netgen-frr:latest; None when absent or unreadable."""
    try:
        return client.images.get(_FRR_IMAGE_TAG)
    except Exception:
        return None


def _bundle_matches(bundle, want):
    """Is the package's archive made of the files with the labels `want`?"""
    return bool(bundle and bundle["context_sha"] == want.get(_FRR_CONTEXT_LABEL))


def _frr_image_is_current(image, want, bundle):
    """Is `image` made of the files with the labels `want`?

    An image from before v0.5.428 has only the Dockerfile label. That stays
    good enough, so an upgrade doesn't rebuild every existing image, unless
    the package has the right image at hand (loading needs no internet)."""
    have = image.labels or {}
    if have.get(_FRR_CONTEXT_LABEL) and want.get(_FRR_CONTEXT_LABEL):
        return have[_FRR_CONTEXT_LABEL] == want[_FRR_CONTEXT_LABEL]
    return (have.get(_FRR_DOCKERFILE_LABEL) == want.get(_FRR_DOCKERFILE_LABEL)
            and not _bundle_matches(bundle, want))


def _no_local_frr_image(client):
    """True only when Docker positively says that neither FRR tag exists."""
    for tag in (_FRR_IMAGE_TAG, _FRR_LEGACY_IMAGE_TAG):
        try:
            client.images.get(tag)
            return False
        except docker.errors.ImageNotFound:
            continue
        except Exception:
            return False
    return True


def _tag_legacy_frr_image(image):
    try:
        image.tag("ostg-frr", tag="latest")
    except Exception as e:
        logger.debug(f"[FRR BUILD] legacy ostg-frr tag failed: {e}")


def _load_bundled_frr_image(client, bundle):
    """`docker load` the package's image archive. True when
    netgen-frr:latest is the bundled image afterwards. Never raises.

    The checksum is verified before Docker sees the file, so a damaged
    archive can't replace the image that netgen-frr:latest points at."""
    import hashlib
    archive = bundle["archive"]
    api = getattr(client, "api", None)
    old_timeout = getattr(api, "timeout", None)
    try:
        with open(archive, "rb") as f:
            digest = hashlib.sha256()
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != bundle["archive_sha256"]:
                logger.warning(f"[FRR IMAGE] {archive} is damaged (checksum mismatch); not loading it")
                return False
            f.seek(0)
            logger.info(f"[FRR IMAGE] Loading {_FRR_IMAGE_TAG} from {archive} (no internet needed)...")
            if isinstance(old_timeout, (int, float)):
                api.timeout = max(old_timeout, _FRR_IMAGE_LOAD_TIMEOUT_SEC)
            client.images.load(f)
        image = client.images.get(_FRR_IMAGE_TAG)
        have = (image.labels or {}).get(_FRR_CONTEXT_LABEL)
        if have != bundle["context_sha"]:
            logger.warning(
                f"[FRR IMAGE] {archive} loaded, but {_FRR_IMAGE_TAG} has label "
                f"{have or 'none'} instead of {bundle['context_sha']}"
            )
            return False
        _tag_legacy_frr_image(image)
        logger.info(f"[FRR IMAGE] Loaded {_FRR_IMAGE_TAG} (id={image.short_id})")
        return True
    except Exception as e:
        logger.warning(f"[FRR IMAGE] Could not load {archive}: {e}")
        return False
    finally:
        if isinstance(old_timeout, (int, float)):
            api.timeout = old_timeout


def _build_frr_image_now(client, reason="", refresh=False):
    """Get a netgen-frr:latest (also tagged ostg-frr:latest):

      1. load the image archive that came with the server package, when it
         was made of the same files as the wheel has (seconds, no internet);
      2. otherwise build it (2–3 minutes, needs internet);
      3. if that fails and there is no FRR image at all, load the package's
         archive although it is older — better than no FRR.

    Device applies and DHCP starts just need an image: they take any
    netgen-frr:latest that is there once they hold the lock, usually
    because another caller got it while they waited. `refresh=True` (the
    startup stale-check) replaces an image that isn't the wheel's.

    Unguarded — callers decide when to invoke (lazy one-shot via
    _try_build_frr_image, DHCP starts, or startup stale-check via
    maybe_rebuild_frr_image). Returns the tag on success, None on failure.
    A failure leaves the local images and tags as they were.
    """
    global _FRR_IMAGE_FAILURES
    failures_before = _FRR_IMAGE_FAILURES
    with _FRR_IMAGE_LOCK:
        if not refresh:
            image = _local_frr_image(client)
            if image is not None:
                # The caller may be looking for the legacy tag.
                _tag_legacy_frr_image(image)
                return _FRR_IMAGE_TAG
            if _FRR_IMAGE_FAILURES != failures_before:
                # Failed for another caller while we waited. Trying again
                # one by one would add up to minutes for the last one.
                logger.warning("[FRR IMAGE] No FRR image: the attempt just before this one failed")
                return None
        tag = _load_or_build_frr_image(client, reason)
        if not tag:
            _FRR_IMAGE_FAILURES += 1
        return tag


def _load_or_build_frr_image(client, reason):
    """The three steps of _build_frr_image_now, which holds the lock."""
    dockerfile_path = os.path.join(_FRR_BUILD_DIR, "Dockerfile.frr")
    deployed = _deploy_frr_assets_from_wheel(_FRR_BUILD_DIR)
    if deployed and not os.path.isfile(dockerfile_path):
        logger.warning(f"[FRR BUILD] {dockerfile_path} still missing after deploy")
        deployed = False
    want = _frr_image_labels(_FRR_BUILD_DIR) if deployed else {}

    bundle = _find_bundled_frr_image()
    image = _local_frr_image(client)
    if image is not None and want and _frr_image_is_current(image, want, bundle):
        # Another thread finished the job while we waited for the lock.
        _tag_legacy_frr_image(image)
        return _FRR_IMAGE_TAG

    if _bundle_matches(bundle, want):
        if _load_bundled_frr_image(client, bundle):
            return _FRR_IMAGE_TAG
        bundle = None  # tried it; don't try the same file again below

    if deployed:
        built = _docker_build_frr_image(client, dockerfile_path, want, reason)
        if built:
            return built

    if bundle and _no_local_frr_image(client):
        logger.warning(
            f"[FRR IMAGE] Could not build {_FRR_IMAGE_TAG} and this server has no "
            f"FRR image. Loading the one from the server package instead, although "
            f"it was built for another netgen version; the next server start "
            f"with internet access rebuilds it."
        )
        if _load_bundled_frr_image(client, bundle):
            return _FRR_IMAGE_TAG
    return None


def _docker_build_frr_image(client, dockerfile_path, labels, reason=""):
    """`docker build` netgen-frr:latest (also tagged ostg-frr:latest) from
    /opt/netgen. Stamps the image with `labels` (_frr_image_labels) so a
    later wheel upgrade can detect changed files and rebuild. Returns the
    tag on success, None on failure.

    Uses network_mode='host' so apk inside the build container inherits
    the host's resolver — docker's default bridge DNS can't reach Alpine
    CDN mirrors on corporate-DNS hosts (confirmed on svl-hp-ai-srv02).
    """
    target_tag = _FRR_IMAGE_TAG
    logger.info(
        f"[FRR BUILD] Building {target_tag} from {dockerfile_path} "
        f"with --network=host ({reason}; may take 2–3 minutes)..."
    )
    try:
        # `rm=True`/`forcerm=True` clean up intermediate containers even on
        # failure. `network_mode='host'` == `docker build --network=host`.
        # `labels` lets maybe_rebuild_frr_image() tell when a wheel upgrade
        # changed the files that go into the image.
        build_kwargs = dict(
            path=_FRR_BUILD_DIR,
            dockerfile="Dockerfile.frr",
            tag=target_tag,
            rm=True,
            forcerm=True,
            pull=False,
            network_mode="host",
        )
        if labels:
            build_kwargs["labels"] = labels
        image, _logs = client.images.build(**build_kwargs)
        _tag_legacy_frr_image(image)
        logger.info(f"[FRR BUILD] Built {target_tag} successfully (id={image.short_id})")
        return target_tag
    except docker.errors.BuildError as e:
        try:
            tail = []
            for chunk in e.build_log:
                line = chunk.get("stream") or chunk.get("error") or ""
                if line.strip():
                    tail.append(line.rstrip())
                if len(tail) > 20:
                    tail = tail[-20:]
            logger.error(
                f"[FRR BUILD] BuildError: {e.msg}\n"
                f"[FRR BUILD] Last build log lines:\n" + "\n".join(tail)
            )
        except Exception:
            logger.error(f"[FRR BUILD] BuildError (no log details): {e}")
        return None
    except Exception as e:
        logger.error(f"[FRR BUILD] Unexpected error during build: {e}")
        return None


def maybe_rebuild_frr_image(client=None):
    """Startup self-heal for the 'image exists but is STALE' case.

    The lazy ``_try_build_frr_image`` only builds when NO FRR image
    exists. A §9a wheel-only upgrade that changes Dockerfile.frr (e.g.
    v0.2.27 adding dhclient/dnsmasq for DHCP), frr.conf.template or
    start-frr.sh leaves the OLD image in place, so the change never takes
    effect. This function compares the wheel's current files with the
    labels baked into the running image and replaces it if they differ
    (from the server package's image archive when that one matches, else
    by a rebuild).

    MUST be called off the main/Flask thread (it blocks 2–3 min on the
    build). run_tgen_server spawns it in a daemon thread at startup, so
    Flask binds its port immediately (the v0.2.18 startup-hang lesson).

    Returns: "rebuilt" | "current" | "missing" | "skipped" | "failed".
    """
    if client is None:
        try:
            client = docker.from_env()
        except Exception as e:
            logger.warning(f"[FRR REBUILD] Docker unavailable: {e}")
            return "skipped"

    # Make sure the wheel's files are on disk before hashing them. Under
    # the lock: a device apply may be building from the same directory.
    with _FRR_IMAGE_LOCK:
        _deploy_frr_assets_from_wheel(_FRR_BUILD_DIR)
        want = _frr_image_labels(_FRR_BUILD_DIR)
    if not want:
        logger.debug("[FRR REBUILD] No Dockerfile to hash; skipping stale-check")
        return "skipped"

    try:
        image = client.images.get("netgen-frr:latest")
    except Exception:
        # No image at all — leave it to the lazy build on first apply
        # (don't pay a 2-3 min build at every startup on hosts that
        # never use FRR/DHCP).
        logger.debug("[FRR REBUILD] netgen-frr:latest absent; lazy build will handle it")
        return "missing"

    if _frr_image_is_current(image, want, _find_bundled_frr_image()):
        logger.debug("[FRR REBUILD] FRR image matches the wheel's files; no rebuild")
        return "current"

    logger.info(
        f"[FRR REBUILD] The FRR image files changed since the running image was built "
        f"(image {_FRR_CONTEXT_LABEL}={((image.labels or {}).get(_FRR_CONTEXT_LABEL) or 'none')[:12]}, "
        f"wheel={want.get(_FRR_CONTEXT_LABEL, 'unknown')[:12]}) — replacing "
        f"netgen-frr:latest in the background. New FRR/DHCP containers will pick "
        f"up the change; existing containers keep running until recreated."
    )
    # Bypass the lazy one-shot guard — this is the explicit stale-rebuild.
    tag = _build_frr_image_now(client, reason="FRR image files changed after an upgrade",
                               refresh=True)
    return "rebuilt" if tag else "failed"


def _resolve_frr_image(client=None):
    """Pick the FRR docker image to use. Priority (pure lookup, no
    side-effects):

      1. NETGEN_FRR_IMAGE / OSTG_FRR_IMAGE env var (explicit override)
      2. netgen-frr:latest if it exists locally (new branding)
      3. ostg-frr:latest (legacy fallback) if it exists locally
      4. Legacy "ostg-frr:latest" string so the failure message reads sensibly

    ⚠ This function MUST stay side-effect-free. ``FRRDockerManager.__init__``
    calls it, and the monitor threads (bgp/ospf/isis) instantiate that
    manager during server startup. v0.2.18 added an auto-build call here;
    the build blocked startup for 2-3 minutes and the server looked
    offline from the GUI. v0.2.19 moved auto-build into
    ``start_frr_container`` where blocking is expected (operator clicked
    Apply, they're waiting on something to happen anyway).
    """
    import os as _os
    env = (
        _os.environ.get("NETGEN_FRR_IMAGE")
        or _os.environ.get("OSTG_FRR_IMAGE")
        or ""
    ).strip()
    if env:
        return env
    if client is None:
        try:
            client = docker.from_env()
        except Exception:
            return "ostg-frr:latest"
    for candidate in ("netgen-frr:latest", "ostg-frr:latest"):
        try:
            client.images.get(candidate)
            return candidate
        except Exception:
            continue
    # Neither image present locally — return the legacy default. The
    # actual auto-build runs lazily from start_frr_container() when an
    # operator first applies a BGP/OSPF device, at which point a 2-3
    # minute hang is expected by the GUI.
    return "ostg-frr:latest"


# v0.5.428: {device_id: why it has no VRF}. The container starts without one
# all the same, so nobody but the log heard of it.
_VRF_ERRORS: Dict[str, str] = {}

NO_KERNEL_VRF = "this server's kernel has no VRF support"


def _vrf_reason(error: Any) -> str:
    text = " ".join(str(error or "").split())
    if any(words in text.lower() for words in ("not supported", "unknown device type")):
        return NO_KERNEL_VRF
    return f"its own routing table (VRF) could not be set up: {text[:160] or 'see the server log'}"


def vrf_error(device_id: str) -> str:
    """Why the device has no VRF, or "" if nothing is known to be wrong.
    OSPF and IS-IS do not run without it."""
    return _VRF_ERRORS.get(device_id, "")


def missing_vrf_reason(device_id: str) -> str:
    return vrf_error(device_id) or "the device's VRF is missing on the server, start the device again"


class FRRDockerManager:
    """Manages FRR Docker containers on host networking.

    Earlier designs created an isolated docker bridge (`ostg-frr-network`,
    172.30.0.0/16) and rigged static host routes to it. The runtime now
    starts every FRR container with `network_mode='host'` so the container
    sees real interfaces (and VLAN subinterfaces) directly — the bridge
    is no longer needed and the setup helpers were removed.
    """

    # Kept at ostg-frr for backwards compatibility with already-running
    # deployments (renaming would orphan in-flight containers).
    container_prefix = "ostg-frr"

    def __init__(self):
        self.client = docker.from_env()
        # v0.5.386 (audit FRR-B4): remember when we last confirmed
        # the docker client is healthy. Used by `_ensure_client()`
        # to reconnect on a broken socket (e.g. dockerd restarted
        # under the running server) instead of failing every call
        # until the netgen-server process itself restarts.
        try:
            import time as _time_mod
            self._client_last_ok = _time_mod.monotonic()
        except Exception:
            self._client_last_ok = 0
        self._client_ping_interval = 30.0  # seconds between forced pings
        # The image name auto-resolves so the
        # new netgen-frr build works without config edits.
        self.image_name = _resolve_frr_image(self.client)

        # v0.5.418 (audit stream-GG1): the two init blocks below were
        # orphaned by the v0.5.386 FRR-B4 patch (commit c4ab1488),
        # which inserted `_ensure_client` BETWEEN the two halves of
        # `__init__` without re-anchoring the second half. Both
        # try/except branches of `_ensure_client` return explicitly,
        # so the lines that followed landed as dead code inside
        # `_ensure_client`'s scope — `_vrf_alloc_lock`,
        # `_vrf_allocated`, `_vrf_state_path`, `_start_locks`, and
        # `_start_locks_meta` were NEVER set on the instance. The
        # first `start_frr_container` call hit `self._start_lock_for`
        # which read `self._start_locks_meta` → `AttributeError`
        # before any Flask response went back. Dark across v0.5.386-
        # v0.5.417. Fix: move the orphaned blocks back into
        # `__init__` here, above the `_ensure_client` method def.
        #
        # v0.5.373 (audit vrf-table-id-collision): allocation-tracker
        # for per-device VRF routing-table ids. Pre-fix `_vrf_table`
        # used `md5(device_id) % 1000` — birthday paradox says ~37
        # devices produce a 50% collision chance, 100+ devices are
        # near-certain to collide. Two devices sharing a table id
        # see each other's routes in the same lookup table → silent
        # wrong-forwarding.
        #
        # Fix: hash-derived initial pick (preserves the id every
        # single-device install has today) followed by linear-probe
        # over a range 3x larger (1000..3999) that skips already-
        # allocated ids. Assignment is persisted to a JSON file so
        # netgen-server restart doesn't churn ids (kernel VRF state
        # would mismatch what we compute afresh).
        #
        # v0.5.428 (srv01 VRF table-id leak): the lock and map are the
        # CLASS-level shared allocator state (see _VRF_ALLOC_LOCK), not
        # per-instance copies — allocation runs on throwaway instances
        # while release runs on the lazy singleton.
        import threading as _th
        self._vrf_alloc_lock = FRRDockerManager._VRF_ALLOC_LOCK
        self._vrf_allocated: Dict[str, int] = FRRDockerManager._VRF_ALLOCATED
        self._vrf_state_path = self._resolve_vrf_state_path()
        with self._vrf_alloc_lock:
            if self._load_vrf_allocations():
                logger.info(
                    f"[VRF ALLOC] loaded {len(self._vrf_allocated)} "
                    f"table-id assignments from {self._vrf_state_path}"
                )

        # v0.5.383 (audit FRR-X1): per-device start lock. Pre-fix,
        # two concurrent apply/start calls for the same device_id
        # both passed the `containers.get() → NotFound` check at
        # line ~927 and both raced into `containers.run(name=…)`
        # at ~1217. The loser hit a 409 Conflict, `except Exception`
        # swallowed it, and the caller marked the device failed
        # while the container was actually up. Serialises the
        # check-then-create window per device_id. Distinct from
        # `_vrf_alloc_lock` (which only guards the VRF table map).
        from collections import defaultdict as _dd
        self._start_locks: Dict[str, _th.Lock] = _dd(_th.Lock)
        self._start_locks_meta = _th.Lock()

    # v0.5.386 (audit FRR-B4): docker client reconnect wrapper.
    # Pre-fix, FRRDockerManager bound `docker.from_env()` once in
    # `__init__` and reused it forever. If dockerd was restarted
    # while netgen-server was running, every subsequent
    # `self.client.*` call raised `docker.errors.APIError` /
    # `requests.exceptions.ConnectionError` and the whole
    # start/stop/list surface stayed broken until the operator
    # restarted netgen-server. Fix: `_ensure_client()` pings the
    # daemon at most every `_client_ping_interval` seconds; on
    # failure it recreates `self.client` from `docker.from_env()`
    # and re-resolves the image. Called from every
    # container-touching entry point (start/stop/list). Cheap
    # in the healthy case (single HTTP ping every 30s).
    def _ensure_client(self):
        try:
            import time as _time_mod
            _now = _time_mod.monotonic()
            if (_now - getattr(self, "_client_last_ok", 0)
                    < getattr(self, "_client_ping_interval", 30.0)):
                # Ping recently confirmed healthy; skip.
                return self.client
            # Try a cheap ping. If it works, refresh the timestamp.
            try:
                self.client.ping()
                self._client_last_ok = _now
                return self.client
            except Exception as _ping_exc:
                logger.warning(
                    f"[FRR] docker client ping failed ({_ping_exc}); "
                    f"reconnecting (v0.5.386 audit FRR-B4)"
                )
                self.client = docker.from_env()
                try:
                    self.image_name = _resolve_frr_image(self.client)
                except Exception as _img_exc:
                    logger.debug(
                        f"[FRR] image re-resolve after reconnect: {_img_exc}"
                    )
                self._client_last_ok = _now
                return self.client
        except Exception as _outer:
            # Never let ensure_client itself crash the caller.
            logger.debug(f"[FRR] _ensure_client best-effort skip: {_outer}")
            return self.client

    _VRF_TABLE_RANGE_LO = 1000
    _VRF_TABLE_RANGE_HI = 3999  # 3000 slots — 100x headroom over
    #                             a realistic lab of ~30 devices

    # v0.5.428 (srv01 VRF table-id leak): ONE allocator state for every
    # FRRDockerManager in the process. Pre-fix each instance loaded its
    # own copy of the map once at __init__: /api/device/apply allocated
    # on throwaway instances (persisting the file) while release ran on
    # the lazy singleton, which — if it loaded before the device existed
    # — never saw the id, so release was a no-op and never persisted.
    # The singleton's full-dict dump could also wipe other instances'
    # entries, and two instances could hand out the same table id.
    # srv01 kept both removed devices' ids in vrf_table_map.json. The
    # file is re-read under this lock before every allocate / release /
    # prune (see _load_vrf_allocations) and written atomically.
    # Mutate _VRF_ALLOCATED in place only — instances alias it.
    _VRF_ALLOC_LOCK = threading.RLock()
    _VRF_ALLOCATED: Dict[str, int] = {}
    _VRF_PERSIST_FAILED = False  # memory is ahead of disk → don't re-read

    @classmethod
    def _vrf_allocator_view(cls) -> "FRRDockerManager":
        """Docker-free handle on the shared VRF table allocator, for
        callers that must not open a docker client (server startup
        prune). Only the allocator methods are usable on it."""
        _obj = cls.__new__(cls)
        _obj._vrf_alloc_lock = FRRDockerManager._VRF_ALLOC_LOCK
        _obj._vrf_allocated = FRRDockerManager._VRF_ALLOCATED
        _obj._vrf_state_path = _obj._resolve_vrf_state_path()
        return _obj

    def _resolve_vrf_state_path(self) -> str:
        """v0.5.373 (audit vrf-table-id-collision): state-file path
        for the VRF allocation map. Prefer /var/lib/netgen-server/
        (same location v0.5.97's admin_bind_history uses); fall back
        to a per-user tmpdir if the primary path isn't writable."""
        import os as _os
        for _candidate in (
            "/var/lib/netgen-server/vrf_table_map.json",
            _os.path.expanduser("~/.netgen/vrf_table_map.json"),
        ):
            _dir = _os.path.dirname(_candidate)
            try:
                _os.makedirs(_dir, exist_ok=True)
                if _os.access(_dir, _os.W_OK):
                    return _candidate
            except Exception:
                continue
        # Last-resort tmpfs — survives netgen-server restart but not reboot.
        return "/tmp/netgen-vrf_table_map.json"

    def _load_vrf_allocations(self) -> bool:
        """Re-sync the shared {device_id: table_id} map from disk.

        v0.5.428: caller must hold `_vrf_alloc_lock`. Runs at __init__
        AND before every allocate / release / prune, so ids allocated
        or released by another instance (or process) are seen. The map
        is replaced in place with the file's contents and True is
        returned. The in-memory map is kept (False) when the file is
        absent (first run, or deleted — forgetting live ids could hand
        a live table id out twice), unreadable, or when our last
        persist failed (memory is ahead of disk). The map is an
        optimisation, not a source of truth; the kernel's VRF config
        is."""
        import json as _json
        import os as _os
        if FRRDockerManager._VRF_PERSIST_FAILED:
            return False
        if not _os.path.isfile(self._vrf_state_path):
            return False
        try:
            with open(self._vrf_state_path, "r") as _fh:
                _raw = _json.load(_fh) or {}
        except Exception as _exc:
            logger.warning(
                f"[VRF ALLOC] failed to load {self._vrf_state_path}: "
                f"{_exc} — keeping the in-memory allocation map"
            )
            return False
        if not isinstance(_raw, dict):
            logger.warning(
                f"[VRF ALLOC] {self._vrf_state_path} is not a JSON object "
                f"— keeping the in-memory allocation map"
            )
            return False
        _fresh: Dict[str, int] = {}
        for _k, _v in _raw.items():
            try:
                _tid = int(_v)
            except (TypeError, ValueError):
                continue
            if self._VRF_TABLE_RANGE_LO <= _tid <= self._VRF_TABLE_RANGE_HI:
                _fresh[str(_k)] = _tid
        self._vrf_allocated.clear()
        self._vrf_allocated.update(_fresh)
        return True

    def _persist_vrf_allocations(self) -> bool:
        """Write the current map to disk. Caller holds
        `_vrf_alloc_lock`. Atomic: unique temp file in the same dir +
        os.replace, so an interrupted write can't corrupt the file and
        concurrent writers can't trample a shared `.tmp` (v0.5.428).
        Best-effort: on failure the in-memory map stays authoritative
        and re-reads are suspended until a write succeeds."""
        import json as _json
        import os as _os
        import tempfile as _tempfile
        _tmp = None
        try:
            _dir = _os.path.dirname(self._vrf_state_path) or "."
            _fd, _tmp = _tempfile.mkstemp(
                prefix=".vrf_table_map.", suffix=".tmp", dir=_dir)
            with _os.fdopen(_fd, "w") as _fh:
                _json.dump(dict(self._vrf_allocated), _fh, indent=2, sort_keys=True)
                _fh.flush()
                _os.fsync(_fh.fileno())
            _os.chmod(_tmp, 0o644)
            _os.replace(_tmp, self._vrf_state_path)
            _tmp = None
            FRRDockerManager._VRF_PERSIST_FAILED = False
            return True
        except Exception as _exc:
            FRRDockerManager._VRF_PERSIST_FAILED = True
            logger.warning(
                f"[VRF ALLOC] persist failed: {_exc} — assignment "
                f"is still in memory; will re-derive on restart"
            )
            return False
        finally:
            if _tmp:
                try:
                    _os.unlink(_tmp)
                except OSError:
                    pass

    def _prune_vrf_allocations(self, live_device_ids) -> List[str]:
        """v0.5.428: drop table-id assignments whose device_id is not
        in `live_device_ids` (e.g. the device-DB ids at server start).
        Returns the pruned ids, sorted."""
        _live = {str(_d) for _d in (live_device_ids or ()) if _d}
        with self._vrf_alloc_lock:
            self._load_vrf_allocations()
            # v0.5.428 (integration review): an id whose table is still
            # bound to a live kernel VRF (orphan of a purged DB row) is
            # kept, or a later device could share that table. Without a
            # kernel view, skip the prune: a stale entry only wastes a
            # slot, a wrongly freed one can merge two devices' routes.
            _kernel = self._kernel_vrf_tables()
            if _kernel is None:
                logger.info(
                    "[VRF ALLOC] prune skipped — could not read kernel VRFs"
                )
                return []
            _dead = sorted(
                _k for _k, _tid in self._vrf_allocated.items()
                if _k not in _live and _tid not in _kernel
            )
            if _dead:
                for _k in _dead:
                    del self._vrf_allocated[_k]
                self._persist_vrf_allocations()
                logger.info(
                    f"[VRF ALLOC] pruned {len(_dead)} stale table-id "
                    f"assignment(s) for devices no longer present"
                )
        return _dead
    
    def _sanitize_container_name(self, name: str) -> str:
        """Sanitize device name for use in container naming."""
        import re
        sanitized = re.sub(r'[^a-zA-Z0-9_.-]', '-', name)
        sanitized = sanitized.strip('.-')
        if sanitized and not sanitized[0].isalnum():
            sanitized = 'device-' + sanitized
        if len(sanitized) > 50:
            sanitized = sanitized[:50]
        return sanitized
    
    def _get_container_name(self, device_id: str, device_name: str = None, dhcp_mode: Optional[str] = None) -> str:
        """Get container name from device_id. DHCP clients use a dedicated prefix."""
        inferred_mode = (dhcp_mode or "").lower()
        if not inferred_mode and device_id:
            try:
                from utils.device_database import DeviceDatabase
                device_db = DeviceDatabase()
                record = device_db.get_device(device_id)
                if record:
                    inferred_mode = (record.get("dhcp_mode") or "").lower()
            except Exception:
                inferred_mode = ""
        prefix = "dhcp-frr" if inferred_mode == "client" else self.container_prefix
        return f"{prefix}-{device_id}"
    
    def _get_router_id(self, device_id: str, device_config: Dict = None, ipv4: str = None) -> str:
        """
        Get router-id for protocols, preferring loopback IPv4 over interface IPv4.
        
        Args:
            device_id: Device ID
            device_config: Device configuration dict (may contain loopback_ipv4)
            ipv4: Interface IPv4 address as fallback
            
        Returns:
            Router ID (IPv4 address)
        """
        dhcp_mode = ""
        if device_config:
            dhcp_mode = (device_config.get('dhcp_mode') or '').lower()
        
        # First, try to get loopback IPv4 from device_config
        if device_config:
            loopback_ipv4 = device_config.get('loopback_ipv4')
            if loopback_ipv4 and loopback_ipv4.strip():
                router_id = loopback_ipv4.strip().split('/')[0]
                logger.info(f"[FRR] Using loopback IPv4 {router_id} as router-id")
                return router_id
        
        # If not in device_config, try to get from database
        try:
            from utils.device_database import DeviceDatabase
            device_db = DeviceDatabase()
            device_data = device_db.get_device(device_id)
            if device_data:
                if not dhcp_mode:
                    dhcp_mode = (device_data.get('dhcp_mode') or '').lower()
                loopback_ipv4 = device_data.get('loopback_ipv4')
                if loopback_ipv4 and loopback_ipv4.strip():
                    router_id = loopback_ipv4.strip().split('/')[0]
                    logger.info(f"[FRR] Using loopback IPv4 {router_id} from database as router-id")
                    return router_id
        except Exception as e:
            logger.debug(f"[FRR] Could not retrieve loopback IPv4 from database: {e}")
        
        if dhcp_mode == "client":
            logger.info(f"[FRR] DHCP client device {device_id}: deferring router-id configuration until lease acquired")
            return ""
        
        # Fallback to interface IPv4
        if ipv4:
            router_id = ipv4.split('/')[0]
            logger.info(f"[FRR] Using interface IPv4 {router_id} as router-id (fallback)")
            return router_id
        
        # Last resort: default
        logger.warning(f"[FRR] No IPv4 available, using derived default router-id")
        return self._derive_router_id_from_device_id(device_id)

    def _derive_router_id_from_device_id(self, device_id: Optional[str]) -> str:
        """
        Generate a deterministic router-id from the device UUID so DHCP clients
        have unique, but stable, identifiers until a lease arrives.
        """
        if not device_id:
            return "1.1.1.1"
        cleaned = ''.join(ch for ch in device_id if ch.isalnum())
        if len(cleaned) < 8:
            cleaned = cleaned.ljust(8, '0')
        try:
            raw = bytes.fromhex(cleaned[:8])
        except ValueError:
            return "1.1.1.1"
        octets = list(raw[:4])
        # Ensure we have 4 octets
        while len(octets) < 4:
            octets.append(1)
        # Avoid 0.0.0.0 router-ids
        octets = [octet or 1 for octet in octets]
        return ".".join(str(octet) for octet in octets)
    
    # NOTE: setup_network_infrastructure() and _setup_container_routing()
    # used to create an isolated docker bridge (`ostg-frr-network`,
    # 172.30.0.0/16) and install host static routes through it. That code
    # was dead — every container starts with `network_mode='host'` (see
    # start_frr_container below), so the bridge was never attached and
    # the static routes pointed at an unreachable next-hop. Both helpers
    # were removed; if you ever need an isolated FRR netns again, the
    # right tool is a docker macvlan or a custom netns, not a bridge.

    # ---------------------------------------------------------------
    # VRF lifecycle — multi-device-on-same-interface isolation
    # ---------------------------------------------------------------
    # Each device gets its own Linux VRF. The device's interface
    # (physical NIC or VLAN subinterface) is moved into the VRF as
    # kernel master; FRR config then carries a matching `vrf <name>`
    # keyword on `router bgp`, `router ospf`, etc. Result: bgpd in
    # container A binds TCP/179 inside vrf-A, container B's bgpd
    # binds TCP/179 inside vrf-B — no port collision in the host
    # netns. Same logic gives OSPF and IS-IS independent socket
    # spaces per device.
    #
    # The single-device case is still correct: it just runs in its
    # own VRF (an extra routing table, no observable change).

    VRF_TABLE_BASE = 1000  # Linux routing table ids start here for our VRFs

    def _vrf_name(self, device_id: str) -> str:
        """Stable VRF name for a device. Linux iface names cap at 15
        chars, so we use the first 11 hex chars of the device id."""
        if not device_id:
            return "vrf-default"
        short = str(device_id).replace("-", "")[:11] or "default"
        return f"vrf-{short}"

    def _kernel_vrf_tables(self) -> Optional[Dict[int, str]]:
        """{table_id: vrf_ifname} for every VRF in the kernel, or None
        when the kernel can't be read (no `ip`, non-Linux, bad output).

        v0.5.428 (integration review): the table-id map is only an
        optimisation; the kernel is the source of truth. Prune, release
        and allocate consult this so a table id still bound to a live
        VRF (an orphan whose DB row or container is gone, or a VRF the
        id guard deliberately left alone) is never freed or handed to a
        second device — two VRFs on one table share routes."""
        return _read_kernel_vrf_tables()

    def _vrf_table(self, device_id: str) -> int:
        """Per-device routing-table id in [1000..3999].

        v0.5.373 (audit vrf-table-id-collision): pre-fix was pure
        `1000 + md5(device_id) % 1000` → deterministic but 1000-slot
        space with birthday-paradox collisions at ~37 devices. Post-
        fix: hash-derived starting pick (so a lab with one or two
        devices gets the same table id it had before, preserving
        kernel state across the upgrade) → linear-probe over the
        wider 3000-slot range, skipping ids already allocated to
        OTHER devices → persisted to disk so restart doesn't churn.

        Returns the same id for the same device_id across the
        process lifetime; different devices get GUARANTEED-different
        ids up to the 3000-slot ceiling."""
        import hashlib as _hashlib
        _key = str(device_id or "")
        with self._vrf_alloc_lock:
            # v0.5.428: pick up allocations/releases made elsewhere.
            self._load_vrf_allocations()
            _existing = self._vrf_allocated.get(_key)
            if _existing is not None:
                return _existing

            _h = _hashlib.md5(_key.encode()).hexdigest()[:8]
            _range_size = self._VRF_TABLE_RANGE_HI - self._VRF_TABLE_RANGE_LO + 1
            _initial = self._VRF_TABLE_RANGE_LO + (int(_h, 16) % _range_size)

            _in_use = set(self._vrf_allocated.values())
            # v0.5.428: tables bound to live kernel VRFs are in use too,
            # even when the map has forgotten them (pruned, file lost).
            # If this device's own VRF already exists, adopt its table
            # so the map matches the kernel again.
            _kernel = self._kernel_vrf_tables() or {}
            _own_vrf = self._vrf_name(_key)
            for _ktid, _kname in _kernel.items():
                if (_kname == _own_vrf and _ktid not in _in_use
                        and self._VRF_TABLE_RANGE_LO <= _ktid <= self._VRF_TABLE_RANGE_HI):
                    self._vrf_allocated[_key] = _ktid
                    self._persist_vrf_allocations()
                    logger.info(
                        f"[VRF ALLOC] device_id={_key[:12]}… adopted "
                        f"table {_ktid} from existing {_own_vrf}"
                    )
                    return _ktid
            _in_use |= set(_kernel)
            _candidate = _initial
            for _step in range(_range_size):
                _tid = self._VRF_TABLE_RANGE_LO + \
                    ((_candidate - self._VRF_TABLE_RANGE_LO + _step) % _range_size)
                if _tid not in _in_use:
                    self._vrf_allocated[_key] = _tid
                    if _tid != _initial:
                        logger.warning(
                            f"[VRF ALLOC] device_id={_key[:12]}… "
                            f"hash-derived table {_initial} was taken; "
                            f"probed to {_tid} (collision avoided)"
                        )
                    self._persist_vrf_allocations()
                    return _tid

            # Range exhausted — > 3000 devices on one host. Extremely
            # unlikely for netgen's traffic-gen lab use case; if it
            # happens, log loudly and fall back to the collision-
            # prone original algorithm so the caller doesn't 500.
            logger.error(
                f"[VRF ALLOC] range 1000..3999 exhausted "
                f"({len(_in_use)} allocations) — falling back to "
                f"hash-only. Collisions possible; increase range."
            )
            return _initial

    def _release_vrf_table(self, device_id: str) -> None:
        """v0.5.373: called when a device is removed (frr container
        stopped, VRF torn down) so its table id becomes reusable.
        Best-effort — leaving a stale id would only waste a slot
        (never cause a collision), so failures to persist are OK.

        v0.5.428: re-reads the shared map first, so an id allocated by
        another instance (apply's throwaway manager) is really released
        and the removal is persisted."""
        _key = str(device_id or "")
        with self._vrf_alloc_lock:
            self._load_vrf_allocations()
            if _key in self._vrf_allocated:
                # v0.5.428 (integration review): the id guard can now
                # leave a VRF in place, and `ip link del` can fail. A
                # table still bound to a live VRF stays allocated, or
                # the next device would be given the same table.
                _tid = self._vrf_allocated[_key]
                _kernel = self._kernel_vrf_tables()
                if _kernel is not None and _tid in _kernel:
                    logger.info(
                        f"[VRF ALLOC] device_id={_key[:12]}… keeping "
                        f"table {_tid}: {_kernel[_tid]} still exists"
                    )
                    return
                del self._vrf_allocated[_key]
                self._persist_vrf_allocations()

    def _create_vrf(self, device_id: str, iface_name: str,
                    ipv4_gateway: Optional[str] = None,
                    ipv6_gateway: Optional[str] = None) -> Optional[str]:
        """Create the VRF for a device and move the iface into it.

        Returns the VRF name on success, None on failure. Idempotent:
        re-running on an existing VRF/iface is fine.

        v0.5.340: `ipv4_gateway` / `ipv6_gateway` when provided cause
        a `default via <gw>` route to be installed in the VRF's table.
        Without this, replies from any DHCP-server / BGP / OSPF
        process running inside the VRF fail to reach off-subnet
        destinations (e.g. a DHCPv6 relay agent's IP on a different
        VLAN's IRB). Both gateway args are optional — omit to skip
        the install for that family.
        """
        vrf_name = self._vrf_name(device_id)
        vrf_table = self._vrf_table(device_id)
        try:
            # 3. Move the iface into the VRF (only if not already there)
            #    `ip link show <iface>` master field tells us current owner.
            show = subprocess.run(["ip", "-o", "link", "show", iface_name],
                                  capture_output=True, text=True)
            already_in_vrf = f"master {vrf_name}" in (show.stdout or "")
            if not already_in_vrf:
                # Every way to start a device ends here. The device then
                # works without a table of its own, and the server stays
                # reachable.
                if _server_is_reached_over(iface_name):
                    logger.error(
                        f"[VRF] {iface_name} stays out of {vrf_name}: the "
                        f"server is reached over it"
                    )
                    _VRF_ERRORS[device_id] = (
                        f"the server itself is reached over {iface_name}, so "
                        f"the device gets no routing table (VRF) of its own")
                    return None
            # 1. Create the VRF interface (idempotent). Not before the check:
            #    BGP and OSPF go into any table that is there, also an empty one.
            create = subprocess.run(
                ["ip", "link", "add", vrf_name, "type", "vrf", "table", str(vrf_table)],
                capture_output=True, text=True,
            )
            if create.returncode != 0 and "File exists" not in create.stderr:
                logger.error(f"[VRF] create {vrf_name} failed: {create.stderr.strip()}")
                _VRF_ERRORS[device_id] = _vrf_reason(create.stderr)
                return None
            # 2. Bring the VRF up
            subprocess.run(["ip", "link", "set", vrf_name, "up"],
                           capture_output=True, text=True)
            if not already_in_vrf:
                attach = subprocess.run(
                    ["ip", "link", "set", iface_name, "master", vrf_name],
                    capture_output=True, text=True,
                )
                if attach.returncode != 0:
                    logger.error(
                        f"[VRF] attach {iface_name} to {vrf_name} failed: {attach.stderr.strip()}"
                    )
                    _VRF_ERRORS[device_id] = _vrf_reason(attach.stderr)
                    return None
            _VRF_ERRORS.pop(device_id, None)

            # v0.5.310 (audit vrf-local-host-route-drift): when the
            # device apply path adds IPv4/IPv6 addresses to `iface_
            # name` BEFORE we enslave it to `vrf_name` here, the
            # kernel installs the corresponding `local <ip>/32 dev
            # lo` route in the DEFAULT local table (255), and
            # enslavement doesn't automatically migrate it. Result:
            # `ip vrf exec <vrf> ping <own-ip>` returns "no route to
            # host" / 100% loss because the VRF's local table has
            # the CONNECTED subnet route but no LOCAL host route —
            # the kernel then treats the packet as remote, ARPs its
            # own address, and drops it. Surface: netgen ARP monitor
            # reports arp_ipv4_resolved=False → yellow icon +
            # "IPv4 self-check failed" tooltip on a device whose
            # switch-side ping and BGP session both work fine.
            # (Operator hit this on srv06 2026-09-13 for device1
            # 192.168.0.2 on vlan100 in vrf-fdde6b42126.)
            #
            # Fix: enumerate the interface's current host addresses
            # and install `local <addr>/<host-prefix> dev <iface>
            # table <vrf_table>` for each. Idempotent — kernel
            # returns "File exists" if the route is already there,
            # which we swallow.
            try:
                for _fam_flag in ("-4", "-6"):
                    _addrs = subprocess.run(
                        ["ip", _fam_flag, "-o", "addr", "show", "dev", iface_name],
                        capture_output=True, text=True, timeout=5,
                    )
                    if _addrs.returncode != 0:
                        continue
                    for _line in (_addrs.stdout or "").splitlines():
                        _toks = _line.split()
                        try:
                            _idx = _toks.index("inet" if _fam_flag == "-4" else "inet6")
                        except ValueError:
                            continue
                        if _idx + 1 >= len(_toks):
                            continue
                        _cidr = _toks[_idx + 1]
                        if "/" not in _cidr:
                            continue
                        _addr, _pfx = _cidr.split("/", 1)
                        # Skip link-local for v6 (no local route needed).
                        if _fam_flag == "-6":
                            try:
                                import ipaddress as _ipa
                                if _ipa.IPv6Address(_addr).is_link_local:
                                    continue
                            except Exception:
                                continue
                        _host_pfx = "32" if _fam_flag == "-4" else "128"
                        _route_cmd = [
                            "ip", _fam_flag, "route", "add",
                            "local", f"{_addr}/{_host_pfx}",
                            "dev", iface_name,
                            "table", str(vrf_table),
                        ]
                        _r = subprocess.run(
                            _route_cmd, capture_output=True, text=True, timeout=5,
                        )
                        if _r.returncode == 0:
                            logger.info(
                                f"[VRF] device {device_id}: installed local "
                                f"{_addr}/{_host_pfx} dev {iface_name} "
                                f"table {vrf_table} (v0.5.310)"
                            )
                        elif "File exists" not in (_r.stderr or ""):
                            logger.warning(
                                f"[VRF] device {device_id}: failed to install "
                                f"local {_addr}/{_host_pfx} dev {iface_name} "
                                f"table {vrf_table}: {_r.stderr.strip()}"
                            )
                        # v0.5.332 (audit vrf-connected-route-missing):
                        # v0.5.310 installed the LOCAL route above
                        # (`local <addr>/128 dev <iface> table <vrf>`),
                        # but NOT the CONNECTED route (`<net>/<prefix>
                        # dev <iface> table <vrf>`). On IPv6 in
                        # particular, when the address is added to the
                        # iface BEFORE VRF enslavement, the kernel
                        # installs the connected route in the DEFAULT
                        # table (254) and enslavement doesn't reliably
                        # migrate it to the VRF's table.
                        #
                        # Operator on srv06 2026-09-15 hit this on
                        # device5 (2001:db8:20::2/64 on vlan20 in
                        # vrf-b710e366aec): switch's `ping 2001:db8:20::2`
                        # worked, but netgen's ARP monitor's
                        # `ip vrf exec <vrf> ping -6 2001:db8:20::1`
                        # returned "Network is unreachable" because the
                        # VRF's IPv6 routing table had NO route for
                        # `2001:db8:20::/64`. All 5 v0.5.328 fallback
                        # tiers failed → device5 stayed yellow.
                        #
                        # Fix: also install the CONNECTED route in the
                        # VRF's table so any code path running inside
                        # the VRF (ping, ARP monitor, DHCP, BGP) can
                        # reach the connected subnet. Idempotent —
                        # "File exists" swallowed.
                        try:
                            import ipaddress as _ipa2
                            if _fam_flag == "-4":
                                _net = _ipa2.IPv4Network(_cidr, strict=False)
                            else:
                                _net = _ipa2.IPv6Network(_cidr, strict=False)
                            _conn_cidr = str(_net)
                            _conn_cmd = [
                                "ip", _fam_flag, "route", "add",
                                _conn_cidr,
                                "dev", iface_name,
                                "table", str(vrf_table),
                                "proto", "kernel",
                                "scope", "link",
                                "metric", "256",
                            ]
                            _rc = subprocess.run(
                                _conn_cmd,
                                capture_output=True, text=True, timeout=5,
                            )
                            if _rc.returncode == 0:
                                logger.info(
                                    f"[VRF] device {device_id}: installed "
                                    f"connected {_conn_cidr} dev {iface_name} "
                                    f"table {vrf_table} (v0.5.332)"
                                )
                            elif "File exists" not in (_rc.stderr or ""):
                                # IPv6 doesn't accept `scope link` on
                                # connected routes — retry without it.
                                # (IPv4 requires scope link; IPv6 uses
                                # scope global by default for on-link.)
                                _conn_cmd_v6 = [
                                    "ip", _fam_flag, "route", "add",
                                    _conn_cidr,
                                    "dev", iface_name,
                                    "table", str(vrf_table),
                                    "proto", "kernel",
                                    "metric", "256",
                                ]
                                _rc2 = subprocess.run(
                                    _conn_cmd_v6,
                                    capture_output=True, text=True, timeout=5,
                                )
                                if _rc2.returncode == 0:
                                    logger.info(
                                        f"[VRF] device {device_id}: installed "
                                        f"connected {_conn_cidr} dev {iface_name} "
                                        f"table {vrf_table} (v0.5.332 no-scope)"
                                    )
                                elif "File exists" not in (_rc2.stderr or ""):
                                    logger.warning(
                                        f"[VRF] device {device_id}: failed to "
                                        f"install connected {_conn_cidr} dev "
                                        f"{iface_name} table {vrf_table}: "
                                        f"{_rc2.stderr.strip()}"
                                    )
                        except Exception as _conn_exc:
                            logger.warning(
                                f"[VRF] device {device_id}: connected-route "
                                f"install raised: {_conn_exc}"
                            )
            except Exception as _local_route_exc:
                logger.warning(
                    f"[VRF] device {device_id}: local-route install "
                    f"raised (self-ping in VRF may fail): {_local_route_exc}"
                )

            # v0.5.340 (audit vrf-default-route-missing): when the
            # operator declared a gateway on the device, install a
            # `default via <gw>` route in the VRF's table so any
            # process running inside the VRF (DHCP-relay reply
            # path, BGP-open, OSPF-hello, ping) can reach off-
            # subnet destinations.
            #
            # Operator on srv06 2026-09-15: device5 DHCPv6 relay-mode
            # server (vlan20, 2001:db8:20::2/64, serving pool
            # 2001:db8:30::/64 to vlan40 clients via QFX relay).
            # v0.5.332 installed the connected 2001:db8:20::/64 route
            # in the VRF, but NO default route — dnsmasq's
            # ADVERTISE/REPLY back to the QFX's irb.40 IP
            # (2001:db8:30::1) got "Network is unreachable" and the
            # kernel silently dropped every reply. Client on vlan40
            # never leased despite QFX correctly relaying solicits.
            #
            # Fix: install `default via <ipv6_gateway>` (and the v4
            # counterpart) in the VRF's table. Idempotent — swallow
            # "File exists" so re-apply doesn't error. Both families
            # gated on operator having declared a gateway; skip
            # otherwise.
            for _fam_flag, _fam_gw in (("-4", ipv4_gateway),
                                       ("-6", ipv6_gateway)):
                if not _fam_gw:
                    continue
                _default_cmd = [
                    "ip", _fam_flag, "route", "add",
                    "default",
                    "via", str(_fam_gw),
                    "dev", iface_name,
                    "table", str(vrf_table),
                ]
                try:
                    _dr = subprocess.run(
                        _default_cmd,
                        capture_output=True, text=True, timeout=5,
                    )
                    if _dr.returncode == 0:
                        logger.info(
                            f"[VRF] device {device_id}: installed "
                            f"default via {_fam_gw} dev {iface_name} "
                            f"table {vrf_table} ({_fam_flag}) (v0.5.340)"
                        )
                    elif "File exists" not in (_dr.stderr or ""):
                        logger.warning(
                            f"[VRF] device {device_id}: failed to install "
                            f"default via {_fam_gw} dev {iface_name} "
                            f"table {vrf_table} ({_fam_flag}): "
                            f"{_dr.stderr.strip()}"
                        )
                except Exception as _dr_exc:
                    logger.warning(
                        f"[VRF] device {device_id}: default-route install "
                        f"raised for {_fam_flag} {_fam_gw}: {_dr_exc}"
                    )

            logger.info(
                f"[VRF] device {device_id}: {iface_name} → {vrf_name} (table {vrf_table})"
            )
            return vrf_name
        except Exception as exc:
            logger.error(f"[VRF] _create_vrf({device_id}, {iface_name}): {exc}")
            _VRF_ERRORS[device_id] = _vrf_reason(exc)
            return None

    def ensure_vrf(self, device_id: str, device_config: Dict, container: Any) -> None:
        """v0.5.428: set the device's VRF up again when it is gone, or could
        not be set up before. Only a new container did that, so OSPF and
        IS-IS stayed down on "start the device again"."""
        vlan = str(device_config.get('vlan') or '0')
        iface_name = device_config.get('interface')
        if vlan != "0":
            iface_name = vlan_interface(vlan, iface_name)
        if not iface_name:
            return
        vrf_name = self._vrf_name(device_id)

        def _link(name):
            return subprocess.run(["ip", "-o", "link", "show", name],
                                  capture_output=True, text=True, timeout=5).stdout or ""

        try:
            # (An interface that is in another device's VRF stays there.)
            if not vrf_error(device_id) and _link(vrf_name) and " master " in _link(iface_name):
                return
            if not self._create_vrf(device_id, iface_name):
                return
            logger.info(f"[VRF] device {device_id}: {vrf_name} was missing, set up again")
            # Without the VRF its BGP ran outside of it, and would run on
            # next to the one that is configured now.
            from utils.bgp import _device_bgp_blocks, apply_bgp_lines, read_bgp_running_config
            for instance in _device_bgp_blocks(read_bgp_running_config(container), vrf_name):
                if not instance["vrf"] and instance["neighbors"]:
                    apply_bgp_lines(container, [
                        instance["clause"], *(f"no neighbor {n}" for n in instance["neighbors"]), "exit"])
        except Exception as exc:
            logger.warning(f"[VRF] device {device_id}: could not check {vrf_name}: {exc}")

    def _remove_loopback_addresses(self, device_id: str) -> None:
        """v0.5.428: take a removed device's loopback addresses off the host.

        Containers use the host's network, so they are on the host's own
        `lo`. FRR in the container used to be asked for this, but the client
        stops the container before it removes the device: the addresses
        stayed. One that another device has as well is left alone."""
        try:
            import ipaddress
            from utils.device_database import DeviceDatabase
            rows = {row.get("device_id"): row for row in DeviceDatabase().get_all_devices()}
            device = rows.pop(device_id, None) or {}

            def _address(row, column):
                try:
                    return ipaddress.ip_address(str(row.get(column) or "").split("/")[0].strip())
                except ValueError:
                    return None

            for column in ("loopback_ipv4", "loopback_ipv6"):
                address = _address(device, column)
                if address is None or address.is_loopback or address.is_unspecified:
                    continue
                if any(_address(row, column) == address for row in rows.values()):
                    logger.info(f"[FRR] Keeping loopback {address}: another device has it too")
                    continue
                done = subprocess.run(
                    ["ip", "addr", "del", f"{address}/{address.max_prefixlen}", "dev", "lo"],
                    capture_output=True, text=True, timeout=10)
                if done.returncode == 0:
                    logger.info(f"[FRR] Removed loopback {address} of device {device_id} from the host")
                elif "Cannot assign requested address" not in (done.stderr or ""):     # = not there
                    logger.warning(f"[FRR] Could not remove loopback {address}: {(done.stderr or '').strip()}")
        except Exception as exc:
            logger.warning(f"[FRR] Could not remove the loopback addresses of {device_id}: {exc}")

    def _remove_vrf(self, device_id: str, iface_name: Optional[str] = None) -> bool:
        """Detach iface from VRF (if known) and delete the VRF.
        Safe to call when nothing exists.

        v0.5.428 (srv01 device-remove id guard): returns True only when
        `ip link del` really deleted the VRF. Pre-fix it logged
        "removed" and returned True whatever the return code was. An
        absent VRF is now a debug-level no-op (False); any other
        failure logs a warning and returns False."""
        vrf_name = self._vrf_name(device_id)
        try:
            if iface_name:
                # The row of a VLAN device names the card below its VLAN, and
                # that card can be in the VRF of another device.
                link = subprocess.run(["ip", "-o", "link", "show", iface_name],
                                      capture_output=True, text=True)
                if f" master {vrf_name} " in f"{link.stdout or ''} ":
                    subprocess.run(["ip", "link", "set", iface_name, "nomaster"],
                                   capture_output=True, text=True)
            _del = subprocess.run(["ip", "link", "del", vrf_name],
                                  capture_output=True, text=True)
            if _del.returncode == 0:
                logger.info(f"[VRF] device {device_id}: removed {vrf_name}")
                return True
            _err = (_del.stderr or "").strip()
            if "Cannot find device" in _err or "does not exist" in _err:
                logger.debug(f"[VRF] device {device_id}: {vrf_name} already absent")
                return False
            logger.warning(
                f"[VRF] device {device_id}: failed to delete {vrf_name} "
                f"(rc={_del.returncode}): {_err}"
            )
            return False
        except Exception as exc:
            logger.warning(f"[VRF] _remove_vrf({device_id}): {exc}")
            return False

    def vrf_name_for_device(self, device_id: str) -> str:
        """Public accessor — let OSPF/ISIS/BGP configurators in sibling
        modules look up the device's VRF name without re-implementing
        the naming convention."""
        return self._vrf_name(device_id)

    def _start_lock_for(self, device_id: str):
        """v0.5.383 (audit FRR-X1): return the per-device start
        lock, creating it on first access. Metalock protects the
        allocation; identical shape to the sibling monitors' write-
        lock helpers (v0.5.262 ARP, v0.5.264 BGP/OSPF/ISIS)."""
        with self._start_locks_meta:
            return self._start_locks[device_id]

    def _address_and_mask(self, device_id: str, device_config: Dict, family: str):
        """The device's address and prefix length for `family` (ipv4 / ipv6).

        v0.5.428: most callers pass the bare address. It was taken for a /24,
        so FRR put a second address, x/24, next to the device's own x/30.
        """
        address, _, mask = str(device_config[family]).strip().partition('/')
        mask = mask or device_config.get(f'{family}_mask')
        if not mask and device_id:
            try:
                from utils.device_database import DeviceDatabase
                row = DeviceDatabase().get_device(device_id) or {}
                if str(row.get(f'{family}_address') or '').split('/')[0] == address:
                    mask = row.get(f'{family}_mask')
            except Exception as exc:
                logger.warning(f"[FRR] No stored {family} mask for {device_id}: {exc}")
        return address, str(mask or {'ipv4': '24', 'ipv6': '64'}[family])

    def start_frr_container(self, device_id: str, device_config: Dict) -> Optional[str]:
        """Start FRR container on host networking.

        v0.5.383 (audit FRR-X1): per-device start lock guards the
        check-then-create window against concurrent applies for
        the same device_id (was a 409 Conflict → silent stream-
        failed-while-container-running race).

        v0.5.428: tries again for about 15 s while Docker is away. None
        when it could not be started; ``device_config["container_error"]``
        then has the reason for the user.
        """
        device_config.pop("container_error", None)
        try:
            return try_docker(lambda: self._start_frr_container(device_id, device_config))
        except Exception as e:
            logger.error(f"[FRR] Failed to start FRR container for device {device_id}: {e}")
            device_config["container_error"] = docker_reason(e)
            return None

    def _start_frr_container(self, device_id: str, device_config: Dict) -> Optional[str]:
        """One try of start_frr_container; raises what Docker raised."""
        _start_lock = self._start_lock_for(device_id)
        _start_lock.acquire()
        try:
            # v0.5.386 (audit FRR-B4): reconnect docker client if
            # dockerd was restarted since our last successful call.
            self._ensure_client()
            device_name = device_config.get('device_name', f'device_{device_id}')
            dhcp_mode = (device_config.get('dhcp_mode') or '').lower()
            container_name = self._get_container_name(device_id, device_name, dhcp_mode=dhcp_mode)
            
            # Check if container already exists
            try:
                existing_container = self.client.containers.get(container_name)
                if existing_container.status == "running":
                    logger.info(f"[FRR] Container {container_name} already running")
                    # Ensure global router-id is configured (may have been missing)
                    self._configure_global_router_id(container_name, device_id, device_config)
                    # v0.5.333 (audit vrf-reconcile-on-reapply): when the
                    # container is already running we return here without
                    # calling `_create_vrf` at line ~752 below. That means
                    # route-install fixes (v0.5.310 local, v0.5.332
                    # connected) NEVER FIRE on a re-apply for an existing
                    # device — an operator upgrading netgen only sees the
                    # fix after DELETING and re-adding the device. Operator
                    # on srv06 2026-09-15 hit this on device5: after
                    # upgrading to v0.5.332 and re-applying, device5
                    # (2001:db8:20::2/64 on vlan20) still stayed yellow
                    # because the VRF's IPv6 table was never re-populated.
                    #
                    # Reconcile VRF setup here so re-applies retro-heal
                    # already-running devices. `_create_vrf` is fully
                    # idempotent (swallows "File exists" from VRF-create,
                    # link-set-master, local-route-add, connected-route-
                    # add). Failure is non-fatal — we still return the
                    # container name; the missing VRF just leaves the
                    # device where it was before this reconcile pass.
                    _interface = device_config.get('interface', '')
                    _vlan = device_config.get('vlan', '0')
                    if _vlan and _vlan != "0":
                        _reconcile_iface = vlan_interface(_vlan, _interface)
                    elif _interface:
                        _reconcile_iface = _interface
                    else:
                        _reconcile_iface = None
                    if _reconcile_iface:
                        # v0.5.340: pass operator-declared gateways so
                        # the VRF's default route gets installed too.
                        _reap_v4_gw = str(
                            device_config.get('ipv4_gateway') or ''
                        ).strip() or None
                        _reap_v6_gw = str(
                            device_config.get('ipv6_gateway') or ''
                        ).strip() or None
                        try:
                            _reconcile_vrf = self._create_vrf(
                                device_id, _reconcile_iface,
                                ipv4_gateway=_reap_v4_gw,
                                ipv6_gateway=_reap_v6_gw,
                            )
                            if _reconcile_vrf:
                                device_config['vrf_name'] = _reconcile_vrf
                                logger.info(
                                    f"[FRR] device {device_id}: VRF reconciled on "
                                    f"re-apply → {_reconcile_vrf} (v0.5.333)"
                                )
                            else:
                                logger.warning(
                                    f"[FRR] device {device_id}: VRF reconcile "
                                    f"returned None on re-apply (v0.5.333)"
                                )
                        except Exception as _reconcile_exc:
                            logger.warning(
                                f"[FRR] device {device_id}: VRF reconcile raised "
                                f"on re-apply: {_reconcile_exc} (v0.5.333)"
                            )
                    return container_name
                else:
                    existing_container.remove(force=True)
                    logger.info(f"[FRR] Removed existing stopped container {container_name}")
            except docker.errors.NotFound:
                pass
            
            # Get router-id (preferring loopback IPv4)
            router_id = self._get_router_id(device_id, device_config, device_config.get('ipv4'))
            
            # Determine interface name (with VLAN if applicable)
            interface = device_config.get('interface', '')
            vlan = device_config.get('vlan', '0')
            
            # CRITICAL: Validate interface name when VLAN is not used
            # Do not fall back to 'eth0' as it's the container's internal interface, not the host interface
            if vlan and vlan != "0":
                iface_name = vlan_interface(vlan, interface)
            elif interface:
                iface_name = interface
            else:
                # Interface is required - log error and return None
                logger.error(f"[FRR] Interface name is required when VLAN is not specified for device {device_id}")
                device_config["container_error"] = "the device has no interface"
                return None

            # --- Provision the device's VRF before starting FRR ---------
            # `iface_name` is the host interface FRR will attach to
            # (vlanN subif if VLAN-tagged, else the bare NIC). Moving
            # it into a per-device VRF gives this device's bgpd /
            # ospfd / isisd their own routing-table + socket-bind
            # space so a second device on a different VLAN of the
            # same NIC can coexist. We stash vrf_name back into
            # device_config so the BGP/OSPF/ISIS configurators below
            # (and the sibling utils/{bgp,ospf,isis}.py modules) can
            # emit matching `vrf <name>` keywords on their router
            # blocks. Failure here is non-fatal — single-device
            # deployments still work without VRF; we just lose
            # multi-device isolation.
            # v0.5.340: pass operator-declared gateways so the VRF's
            # default route gets installed alongside the connected
            # (v0.5.332) and local (v0.5.310) routes.
            _fresh_v4_gw = str(
                device_config.get('ipv4_gateway') or ''
            ).strip() or None
            _fresh_v6_gw = str(
                device_config.get('ipv6_gateway') or ''
            ).strip() or None
            vrf_name = self._create_vrf(
                device_id, iface_name,
                ipv4_gateway=_fresh_v4_gw,
                ipv6_gateway=_fresh_v6_gw,
            )
            if vrf_name:
                device_config['vrf_name'] = vrf_name
            else:
                logger.warning(
                    f"[FRR] device {device_id}: VRF setup failed, falling back to default VRF "
                    f"(multi-device-on-{iface_name} will collide on protocol ports)"
                )

            dhcp_mode = (device_config.get('dhcp_mode') or '').lower()

            # Get IPv4 and IPv6 addresses from device_config
            ipv4 = device_config.get('ipv4', '')
            ipv6 = device_config.get('ipv6', '')
            
            # Extract IPv4 address and mask
            if ipv4:
                ipv4_addr, ipv4_mask = self._address_and_mask(device_id, device_config, 'ipv4')
            else:
                # v0.5.307 (audit v6-only-dhcp-server-leak, actual
                # root cause of the v0.5.306 "same problem" report):
                # pre-v0.5.307 the else fell through to a hardcoded
                # `ipv4_addr = '192.168.0.2', ipv4_mask = '24'` for
                # ANY non-client device with empty ipv4 — the
                # widget-default value from add_device_dialog. FRR
                # vtysh then wrote `ip address 192.168.0.2/24` on
                # the kernel interface via the container, so an
                # IPv6-only DHCPv6-server device ended up with a
                # bogus IPv4 anchor even after v0.5.306's
                # /api/device/apply-level drop correctly cleared
                # `ipv4`. Widget-default-as-fallback is an anti-
                # pattern; the client's checkbox-gate already
                # emits empty-string as "no IPv4 needed".
                #
                # Extend the "no IPv4 needed" branch to also cover
                # DHCP-server devices whose dhcp_config declares
                # ipv4_enabled=False (typically the DHCPv6-server
                # template, but any operator-configured v6-only
                # server too), matching the client branch's shape.
                # v0.5.308 (audit v6-only-dhcp-server-leak, actual
                # actual root cause): v0.5.307 tried to gate the
                # widget-default drop on dhcp_config.ipv4_enabled,
                # but the caller at run_tgen_server.py:5286 builds
                # container_device_config WITHOUT dhcp_config, so
                # my guard saw no config and the drop never fired.
                # Two of the six start_frr_container call sites in
                # run_tgen_server.py have the same shape.
                #
                # Rather than patch every caller (fragile), widen
                # the FRR-side guard to skip the widget-default
                # fallback for ANY DHCP-mode device. Rationale:
                # DHCP-server v4 pools get their interface anchor
                # from utils/dhcp._ensure_ipv4_address (v0.5.222);
                # DHCP-server v6-only should have no v4 at all;
                # DHCP-client picks up v4 from the lease. In none
                # of these cases does the FRR container need to
                # add its own static v4 default.
                if dhcp_mode in ("client", "server"):
                    ipv4_addr = ''
                    ipv4_mask = ''
                else:
                    # v0.5.419 (audit stream-GG7): NEVER fall back to the
                    # shared hardcoded `192.168.0.2/24`. Any two devices
                    # that both hit this fallback end up with the same
                    # IP on different host interfaces → ARP conflicts,
                    # the second anchor silently overwrites the first.
                    # Fail-loud instead: leave the fields empty so the
                    # interface skips the IPv4 anchor, and let whichever
                    # protocol later complains ("no IPv4 configured on
                    # interface vlanN") point the operator at the real
                    # root cause.
                    logger.warning(
                        f"[FRR] v0.5.419 GG7: no IPv4 configured and "
                        f"dhcp_mode={dhcp_mode!r}; NOT falling back to "
                        f"192.168.0.2/24 — operator must supply "
                        f"ipv4_address."
                    )
                    ipv4_addr = ''
                    ipv4_mask = ''

            # Extract IPv6 address and mask
            ipv6_addr = ''
            ipv6_mask = ''
            if ipv6:
                ipv6_addr, ipv6_mask = self._address_and_mask(device_id, device_config, 'ipv6')
            
            # Get loopback IPs from device_config or database
            loopback_ipv4 = device_config.get('loopback_ipv4', '')
            loopback_ipv6 = device_config.get('loopback_ipv6', '')
            
            # If not in device_config, try to get from database
            if not loopback_ipv4 or not loopback_ipv6:
                try:
                    from utils.device_database import DeviceDatabase
                    device_db = DeviceDatabase()
                    device_data = device_db.get_device(device_id) if device_id else None
                    if device_data:
                        if not loopback_ipv4:
                            loopback_ipv4 = device_data.get('loopback_ipv4', '')
                        if not loopback_ipv6:
                            loopback_ipv6 = device_data.get('loopback_ipv6', '')
                except Exception as e:
                    logger.debug(f"[FRR] Could not retrieve loopback IPs from database: {e}")
            
            # Clean loopback IPs (remove /32 or /128 if present)
            if loopback_ipv4:
                loopback_ipv4 = loopback_ipv4.split('/')[0]
            else:
                loopback_ipv4 = router_id  # Use router_id as fallback
            
            if loopback_ipv6:
                loopback_ipv6 = loopback_ipv6.split('/')[0]
            
            # Calculate network from IPv4
            network = ipv4_addr.rsplit('.', 1)[0] + '.0' if ipv4_addr else ''
            
            # Environment variables for FRR template
            env_vars = {
                'FRR_DAEMONS': 'bgpd ospfd isisd',
                'LOCAL_ASN': str(device_config.get('bgp_asn', 65000)),
                'ROUTER_ID': router_id,  # Use loopback IPv4 if available, otherwise interface IPv4
                'DEVICE_NAME': device_config.get('device_name', f'device_{device_id}'),
                'NETWORK': network if dhcp_mode != "client" else '',
                'NETMASK': (ipv4_mask or '') if dhcp_mode != "client" else '',
                'INTERFACE': iface_name,  # Use determined interface name (vlan20, etc.)
                'VLAN': str(vlan or ''),
                'IP_ADDRESS': (ipv4_addr or '') if dhcp_mode != "client" else '',
                'IP_MASK': (ipv4_mask or '') if dhcp_mode != "client" else '',
                'LOOPBACK_IPV4': loopback_ipv4,
            }
            
            # Add DHCP mode for conditional startup logic
            env_vars['DHCP_MODE'] = dhcp_mode

            # Add IPv6 environment variables if IPv6 is configured
            if ipv6_addr:
                env_vars['IPV6_ADDRESS'] = ipv6_addr
                env_vars['IPV6_MASK'] = ipv6_mask
            
            # Add loopback IPv6 if configured
            if loopback_ipv6:
                env_vars['LOOPBACK_IPV6'] = loopback_ipv6
            
            # BGP neighbor config lines will be empty (added dynamically via vtysh)
            env_vars['BGP_NEIGHBOR_CONFIG_LINES'] = ''
            
            # VXLAN config will be empty (not used by default)
            env_vars['VXLAN_CONFIG_LINE'] = ''
            
            # Start container with host networking
            device_config['router_id'] = router_id
            device_config['dhcp_mode'] = dhcp_mode

            # Lazy auto-build: if the resolver returned a tag that no
            # longer exists locally (fresh §9a wheel-only upgrade with
            # no FRR image on disk), build it now from the wheel's
            # Dockerfile.frr. v0.2.18 tried to do this from __init__
            # and blocked server startup for 2-3 minutes; v0.2.19 does
            # it here where the operator is already waiting on the
            # Apply click. One-shot: _FRR_BUILD_ATTEMPTED guard inside
            # _try_build_frr_image means we only try once per process.
            try:
                self.client.images.get(self.image_name)
            except docker.errors.ImageNotFound:
                logger.info(
                    f"[FRR] Image {self.image_name} not present locally — "
                    f"attempting auto-build from wheel-bundled Dockerfile.frr"
                )
                built_tag = _try_build_frr_image(self.client)
                if built_tag:
                    self.image_name = built_tag
                else:
                    logger.error(
                        f"[FRR] Auto-build failed and no FRR image is available. "
                        f"Manual fix on the server: "
                        f"docker build --network=host -t netgen-frr:latest "
                        f"-f /opt/netgen/Dockerfile.frr /opt/netgen "
                        f"(see server log for [FRR BUILD] BuildError details)"
                    )
                    device_config["container_error"] = (
                        "the FRR image is missing on the server and could not be built")
                    return None
            except Exception as e:
                # Don't block on a docker daemon glitch — let containers.run
                # raise the canonical error.
                logger.debug(f"[FRR] images.get check raised non-NotFound: {e}")

            host_state.note_forwarding()    # FRR switches it on for the whole server
            container = self.client.containers.run(
                self.image_name,
                name=container_name,
                network_mode='host',
                privileged=True,
                cap_add=['ALL'],
                security_opt=['seccomp:unconfined'],
                restart_policy={"Name": "unless-stopped"},
                volumes={'/var/log/frr': {'bind': '/var/log/frr', 'mode': 'rw'}},
                environment=env_vars,
                detach=True
            )
            
            logger.info(f"[FRR] Started FRR container {container_name} with host networking")
            
            # Wait for container to be ready and BGP daemon to start
            time.sleep(5)
            
            # Configure interfaces (IP addresses and loopback) first
            self._configure_interfaces(container_name, device_id, device_config)
            
            # Configure global router-id (must be loopback IPv4)
            self._configure_global_router_id(container_name, device_id, device_config)
            
            # BGP configuration is now handled by bgp.py, not here
            # Container is ready for protocol configuration
            
            return container_name

        finally:
            # v0.5.383 (audit FRR-X1): always release the per-device
            # start lock so a subsequent apply on this same device
            # can proceed. Applies to every early-return and every
            # raise inside the try.
            try:
                _start_lock.release()
            except Exception:
                pass

    def _configure_interfaces(self, container_name: str, device_id: str, device_config: Dict = None) -> bool:
        """
        Configure interface IP addresses and loopback in FRR container.
        This ensures interface configuration persists even with integrated-vtysh-config.
        
        Args:
            container_name: Container name
            device_id: Device ID
            device_config: Device configuration dict (optional)
            
        Returns:
            True if successful, False otherwise
        """
        try:
            container = self.client.containers.get(container_name)
            
            # Get interface information from device_config or database
            interface = device_config.get('interface', '') if device_config else ''
            vlan = device_config.get('vlan', '0') if device_config else '0'
            
            # CRITICAL: Validate interface name when VLAN is not used
            # Do not fall back to 'eth0' as it's the container's internal interface, not the host interface
            if vlan and vlan != "0":
                iface_name = vlan_interface(vlan, interface)
            elif interface:
                iface_name = interface
            else:
                # Interface is required - log error and return False
                logger.error(f"[FRR] Interface name is required when VLAN is not specified for device {device_id}")
                return False
            
            # Get IP addresses
            dhcp_mode = (device_config.get('dhcp_mode') or '').lower() if device_config else ''
            ipv4 = device_config.get('ipv4', '') if device_config else ''
            ipv6 = device_config.get('ipv6', '') if device_config else ''
            
            # Extract IPv4 address and mask
            if ipv4:
                ipv4_addr, ipv4_mask = self._address_and_mask(device_id, device_config, 'ipv4')
            else:
                # v0.5.307 (audit v6-only-dhcp-server-leak, actual
                # root cause of the v0.5.306 "same problem" report):
                # pre-v0.5.307 the else fell through to a hardcoded
                # `ipv4_addr = '192.168.0.2', ipv4_mask = '24'` for
                # ANY non-client device with empty ipv4 — the
                # widget-default value from add_device_dialog. FRR
                # vtysh then wrote `ip address 192.168.0.2/24` on
                # the kernel interface via the container, so an
                # IPv6-only DHCPv6-server device ended up with a
                # bogus IPv4 anchor even after v0.5.306's
                # /api/device/apply-level drop correctly cleared
                # `ipv4`. Widget-default-as-fallback is an anti-
                # pattern; the client's checkbox-gate already
                # emits empty-string as "no IPv4 needed".
                #
                # Extend the "no IPv4 needed" branch to also cover
                # DHCP-server devices whose dhcp_config declares
                # ipv4_enabled=False (typically the DHCPv6-server
                # template, but any operator-configured v6-only
                # server too), matching the client branch's shape.
                # v0.5.308 (audit v6-only-dhcp-server-leak, actual
                # actual root cause): v0.5.307 tried to gate the
                # widget-default drop on dhcp_config.ipv4_enabled,
                # but the caller at run_tgen_server.py:5286 builds
                # container_device_config WITHOUT dhcp_config, so
                # my guard saw no config and the drop never fired.
                # Two of the six start_frr_container call sites in
                # run_tgen_server.py have the same shape.
                #
                # Rather than patch every caller (fragile), widen
                # the FRR-side guard to skip the widget-default
                # fallback for ANY DHCP-mode device. Rationale:
                # DHCP-server v4 pools get their interface anchor
                # from utils/dhcp._ensure_ipv4_address (v0.5.222);
                # DHCP-server v6-only should have no v4 at all;
                # DHCP-client picks up v4 from the lease. In none
                # of these cases does the FRR container need to
                # add its own static v4 default.
                if dhcp_mode in ("client", "server"):
                    ipv4_addr = ''
                    ipv4_mask = ''
                else:
                    # v0.5.419 (audit stream-GG7): NEVER fall back to the
                    # shared hardcoded `192.168.0.2/24`. Any two devices
                    # that both hit this fallback end up with the same
                    # IP on different host interfaces → ARP conflicts,
                    # the second anchor silently overwrites the first.
                    # Fail-loud instead: leave the fields empty so the
                    # interface skips the IPv4 anchor, and let whichever
                    # protocol later complains ("no IPv4 configured on
                    # interface vlanN") point the operator at the real
                    # root cause.
                    logger.warning(
                        f"[FRR] v0.5.419 GG7: no IPv4 configured and "
                        f"dhcp_mode={dhcp_mode!r}; NOT falling back to "
                        f"192.168.0.2/24 — operator must supply "
                        f"ipv4_address."
                    )
                    ipv4_addr = ''
                    ipv4_mask = ''

            # Extract IPv6 address and mask
            ipv6_addr = ''
            ipv6_mask = ''
            if ipv6:
                ipv6_addr, ipv6_mask = self._address_and_mask(device_id, device_config, 'ipv6')
            
            # Get loopback IPs
            loopback_ipv4 = device_config.get('loopback_ipv4', '') if device_config else ''
            loopback_ipv6 = device_config.get('loopback_ipv6', '') if device_config else ''
            
            logger.info(f"[FRR] _configure_interfaces called with loopback_ipv4={loopback_ipv4}, loopback_ipv6={loopback_ipv6} from device_config")
            
            # If not in device_config, try to get from database
            if not loopback_ipv4 or not loopback_ipv6:
                try:
                    from utils.device_database import DeviceDatabase
                    device_db = DeviceDatabase()
                    device_data = device_db.get_device(device_id) if device_id else None
                    if device_data:
                        if not loopback_ipv4:
                            loopback_ipv4 = device_data.get('loopback_ipv4', '')
                            logger.info(f"[FRR] Retrieved loopback_ipv4={loopback_ipv4} from database")
                        if not loopback_ipv6:
                            loopback_ipv6 = device_data.get('loopback_ipv6', '')
                            logger.info(f"[FRR] Retrieved loopback_ipv6={loopback_ipv6} from database")
                except Exception as e:
                    logger.warning(f"[FRR] Could not retrieve loopback IPs from database: {e}")
            
            # Clean loopback IPs
            router_id = ''
            if device_config:
                router_id = (device_config.get('router_id') or '').split('/')[0]

            if loopback_ipv4:
                loopback_ipv4 = loopback_ipv4.split('/')[0]
            elif ipv4_addr:
                loopback_ipv4 = ipv4_addr
                logger.info(f"[FRR] Using interface IPv4 {ipv4_addr} as loopback fallback")
            elif router_id:
                loopback_ipv4 = router_id
                logger.info(f"[FRR] Using router_id {router_id} as loopback fallback")
            else:
                # v0.5.419 (audit stream-GG7): NEVER fall back to the
                # shared hardcoded `1.1.1.1` loopback. Any two devices
                # that both hit this fallback share the same OSPF/BGP
                # router-id → OSPF "duplicate router ID" errors, BGP
                # neighbor stays in Idle/Active forever. Leave the
                # loopback empty; the subsequent configure block
                # skips loopback-IP setup when it's empty.
                logger.warning(
                    f"[FRR] v0.5.419 GG7: no loopback_ipv4 / ipv4 / "
                    f"router_id available for {(device_config or {}).get('device_name') or device_id}; NOT "
                    f"falling back to 1.1.1.1 — leaving loopback "
                    f"IPv4 unset. Operator must supply loopback_ipv4 "
                    f"or router_id to get a unique router identifier."
                )
                loopback_ipv4 = ''
            
            if loopback_ipv6:
                loopback_ipv6 = loopback_ipv6.split('/')[0]
            
            logger.info(f"[FRR] Final loopback values: loopback_ipv4={loopback_ipv4}, loopback_ipv6={loopback_ipv6}")
            
            # Get MTU from device_config
            mtu = device_config.get('mtu', '1500') if device_config else '1500'
            
            # Build vtysh commands for interface configuration.
            # If this device was provisioned into a VRF (multi-device
            # isolation), bind the interface to that VRF inside FRR
            # too — FRR needs to mirror the kernel-level VRF master so
            # protocol daemons resolve neighbors via the right table.
            vrf_name = (device_config or {}).get('vrf_name') if device_config else None
            vtysh_commands = ["configure terminal", f"interface {iface_name}"]
            if vrf_name:
                vtysh_commands.append(f" vrf {vrf_name}")

            if ipv4_addr:
                vtysh_commands.append(f" ip address {ipv4_addr}/{ipv4_mask}")
            else:
                vtysh_commands.append(" no ip address")
            
            if ipv6_addr:
                vtysh_commands.append(f" ipv6 address {ipv6_addr}/{ipv6_mask}")
            
            # Set MTU if provided
            # v0.5.356 (audit frr-mtu-int-coerce): pre-fix
            # `mtu.isdigit()` assumed str. Some apply paths persist
            # the mtu column as an integer (device_database
            # normalization); the AttributeError from `int.isdigit`
            # was swallowed by the surrounding except → the whole
            # `_configure_interfaces` returned False and the
            # container came up with NO ip mtu line, silently. Now:
            # coerce to str before `.isdigit()` so both str and int
            # DB shapes work.
            if mtu and str(mtu).isdigit():
                vtysh_commands.append(f" ip mtu {mtu}")
            
            vtysh_commands.extend([
                " no shutdown",
                "exit",
            ])
            
            # Note: Loopback IPs are now configured by OSPF/ISIS protocol configuration, not here
            # This ensures loopback IPs are only configured when OSPF/ISIS are enabled
            # Loopback interface will be configured by the protocol-specific functions
            vtysh_commands.extend([
                "end"
            ])
            
            # CRITICAL: Wait for mgmtd to be running before attempting vtysh commands
            # FRR 10.0 with integrated-vtysh-config requires mgmtd to be running
            max_wait = 10  # Wait up to 10 seconds
            wait_interval = 1  # Check every second
            mgmtd_running = False
            for i in range(max_wait):
                # v0.5.419 (audit stream-GG6): 3s timeout — a stuck
                # docker exec here would freeze the whole wait loop.
                check_result = _exec_run_with_timeout(container, ["bash", "-c", "pgrep -f mgmtd > /dev/null && echo 'running' || echo 'not_running'"], timeout_sec=3.0)
                if check_result is None:
                    logger.warning(f"[FRR] mgmtd pgrep check {i+1}/{max_wait} exceeded 3s timeout (GG6)")
                    time.sleep(wait_interval)
                    continue
                check_output = check_result.output.decode('utf-8') if isinstance(check_result.output, bytes) else str(check_result.output)
                if 'running' in check_output.strip():
                    mgmtd_running = True
                    logger.info(f"[FRR] mgmtd is running (waited {i} seconds)")
                    break
                else:
                    logger.debug(f"[FRR] Waiting for mgmtd to start... ({i+1}/{max_wait})")
                    time.sleep(wait_interval)

            if not mgmtd_running:
                logger.warning(f"[FRR] mgmtd is not running after {max_wait} seconds, attempting to start it manually")
                # Try to start mgmtd manually
                # v0.5.419 (audit stream-GG6): 5s timeout — fork+exec
                # of mgmtd should return within a second; anything
                # longer is a stuck docker exec, not a slow daemon.
                start_mgmtd_result = _exec_run_with_timeout(container, ["bash", "-c", "/usr/lib/frr/mgmtd -d -A 127.0.0.1 2>&1 || true"], timeout_sec=5.0)
                if start_mgmtd_result is None:
                    logger.warning(f"[FRR] mgmtd manual-start exceeded 5s timeout (GG6)")
                time.sleep(2)  # Give mgmtd time to start
                # Check again
                check_result = _exec_run_with_timeout(container, ["bash", "-c", "pgrep -f mgmtd > /dev/null && echo 'running' || echo 'not_running'"], timeout_sec=3.0)
                check_output = (check_result.output.decode('utf-8') if isinstance(check_result.output, bytes) else str(check_result.output)) if check_result is not None else ""
                if 'running' in check_output.strip():
                    mgmtd_running = True
                    logger.info(f"[FRR] Successfully started mgmtd manually")
                else:
                    logger.warning(f"[FRR] mgmtd still not running, loopback configuration may fail")
            
            # Execute commands
            config_commands = "\n".join(vtysh_commands)
            exec_cmd = f"vtysh << 'EOF'\n{config_commands}\nEOF"
            
            logger.info(f"[FRR] Executing loopback configuration commands in container {container_name} (mgmtd_running={mgmtd_running})")
            logger.debug(f"[FRR] Full command sequence:\n{config_commands}")
            # v0.5.419 (audit stream-GG5 + GG6): timeout + output scan.
            result = _exec_run_with_timeout(container, ["bash", "-c", exec_cmd], timeout_sec=20.0)
            if result is None:
                logger.error(f"[FRR] vtysh interface-configure in container {container_name} exceeded 20s timeout (GG6)")
                return False
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            if result.exit_code != 0:
                logger.error(f"[FRR] Failed to configure interfaces in container {container_name}: exit_code={result.exit_code}, output={output_str}")
                return False
            if _vtysh_output_has_error(output_str):
                logger.error(f"[FRR] vtysh output for {container_name} interface-configure contained error markers despite rc=0 (GG5); refusing to report success. Output:\n{output_str}")
                return False
            else:
                logger.info(f"[FRR] Loopback configuration command executed successfully (exit_code=0)")
                if output_str:
                    logger.info(f"[FRR] vtysh command output: {output_str}")
                
                # CRITICAL: Manually update FRR config file to include loopback IPs
                # FRR 10.0 with integrated-vtysh-config doesn't always persist interface IPs
                # We need to manually edit /etc/frr/frr.conf to ensure loopback IPs are saved
                try:
                    config_file = "/etc/frr/frr.conf"
                    # v0.5.419 (audit stream-GG6): 5s timeout.
                    read_result = _exec_run_with_timeout(container, ["bash", "-c", f"cat {config_file}"], timeout_sec=5.0)
                    if read_result is None:
                        logger.warning(f"[FRR] cat {config_file} exceeded 5s timeout (GG6); skipping manual frr.conf update")
                        raise RuntimeError("frr.conf read timeout")
                    config_content = read_result.output.decode('utf-8') if isinstance(read_result.output, bytes) else str(read_result.output)
                    
                    # Check if loopback interface section exists
                    lines = config_content.split('\n')
                    new_lines = []
                    in_loopback_section = False
                    loopback_has_ipv4 = False
                    loopback_has_ipv6 = False
                    loopback_section_found = False
                    loopback_section_index = -1
                    
                    # First pass: find if loopback section exists and check for IPs
                    for i, line in enumerate(lines):
                        if line.strip() == "interface lo":
                            loopback_section_found = True
                            loopback_section_index = i
                            in_loopback_section = True
                            # Check if IPs are already in the next few lines
                            for j in range(i+1, min(i+20, len(lines))):
                                if lines[j].strip().startswith("interface ") and "lo" not in lines[j]:
                                    break
                                if lines[j].strip() == "!" or lines[j].strip() == "exit":
                                    if j > i + 1:  # Only break if we've seen at least one line after interface lo
                                        break
                                if loopback_ipv4 and f"ip address {loopback_ipv4}/32" in lines[j]:
                                    loopback_has_ipv4 = True
                                if loopback_ipv6 and f"ipv6 address {loopback_ipv6}/128" in lines[j]:
                                    loopback_has_ipv6 = True
                            break
                    
                    # Second pass: build new config
                    in_loopback_section = False
                    for i, line in enumerate(lines):
                        if line.strip() == "interface lo":
                            in_loopback_section = True
                            new_lines.append(line)
                            # Add IPs if not present
                            if loopback_ipv4 and not loopback_has_ipv4:
                                new_lines.append(f" ip address {loopback_ipv4}/32")
                                logger.info(f"[FRR] Manually adding loopback IPv4 {loopback_ipv4}/32 to config file")
                            if loopback_ipv6 and not loopback_has_ipv6:
                                new_lines.append(f" ipv6 address {loopback_ipv6}/128")
                                logger.info(f"[FRR] Manually adding loopback IPv6 {loopback_ipv6}/128 to config file")
                        elif in_loopback_section and (line.strip().startswith("interface ") or (line.strip() == "!" and i > loopback_section_index + 1)):
                            in_loopback_section = False
                            new_lines.append(line)
                        else:
                            new_lines.append(line)
                    
                    # If loopback section doesn't exist, add it before the first router section
                    if not loopback_section_found and (loopback_ipv4 or loopback_ipv6):
                        logger.info(f"[FRR] Loopback interface section not found, creating it")
                        # Find where to insert (before first router section or at end of interfaces)
                        insert_index = -1
                        for i, line in enumerate(new_lines):
                            if line.strip().startswith("router "):
                                insert_index = i
                                break
                        
                        if insert_index > 0:
                            # Insert before router section
                            loopback_section = ["!"]
                            if loopback_ipv4:
                                loopback_section.append("interface lo")
                                loopback_section.append(f" ip address {loopback_ipv4}/32")
                            if loopback_ipv6:
                                if not loopback_ipv4:
                                    loopback_section.append("interface lo")
                                loopback_section.append(f" ipv6 address {loopback_ipv6}/128")
                            loopback_section.append("exit")
                            loopback_section.append("!")
                            new_lines = new_lines[:insert_index] + loopback_section + new_lines[insert_index:]
                            logger.info(f"[FRR] Created new loopback interface section in config file")
                        else:
                            # Append at end
                            new_lines.append("!")
                            if loopback_ipv4:
                                new_lines.append("interface lo")
                                new_lines.append(f" ip address {loopback_ipv4}/32")
                            if loopback_ipv6:
                                if not loopback_ipv4:
                                    new_lines.append("interface lo")
                                new_lines.append(f" ipv6 address {loopback_ipv6}/128")
                            new_lines.append("exit")
                            logger.info(f"[FRR] Appended loopback interface section to config file")
                    
                    # Write updated config back
                    updated_config = '\n'.join(new_lines)
                    # v0.5.419 (audit stream-GG5 + GG6): timeout + output scan.
                    write_result = _exec_run_with_timeout(container, ["bash", "-c", f"cat > {config_file} << 'CONFIGEOF'\n{updated_config}\nCONFIGEOF"], timeout_sec=10.0)
                    if write_result is None:
                        logger.warning(f"[FRR] frr.conf write to {container_name} exceeded 10s timeout (GG6); skipping reload")
                    elif write_result.exit_code == 0:
                        logger.info(f"[FRR] Successfully updated FRR config file with loopback IPs")
                        # Reload FRR configuration
                        reload_result = _exec_run_with_timeout(container, ["bash", "-c", "vtysh -c 'configure terminal' -c 'end' -c 'reload' 2>&1 || true"], timeout_sec=15.0)
                        if reload_result is None:
                            logger.warning(f"[FRR] vtysh reload in {container_name} exceeded 15s timeout (GG6)")
                        else:
                            _rout = reload_result.output.decode('utf-8') if isinstance(reload_result.output, bytes) else str(reload_result.output)
                            logger.debug(f"[FRR] FRR reload result: {_rout}")
                            if _vtysh_output_has_error(_rout):
                                logger.warning(f"[FRR] vtysh reload output for {container_name} contained error markers (GG5): {_rout}")
                    else:
                        logger.warning(f"[FRR] Failed to write updated config file: {write_result.output.decode('utf-8') if isinstance(write_result.output, bytes) else str(write_result.output)}")
                except Exception as e:
                    logger.warning(f"[FRR] Failed to manually update FRR config file: {e}")
                
                # CRITICAL: Also configure loopback IP directly using ip command as a fallback
                # Sometimes FRR's vtysh doesn't immediately apply the IP to the kernel
                # This ensures the IP is actually configured on the interface
                # v0.5.365 (audit frr-loopback-shell-injection, S6):
                # pre-fix, `loopback_ipv4` / `loopback_ipv6` were
                # interpolated straight into a `bash -c` string. A
                # device record with `loopback_ipv4: "1.1.1.1;
                # ip link del ens2f0"` executed as root INSIDE a
                # privileged container that mounts host paths
                # (`/var/log/frr` rw) with cap_add=ALL. Now: strip
                # the address through `ipaddress.ip_address(...)` —
                # any shell metachar makes construction raise and
                # we skip the anchor with a clear log line. Also
                # switch to argv-list form (`ip addr add …` +
                # `ip addr replace …` as separate exec_run calls)
                # so no `bash -c` at all.
                import ipaddress as _ipa
                if loopback_ipv4:
                    try:
                        _v4 = str(_ipa.IPv4Address(str(loopback_ipv4).split("/")[0].strip()))
                    except (ValueError, _ipa.AddressValueError):
                        logger.warning(
                            f"[FRR] v0.5.365: refusing to configure loopback "
                            f"IPv4 — value {loopback_ipv4!r} is not a valid "
                            f"IPv4 address (shell-injection guard)"
                        )
                        _v4 = None
                    if _v4:
                        # v0.5.419 (audit stream-GG6): 5s timeout — iproute2
                        # should return in milliseconds; a longer wait is
                        # a stuck docker exec.
                        _add = _exec_run_with_timeout(container, ["ip", "addr", "add", f"{_v4}/32", "dev", "lo"], timeout_sec=5.0)
                        if _add is None:
                            logger.warning(f"[FRR] ip addr add {_v4}/32 exceeded 5s timeout (GG6)")
                        elif _add.exit_code != 0:
                            _rep = _exec_run_with_timeout(container, ["ip", "addr", "replace", f"{_v4}/32", "dev", "lo"], timeout_sec=5.0)
                            if _rep is None:
                                logger.warning(f"[FRR] ip addr replace {_v4}/32 exceeded 5s timeout (GG6)")
                            else:
                                _out = _rep.output.decode('utf-8') if isinstance(_rep.output, bytes) else str(_rep.output)
                                if _rep.exit_code == 0:
                                    logger.info(f"[FRR] Successfully replaced loopback IPv4 {_v4}/32")
                                else:
                                    logger.warning(f"[FRR] Failed to configure loopback IPv4 (may already exist): {_out}")
                        else:
                            logger.info(f"[FRR] Successfully added loopback IPv4 {_v4}/32")

                if loopback_ipv6:
                    try:
                        _v6 = str(_ipa.IPv6Address(str(loopback_ipv6).split("/")[0].strip()))
                    except (ValueError, _ipa.AddressValueError):
                        logger.warning(
                            f"[FRR] v0.5.365: refusing to configure loopback "
                            f"IPv6 — value {loopback_ipv6!r} is not a valid "
                            f"IPv6 address (shell-injection guard)"
                        )
                        _v6 = None
                    if _v6:
                        # v0.5.419 (audit stream-GG6): 5s timeout.
                        _add6 = _exec_run_with_timeout(container, ["ip", "-6", "addr", "add", f"{_v6}/128", "dev", "lo"], timeout_sec=5.0)
                        if _add6 is None:
                            logger.warning(f"[FRR] ip -6 addr add {_v6}/128 exceeded 5s timeout (GG6)")
                        elif _add6.exit_code != 0:
                            _rep6 = _exec_run_with_timeout(container, ["ip", "-6", "addr", "replace", f"{_v6}/128", "dev", "lo"], timeout_sec=5.0)
                            if _rep6 is None:
                                logger.warning(f"[FRR] ip -6 addr replace {_v6}/128 exceeded 5s timeout (GG6)")
                            else:
                                _out6 = _rep6.output.decode('utf-8') if isinstance(_rep6.output, bytes) else str(_rep6.output)
                                if _rep6.exit_code == 0:
                                    logger.info(f"[FRR] Successfully replaced loopback IPv6 {_v6}/128")
                                else:
                                    logger.warning(f"[FRR] Failed to configure loopback IPv6 (may already exist): {_out6}")
                        else:
                            logger.info(f"[FRR] Successfully added loopback IPv6 {_v6}/128")
            
            # v0.5.419 (audit stream-GG3): the pre-fix verify/diagnostic
            # block that lived here (6 `container.exec_run(["bash","-c",
            # f"... {loopback_ipv4} ..."])` sites) f-string-interpolated
            # the OPERATOR-SUPPLIED loopback IPs into `bash -c` without
            # validation — the v0.5.365 S6 fix hardened only the
            # `ip addr add` argv-list sites above, not these diagnostic
            # greps. A device DB row with a loopback field containing
            # `'; rm -rf /;echo '` was accepted at the input layer,
            # passed through the ip-addr-add path, then injected shell
            # at the verify step inside a `privileged=True,
            # cap_add=['ALL']` container with host paths bind-mounted
            # rw. The block emitted "configured / NOT configured" log
            # lines that nothing downstream parsed, so deleting it has
            # no behavioural cost beyond losing those info lines.
            logger.info(f"[FRR] ✅ Successfully configured interfaces (loopback IPv4={loopback_ipv4}, loopback IPv6={loopback_ipv6}) in container {container_name}")
            return True
            
        except Exception as e:
            logger.error(f"[FRR] Error configuring interfaces in container {container_name}: {e}")
            return False
    
    def _configure_global_router_id(self, container_name: str, device_id: str, device_config: Dict = None) -> bool:
        """
        Configure global router-id in FRR container.
        Router-id must be loopback IPv4 if available.
        
        Args:
            container_name: Container name
            device_id: Device ID
            device_config: Device configuration dict (optional)
            
        Returns:
            True if successful, False otherwise
        """
        try:
            container = self.client.containers.get(container_name)
            
            # Get router-id (must be loopback IPv4)
            loopback_ipv4 = None
            
            # First, try to get loopback IPv4 from device_config
            if device_config:
                loopback_ipv4 = device_config.get('loopback_ipv4')
                if loopback_ipv4 and loopback_ipv4.strip():
                    loopback_ipv4 = loopback_ipv4.strip().split('/')[0]
            
            # If not in device_config, try to get from database
            if not loopback_ipv4:
                try:
                    from utils.device_database import DeviceDatabase
                    device_db = DeviceDatabase()
                    device_data = device_db.get_device(device_id)
                    if device_data:
                        loopback_ipv4 = device_data.get('loopback_ipv4')
                        if loopback_ipv4 and loopback_ipv4.strip():
                            loopback_ipv4 = loopback_ipv4.strip().split('/')[0]
                except Exception as e:
                    logger.debug(f"[FRR] Could not retrieve loopback IPv4 from database: {e}")
            
            dhcp_mode = (device_config.get('dhcp_mode') or '').lower() if device_config else ''
            
            # Router ID must be loopback IPv4
            if loopback_ipv4:
                router_id = loopback_ipv4
                logger.info(f"[FRR] Using loopback IPv4 {router_id} as global router-id")
            else:
                # Fallback to interface IPv4 if loopback not available
                ipv4 = device_config.get('ipv4') if device_config else None
                if ipv4:
                    router_id = ipv4.split('/')[0] if '/' in ipv4 else ipv4
                    logger.warning(f"[FRR] Loopback IPv4 not found, using interface IPv4 {router_id} as global router-id (fallback)")
                elif dhcp_mode == "client":
                    logger.info(f"[FRR] DHCP client device {device_id}: no router-id configured until lease provides an address")
                    return True
                else:
                    # v0.5.419 (audit stream-GG7): NEVER fall back to the
                    # shared `192.168.0.2` router-id. Two devices with
                    # the same router-id cause OSPF neighbor rejection
                    # ("duplicate router ID") and BGP OPEN "bad BGP
                    # identifier". Use the deterministic per-device
                    # derivation instead — same `md5(device_id) %
                    # 2^24` scheme that `_derive_router_id_from_device_id`
                    # uses elsewhere so router-id stays consistent
                    # across restarts.
                    try:
                        router_id = frr_manager._derive_router_id_from_device_id(device_id)
                    except Exception:
                        # The derivation never raises in practice but
                        # treat it as a hard skip rather than reusing
                        # the shared fallback.
                        logger.warning(
                            f"[FRR] v0.5.419 GG7: no IPv4 available and "
                            f"router-id derivation failed for device "
                            f"{device_id}; skipping global router-id "
                            f"configure (no shared fallback)."
                        )
                        return False
                    logger.warning(
                        f"[FRR] v0.5.419 GG7: no IPv4 available for "
                        f"device {device_id}; derived unique router-id "
                        f"{router_id} from device_id (no shared "
                        f"192.168.0.2 fallback)."
                    )
            
            # Configure global router-id using vtysh
            vtysh_commands = [
                "configure terminal",
                f"ip router-id {router_id}",
                "exit",
            ]
            
            # Execute commands using here-doc to maintain context
            config_commands = "\n".join(vtysh_commands)
            exec_cmd = f"vtysh << 'EOF'\n{config_commands}\nEOF"
            
            logger.info(f"[FRR] Configuring global router-id {router_id} in container {container_name}")
            # v0.5.419 (audit stream-GG5 + GG6): timeout + output scan.
            result = _exec_run_with_timeout(container, ["bash", "-c", exec_cmd], timeout_sec=10.0)
            if result is None:
                logger.warning(f"[FRR] global router-id configure in {container_name} exceeded 10s timeout (GG6)")
                return False
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            if result.exit_code != 0:
                logger.warning(f"[FRR] Failed to configure global router-id in container {container_name}: {output_str}")
                return False
            if _vtysh_output_has_error(output_str):
                logger.warning(f"[FRR] vtysh output for {container_name} global router-id configure contained error markers despite rc=0 (GG5): {output_str}")
                return False
            logger.info(f"[FRR] ✅ Successfully configured global router-id {router_id} in container {container_name}")
            return True
                
        except Exception as e:
            logger.error(f"[FRR] Failed to configure global router-id for container {container_name}: {e}")
            import traceback
            logger.error(f"[FRR] Traceback: {traceback.format_exc()}")
            return False
    
    def _find_existing_container(self, device_id: str, device_name: str = None,
                                 errors: Optional[list] = None):
        """v0.5.382 (audit FRR-W2): look up the container under
        BOTH candidate prefixes.

        Pre-fix, `_get_container_name` picked its prefix from the
        LIVE `dhcp_mode` value in the DB. If the operator flipped
        dhcp_mode after container creation (e.g. client → server, or
        deleted the DB row before stopping), stop_frr_container
        looked up the wrong name, got NotFound, returned True, and
        left the original `dhcp-frr-<id>` (or `ostg-frr-<id>`)
        container running with its VRF still enslaving the
        interface — a silent orphan that `cleanup_all_containers`
        would then reap 5 min later, yanking the VRF out from under
        whatever the operator did next.

        Returns (container, actual_name) or (None, primary_name). When
        Docker did not say, the exception is added to ``errors``.
        """
        primary_name = self._get_container_name(device_id, device_name)
        try:
            _c = self.client.containers.get(primary_name)
            return _c, primary_name
        except docker.errors.NotFound:
            pass
        except Exception as _e:
            logger.warning(f"[FRR] primary lookup {primary_name} raised: {_e}")
            if errors is not None:
                errors.append(_e)
            return None, primary_name
        # Try the alt prefix (mode-flipped since creation).
        _alt_prefix = (self.container_prefix
                       if primary_name.startswith("dhcp-frr-")
                       else "dhcp-frr")
        _alt_name = f"{_alt_prefix}-{device_id}"
        if _alt_name == primary_name:
            return None, primary_name
        try:
            _c = self.client.containers.get(_alt_name)
            logger.info(
                f"[FRR] container found under alt name {_alt_name} "
                f"(primary was {primary_name}); dhcp_mode likely "
                f"changed since creation"
            )
            return _c, _alt_name
        except docker.errors.NotFound:
            return None, primary_name
        except Exception as _e:
            logger.warning(f"[FRR] alt lookup {_alt_name} raised: {_e}")
            if errors is not None:
                errors.append(_e)
            return None, primary_name

    def _container_named(self, name: str):
        """The container with exactly this name, or None. Raises when
        Docker does not answer."""
        try:
            return self.client.containers.get(name)
        except docker.errors.NotFound:
            return None

    def stop_frr_container(self, device_id: str, device_name: str = None, remove: bool = False,
                           report: Optional[Dict[str, Any]] = None,
                           only: Optional[str] = None) -> bool:
        """Stop (and optionally remove) FRR container.

        v0.5.428: pass a dict as `report` to learn what happened
        (container_found / container_removed / vrf_removed / error). The
        bool return is unchanged for existing callers.

        `only` is the exact name of the container to take. A device can
        have two after its DHCP mode changed, and the lookup below may
        find the one in use instead of the one the user chose.

        v0.5.382 (audit FRR-W1 + W2 + W3): three coupled fixes:
        - W2: try BOTH `ostg-frr-<id>` and `dhcp-frr-<id>` when
          looking up (dhcp_mode may have flipped since creation).
        - W3: VRF teardown moved to a `finally`-shaped path so a
          `container.remove()` failure no longer leaves the
          interface stuck enslaved to a dead VRF.
        - W1: on `remove=True`, release the VRF table-id allocation
          via `_release_vrf_table` so the 1000..3999 range doesn't
          leak entries across device delete churn. Was a defined-
          but-never-called helper.
        """
        try:
            # v0.5.386 (audit FRR-B4): reconnect docker client if
            # dockerd was restarted since our last successful call.
            self._ensure_client()
            _errors: list = []
            _teardown = remove
            if only:
                container, container_name = self._container_named(only), only
                # The device's other container still uses the VRF.
                if any(self._container_named(prefix + device_id) is not None
                       for prefix in _MANAGED_CONTAINER_PREFIXES
                       if prefix + device_id != only):
                    _teardown = False
            else:
                container, container_name = self._find_existing_container(
                    device_id, device_name, _errors)

            _stopped_ok = False
            _removed_ok = False
            _vrf_ok = None
            if container is not None:
                logger.info(f"[FRR] Stopping container {container_name}")
                try:
                    container.stop(timeout=10)
                    _stopped_ok = True
                except Exception as _stop_exc:
                    _errors.append(_stop_exc)
                    logger.warning(
                        f"[FRR] container.stop() failed for "
                        f"{container_name}: {_stop_exc}"
                    )
                if remove:
                    logger.info(f"[FRR] Removing container {container_name}")
                    try:
                        container.remove(force=True)
                        _removed_ok = True
                        logger.info(f"[FRR] Container {container_name} removed successfully")
                    except docker.errors.NotFound:
                        _removed_ok = True      # someone else was faster
                    except Exception as _remove_exc:
                        _errors.append(_remove_exc)
                        # v0.5.382 (W3): SWALLOW here so the VRF
                        # cleanup below still runs. Pre-fix, this
                        # raise fell through to the outer except
                        # and _remove_vrf was skipped.
                        logger.warning(
                            f"[FRR] container.remove() failed for "
                            f"{container_name}: {_remove_exc}; "
                            f"proceeding with VRF teardown anyway"
                        )
                else:
                    logger.info(f"[FRR] Container {container_name} stopped successfully (not removed)")
            else:
                logger.info(f"[FRR] Container {container_name} not found")

            if remove:
                _give_back_forwarding(self.client)
            if _teardown:
                self._remove_loopback_addresses(device_id)

            # v0.5.382 (W3 + W1): VRF teardown + table release always
            # run on remove=True, regardless of whether container.stop
            # or container.remove succeeded. Pre-fix, a remove()
            # exception skipped this whole block.
            if _teardown:
                try:
                    _iface = None
                    _rec = None
                    try:
                        from utils.device_database import DeviceDatabase
                        _rec = DeviceDatabase().get_device(device_id) if device_id else None
                        if _rec:
                            _stored = (_rec.get("interface") or "").strip()
                            _iface = _stored.split("@", 1)[0] if _stored else None
                    except Exception:
                        _iface = None
                    # v0.5.428 (srv01 device-remove id guard): the VRF
                    # name is DERIVED (11 hex chars of the id), so an
                    # unknown id can map onto a real device's VRF —
                    # srv01 lost vrf-b403cccccbe to a remove for
                    # "<real id> t2-devA". Only tear it down when this
                    # exact device_id is known: a DB row or a container
                    # under its exact name.
                    if container is not None or _rec:
                        _vrf_ok = self._remove_vrf(device_id, _iface)
                    else:
                        logger.info(
                            f"[VRF] device {device_id}: no DB row and no "
                            f"container — leaving {self._vrf_name(device_id)} "
                            f"alone (derived name may belong to another device)"
                        )
                except Exception as _vrf_exc:
                    logger.warning(f"[VRF] cleanup on stop failed for {device_id}: {_vrf_exc}")
                # v0.5.382 (W1): release the VRF table id
                # allocation so the 1000..3999 slot range doesn't
                # leak entries over device delete churn.
                try:
                    self._release_vrf_table(device_id)
                except Exception as _rel_exc:
                    logger.warning(
                        f"[VRF ALLOC] release on stop failed for "
                        f"{device_id}: {_rel_exc}"
                    )

            if report is not None:
                report.update({
                    # None: Docker did not say
                    "container_found": True if container is not None
                    else None if _errors else False,
                    "container_name": container_name,
                    "container_stopped": _stopped_ok,
                    "container_removed": _removed_ok,
                    "vrf_removed": _vrf_ok,
                    # v0.5.428: why it may still run (an exception), or None
                    "error": _errors[-1] if _errors else None,
                })
            return True

        except Exception as e:
            logger.error(f"[FRR] Failed to stop FRR container for device {device_id}: {e}")
            if report is not None:
                report["error"] = e
            return False


def _bgp_connect_retry() -> int:
    from utils.bgp import CONNECT_RETRY     # that module needs this one
    return CONNECT_RETRY


def _give_back_forwarding(client: Any) -> None:
    """IPv6 forwarding of the server is as it was when no container is left
    in which FRR runs, or can run again."""
    try:
        if not any((c.name or "").startswith(_MANAGED_CONTAINER_PREFIXES)
                   for c in client.containers.list(all=True, ignore_removed=True)):
            host_state.give_back_forwarding()
    except Exception as exc:
        logger.warning(f"[HOST STATE] IPv6 forwarding was not looked at: {exc}")


def _is_on_other_vlan(manager: Any, device_id: str, name: str, interface: str) -> bool:
    """Was this container made for ``vlan30``, and the VLAN of the device is
    ``vlan30-ens3f0``, or the other way round? The names change when the
    cards get their VLANs in another order after a reboot, and older versions
    took ``vlan30`` for every card. FRR in the container then sets up the
    VLAN of another device. That one also leaves the table of this device."""
    if not re.match(r"vlan\d+(-|$)", interface):
        return False
    try:
        env = manager.client.containers.get(name).attrs["Config"]["Env"]
        other = next((e.partition("=")[2] for e in env if e.startswith("INTERFACE=")), "")
        if other == interface or other.split("-")[0] != interface.split("-")[0]:
            return False
        link = subprocess.run(["ip", "-o", "link", "show", other],
                              capture_output=True, text=True, timeout=5).stdout or ""
        if f" master {manager._vrf_name(device_id)} " in link:
            subprocess.run(["ip", "link", "set", other, "nomaster"],
                           capture_output=True, text=True, timeout=5)
    except Exception as exc:
        logger.debug(f"[FRR] Could not tell the interface of {name}: {exc}")
        return False
    logger.info(f"[FRR] {name} was made for {other}, but {device_id} is on {interface}")
    return True


def remove_former_container(manager: Any, device_id: str, current: str, interface: str = "") -> str:
    """v0.5.428: a device has another container as a DHCP client. When that
    is switched on or off, the old one ran on with its BGP and OSPF on the
    same interface. Remove it. Returns why that failed, or "".

    The current one goes too when it was not made for `interface`, see
    _is_on_other_vlan(). The caller then makes a new one."""
    import docker.errors
    for mode in ("client", "static"):
        name = manager._get_container_name(device_id, None, dhcp_mode=mode)
        if name == current and not _is_on_other_vlan(manager, device_id, name, interface):
            continue
        try:
            try_docker(lambda: manager.client.containers.get(name).remove(force=True))
            logger.info(f"[FRR] Removed {name}: {device_id} uses {current} now")
        except docker.errors.NotFound:
            pass
        except Exception as exc:
            logger.error(f"[FRR] Could not remove {name}, which {device_id} no longer uses: {exc}")
            return docker_reason(exc)
    return ""


# Global instance — lazily created.
#
# Previously this was `frr_manager = FRRDockerManager()`, which called
# `docker.from_env()` at IMPORT time. That made `import utils.frr_docker`
# require a running Docker daemon (and 1+ second connect) just to load the
# module — it broke headless test/lint environments and added a hard
# Docker dependency to anything that transitively imports this file.
# The lazy proxy defers the Docker connection until the first real method
# call, so import is side-effect-free. All existing `frr_manager.X` call
# sites work unchanged.
class _LazyFRRManager:
    """Transparent proxy that instantiates the real FRRDockerManager on
    first attribute access and forwards everything to it thereafter.

    NB: intentionally NOT using ``__slots__`` — the proxy needs a normal
    ``__dict__`` so callers (and ``unittest.mock.patch.object``) can SET
    attributes on it. Attributes set on the proxy live in its __dict__
    and take precedence; only *unset* attributes fall through to the real
    manager via ``__getattr__`` (which still defers the Docker connect
    until the first real method use — preserving import-without-Docker).
    """
    _real = None

    def _get(self):
        if _LazyFRRManager._real is None:
            _LazyFRRManager._real = FRRDockerManager()
        return _LazyFRRManager._real

    def __getattr__(self, name):
        # __getattr__ only fires for names not found on the instance/class,
        # so a patched/explicitly-set attribute shadows this and we never
        # recurse on _get / class internals.
        return getattr(self._get(), name)


frr_manager = _LazyFRRManager()

# setup_frr_network() was removed along with setup_network_infrastructure();
# FRR runs on host networking and needs no docker network/bridge setup.


# Container-name prefixes we manage. `ostg-frr` is the historical
# prefix kept for backwards compatibility; `dhcp-frr` is the DHCP-
# client variant added later (see _get_container_name).
_MANAGED_CONTAINER_PREFIXES = ("ostg-frr-", "dhcp-frr-")


def list_all_containers(strict: bool = False) -> List[Dict[str, str]]:
    """Enumerate every FRR container this manager owns.

    Returns a list of `{"name", "device_id", "status", "image"}` dicts.
    Empty list on docker errors so callers (status endpoints) can keep
    working when docker is unreachable. `strict` raises them instead, and
    does not wait a minute for a Docker that hangs.
    """
    out: List[Dict[str, str]] = []
    try:
        client = docker.from_env(timeout=10) if strict else docker.from_env()
        # A container that goes away while the list is read is no error.
        for c in client.containers.list(all=True, ignore_removed=True):
            name = c.name or ""
            for pfx in _MANAGED_CONTAINER_PREFIXES:
                if name.startswith(pfx):
                    device_id = name[len(pfx):]
                    image_tag = ""
                    try:
                        image_tag = (c.image.tags[0] if c.image and c.image.tags else "")
                    except Exception:
                        pass
                    out.append({
                        "name": name,
                        "device_id": device_id,
                        "status": c.status,
                        "image": image_tag,
                    })
                    break
    except Exception as exc:
        logger.warning(f"[FRR] list_all_containers failed: {exc}")
        if strict:
            raise
    return out


def cleanup_all_containers() -> int:
    """Force-remove every FRR container this manager owns.

    Called from the netgen-cleanup systemd unit on shutdown and from
    `utils/bgp.py` on a global reset. Best-effort: per-container errors
    are logged and skipped. Returns the count actually removed.

    IMPORTANT: only ORPHANED containers get removed — i.e. ones whose
    device_id no longer matches a row in the device DB. A running OR
    Exited container that still has a DB record is preserved, because:

      * Running: obviously in use.
      * Exited: the user explicitly Stopped this device; they expect
        to be able to Start it again later. If we wiped it on the
        next netgen-cleanup tick (every 5 minutes), the user reports
        "Stop is deleting the FRR container" — exactly the symptom
        that prompted this safer behaviour.

    The DB-membership check is best-effort: if the DB is unreachable
    we err on the side of caution and skip removal entirely rather
    than risk wiping live containers.
    """
    removed = 0
    try:
        # Build a set of known device_ids up front so we don't query
        # the DB per-container. Fail closed: if we can't read the DB,
        # don't remove anything.
        known_device_ids = None
        try:
            from utils.device_database import DeviceDatabase
            known_device_ids = {
                str(d.get("device_id"))
                for d in DeviceDatabase().get_all_devices(
                    limit=None, strict=True)
                if d.get("device_id")
            }
        except Exception as db_exc:
            logger.warning(
                f"[FRR] cleanup_all_containers: skipping (DB unreadable: {db_exc})"
            )
            return 0

        client = docker.from_env()
        for c in client.containers.list(all=True):
            name = c.name or ""
            if not any(name.startswith(p) for p in _MANAGED_CONTAINER_PREFIXES):
                continue
            # Recover the device_id from the container name.
            device_id = None
            for pfx in _MANAGED_CONTAINER_PREFIXES:
                if name.startswith(pfx):
                    device_id = name[len(pfx):]
                    break
            # Skip containers that still belong to a live device record
            # — that's the user-visible Stop/Start lifecycle, not an
            # orphan.
            if device_id and device_id in known_device_ids:
                logger.debug(
                    f"[FRR] cleanup: keeping {name} (device still in DB)"
                )
                continue
            try:
                c.remove(force=True)
                removed += 1
                logger.info(f"[FRR] cleanup: removed orphaned container {name}")
            except Exception as exc:
                logger.warning(f"[FRR] failed to remove {name}: {exc}")
            if device_id:
                # VRF only belongs to an orphan now — safe to drop.
                try:
                    frr_manager._remove_vrf(device_id, None)
                except Exception:
                    pass
        if removed:
            _give_back_forwarding(client)
    except Exception as exc:
        logger.warning(f"[FRR] cleanup_all_containers failed: {exc}")
    return removed


def start_frr_container(device_id: str, device_config: Dict) -> Optional[str]:
    """Start FRR container for device."""
    return frr_manager.start_frr_container(device_id, device_config)

def _read_kernel_vrf_tables() -> Optional[Dict[int, str]]:
    """Parse `ip -d -j link show type vrf` into {table_id: ifname}.
    None when it can't be read; {} when the kernel has no VRFs."""
    import json as _json
    try:
        _out = subprocess.run(
            ["ip", "-d", "-j", "link", "show", "type", "vrf"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return None
    if getattr(_out, "returncode", 1) != 0:
        return None
    try:
        _links = _json.loads((_out.stdout or "").strip() or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(_links, list):
        return None
    _tables: Dict[int, str] = {}
    for _link in _links:
        if not isinstance(_link, dict):
            continue
        _info = (_link.get("linkinfo") or {}).get("info_data") or {}
        try:
            _tid = int(_info.get("table"))
        except (TypeError, ValueError):
            continue
        _tables[_tid] = str(_link.get("ifname") or "")
    return _tables


def prune_vrf_table_allocations(live_device_ids) -> List[str]:
    """v0.5.428 (srv01 VRF table-id leak): drop vrf_table_map entries
    whose device_id is not in `live_device_ids`. Needs no docker daemon
    (safe at server startup). Returns the pruned ids."""
    return FRRDockerManager._vrf_allocator_view()._prune_vrf_allocations(live_device_ids)


def stop_frr_container(device_id: str, device_name: str = None, remove: bool = False,
                       report: Optional[Dict[str, Any]] = None) -> bool:
    """Stop (and optionally remove) FRR container for device.

    `report` (optional dict) is filled with container_found /
    container_removed / vrf_removed — see FRRDockerManager.stop_frr_container."""
    if report is None:
        return frr_manager.stop_frr_container(device_id, device_name, remove=remove)
    return frr_manager.stop_frr_container(device_id, device_name, remove=remove, report=report)

def configure_bgp_neighbor(device_id: str, neighbor_config: Dict, device_name: str = None) -> bool:
    """Configure BGP neighbor in FRR container."""
    try:
        # v0.5.419 (audit stream-GG8): reconnect docker client if
        # dockerd was restarted since our last successful call.
        # Pre-fix, _ensure_client ran only inside start/stop; the
        # legacy BGP wrappers would APIError-forever after a daemon
        # restart until netgen-server itself restarted.
        frr_manager._ensure_client()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)
        
        # Build BGP configuration commands
        local_as = neighbor_config.get('local_as', 65000)
        neighbor_ip = neighbor_config.get('neighbor_ip')
        neighbor_as = neighbor_config.get('neighbor_as', 65001)
        update_source = neighbor_config.get('update_source', neighbor_ip)
        
        if not neighbor_ip:
            logger.warning(f"[FRR] No BGP neighbor IP configured for container {container_name}")
            return False
        
        # Determine protocol from neighbor IP or explicit protocol setting
        protocol = neighbor_config.get('protocol', 'ipv4')
        is_ipv6 = ':' in neighbor_ip or protocol == 'ipv6'

        # If this device was provisioned with a VRF, scope the BGP
        # instance to it. `router bgp <asn> vrf <name>` makes bgpd
        # bind TCP/179 inside the VRF table, so multiple devices on
        # the same host won't collide on the listen socket.
        # v0.5.419 (audit stream-GG2): extract device_id from container
        # name using the shared helper that handles BOTH `ostg-frr-`
        # and `dhcp-frr-` prefixes. Pre-fix the strip only handled
        # `ostg-frr-`, so DHCP-client containers (prefix `dhcp-frr-`)
        # produced polluted device_ids → vrf_name_for_device returned
        # a mismatched VRF name → VRF probe reported "absent" → BGP
        # configured in the default VRF (the exact trap v0.5.385 A1
        # was supposed to prevent).
        device_id = _strip_container_prefix(container_name)
        vrf_name = neighbor_config.get('vrf_name') or frr_manager.vrf_name_for_device(device_id)
        # v0.5.385 (audit BGP-A1): VRF probe hardening.
        # Pre-fix, `subprocess.run(["ip","-o","link","show", vrf_name])`
        # was called WITHOUT `timeout=` (the sibling
        # `configure_bgp_for_device` uses `timeout=2`). On netlink
        # stall the whole apply hung. Worse, any transient nonzero
        # exit → `vrf_exists=False` → `router bgp <asn>` (DEFAULT
        # VRF), creating a duplicate BGP instance that never
        # establishes alongside the VRF-scoped one built earlier.
        # Fix: (1) add 2s timeout to match the sibling call; (2)
        # distinguish "VRF genuinely absent" (kernel confirmed no
        # such link) from "probe couldn't complete" — when the
        # probe fails (exception / non-zero + non-empty stderr),
        # SKIP this configure_bgp_neighbor invocation entirely
        # with a clear log line instead of silently landing in the
        # default VRF. The device's next apply will retry.
        vrf_exists = False
        _probe_failed = False
        if vrf_name:
            try:
                _check = subprocess.run(
                    ["ip", "-o", "link", "show", vrf_name],
                    capture_output=True, text=True, timeout=2,
                )
                if _check.returncode == 0:
                    vrf_exists = bool((_check.stdout or "").strip())
                else:
                    # returncode!=0 with empty stderr = "link not
                    # found" (legitimate absence). Anything on
                    # stderr = probe interference — don't guess.
                    _err = (_check.stderr or "").strip().lower()
                    if _err and "does not exist" not in _err \
                            and "cannot find" not in _err:
                        _probe_failed = True
                        logger.warning(
                            f"[BGP NEIGHBOR] VRF probe for {vrf_name!r} "
                            f"returned {_check.returncode} with stderr "
                            f"{_check.stderr!r}; skipping this "
                            f"configure_bgp_neighbor to avoid the "
                            f"duplicate-default-VRF-instance trap "
                            f"(v0.5.385 audit BGP-A1)"
                        )
            except subprocess.TimeoutExpired:
                _probe_failed = True
                logger.warning(
                    f"[BGP NEIGHBOR] VRF probe for {vrf_name!r} timed "
                    f"out after 2s; skipping this "
                    f"configure_bgp_neighbor (v0.5.385 audit BGP-A1)"
                )
            except Exception as _probe_exc:
                _probe_failed = True
                logger.warning(
                    f"[BGP NEIGHBOR] VRF probe for {vrf_name!r} raised "
                    f"{_probe_exc}; skipping this configure_bgp_neighbor "
                    f"(v0.5.385 audit BGP-A1)"
                )
        if _probe_failed:
            # Defer this apply. Callers see False + a log line that
            # names the reason; the device's next apply will retry
            # the probe. Better than spawning a duplicate BGP
            # instance in the default VRF that never establishes.
            return False
        router_bgp_cmd = f"router bgp {local_as} vrf {vrf_name}" if vrf_exists else f"router bgp {local_as}"

        commands = [
            "configure terminal",
            # v0.5.428: define the inbound permit-all route-map (config
            # node, before `router bgp`) — see BGP_INBOUND_PERMIT_ALL_RM.
            *bgp_inbound_permit_all_rm_lines(),
            router_bgp_cmd,
        ]
        # Get router-id (must be loopback IPv4)
        loopback_ipv4 = None
        try:
            from utils.device_database import DeviceDatabase
            device_db = DeviceDatabase()
            device_data = device_db.get_device(device_id) if device_id else None
            if device_data:
                loopback_ipv4 = device_data.get('loopback_ipv4')
                if loopback_ipv4 and loopback_ipv4.strip():
                    loopback_ipv4 = loopback_ipv4.strip().split('/')[0]
        except Exception as e:
            logger.debug(f"[FRR] Could not retrieve loopback IPv4 from database: {e}")
        
        # Router ID must be loopback IPv4
        if loopback_ipv4:
            router_id = loopback_ipv4
            logger.info(f"[FRR] Using loopback IPv4 {router_id} as router-id")
        else:
            # Fallback to update_source if loopback not available
            if update_source:
                router_id = update_source.split('/')[0] if '/' in update_source else update_source
                logger.warning(f"[FRR] Loopback IPv4 not found, using update_source {router_id} as router-id (fallback)")
            else:
                # v0.5.419 (audit stream-GG7): NEVER fall back to the
                # shared `192.168.0.2` router-id — same rationale as
                # the sibling fix in _configure_global_router_id above.
                # Use the deterministic per-device derivation so each
                # device still gets a unique, stable router-id.
                try:
                    router_id = frr_manager._derive_router_id_from_device_id(device_id)
                except Exception:
                    logger.warning(
                        f"[FRR] v0.5.419 GG7: no IPv4 / update_source "
                        f"and router-id derivation failed for device "
                        f"{device_id}; refusing to fall back to the "
                        f"shared 192.168.0.2."
                    )
                    return False
                logger.warning(
                    f"[FRR] v0.5.419 GG7: no IPv4 / update_source "
                    f"available for device {device_id}; derived unique "
                    f"router-id {router_id} (no shared 192.168.0.2 fallback)."
                )
        
        # Router-id and global knobs are managed by configure_bgp_for_device.
        # Avoid re-applying them here because FRR treats repeated graceful-restart
        # statements as config changes that return an error code.
        
        # Configure neighbor
        commands.extend([
            f"neighbor {neighbor_ip} remote-as {neighbor_as}",
            *([f"neighbor {neighbor_ip} update-source {update_source}"] if update_source else []),
            f"neighbor {neighbor_ip} timers {neighbor_config.get('keepalive', 30)} {neighbor_config.get('hold_time', 90)}",
            f"neighbor {neighbor_ip} timers connect {_bgp_connect_retry()}",
        ])
        
        # Configure address family based on protocol.
        # v0.5.428: bind the inbound permit-all so an eBGP neighbor with
        # no route pools doesn't discard every received route under
        # ebgp-requires-policy. Outbound is left alone (pools own it).
        if is_ipv6:
            # IPv6 address family
            commands.extend([
                "address-family ipv6 unicast",
                f"neighbor {neighbor_ip} activate",
                bgp_inbound_permit_all_neighbor_line(neighbor_ip),
                "exit-address-family",
                # `bgp default ipv4-unicast` also activated this IPv6
                # neighbor in ipv4 unicast (see
                # bgp_inbound_permit_all_afs); give that AF the same
                # inbound policy. Activation is left as is.
                "address-family ipv4 unicast",
                bgp_inbound_permit_all_neighbor_line(neighbor_ip),
                "exit-address-family",
            ])
        else:
            # IPv4 address family
            commands.extend([
                "address-family ipv4 unicast",
                f"neighbor {neighbor_ip} activate",
                bgp_inbound_permit_all_neighbor_line(neighbor_ip),
                "exit-address-family"
            ])
        
        commands.extend([
            "exit",
            "exit",
            "write"
        ])
        
        # Execute BGP configuration
        vtysh_cmd = "vtysh"
        for cmd in commands:
            vtysh_cmd += f" -c '{cmd}'"
        
        logger.info(f"[FRR] Configuring BGP neighbor in container {container_name}: {vtysh_cmd}")

        # v0.5.419 (audit stream-GG4 + GG6): timeout + output scan on
        # the legacy BGP wrapper — this function is still called from
        # run_tgen_server.py in several places, so T2/EE2/FF3 parity
        # applies here too.
        result = _exec_run_with_timeout(container, vtysh_cmd, timeout_sec=15.0)
        if result is None:
            logger.error(f"[FRR] BGP neighbor configure in {container_name} exceeded 15s timeout (GG6)")
            return False
        output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
        if result.exit_code != 0:
            logger.error(f"[FRR] BGP neighbor configuration failed in container {container_name}: {output_str}")
            return False
        if _vtysh_output_has_error(output_str):
            logger.error(f"[FRR] BGP neighbor configure output for {container_name} contained error markers despite rc=0 (GG4): {output_str}")
            return False
        logger.info(f"[FRR] Successfully configured BGP neighbor in container {container_name}")
        return True
        
    except Exception as e:
        logger.error(f"[FRR] Failed to configure BGP neighbor for device {device_id}: {e}")
        return False

def _bgp_vtysh_scope(device_id: str) -> str:
    """Return the `vrf <name>` clause to inject into `show bgp` queries
    so we hit the device's per-device VRF instance (where the
    Established session actually lives) instead of the empty default
    VRF. Falls back to `vrf all` so single-device legacy deployments —
    which use the default VRF — keep working unchanged.
    """
    try:
        vrf_name = frr_manager.vrf_name_for_device(device_id)
        if vrf_name:
            return f"vrf {vrf_name}"
    except Exception:
        pass
    return "vrf all"


def get_bgp_status(device_id: str, device_name: str = None) -> Dict:
    """Get BGP status from FRR container.

    Scoped to the device's VRF so multi-device deployments report the
    session that's actually carrying traffic, not the phantom
    default-VRF bgpd instance the netgen-frr image creates at startup
    (which has no neighbors and is never Established).
    """
    try:
        # v0.5.419 (audit stream-GG8): reconnect docker client.
        frr_manager._ensure_client()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)

        # Get BGP summary, scoped to the device's VRF.
        scope = _bgp_vtysh_scope(device_id)
        # v0.5.419 (audit stream-GG4 + GG6): timeout + output scan.
        result = _exec_run_with_timeout(container, f"vtysh -c 'show bgp {scope} summary'", timeout_sec=10.0)
        if result is None:
            return {"status": "error", "error": "vtysh show bgp summary exceeded 10s timeout (v0.5.419 GG6)", "container_name": container_name}

        if result.exit_code == 0:
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            if _vtysh_output_has_error(output_str):
                return {"status": "error", "error": f"vtysh output contained error markers (v0.5.419 GG4): {output_str}", "container_name": container_name}
            return {
                "status": "success",
                "output": output_str,
                "container_name": container_name
            }
        else:
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            return {
                "status": "error",
                "output": output_str,
                "container_name": container_name
            }
        
    except Exception as e:
        logger.error(f"[FRR] Failed to get BGP status for device {device_id}: {e}")
        return {
            "status": "error",
            "output": str(e),
            "container_name": "unknown"
        }

def _flatten_bgp_neighbors_json(payload: Dict) -> Dict[str, Dict]:
    """Return {peer_ip: neighbor_obj} from `show bgp ... neighbors json`,
    which is keyed by peer at top level for one VRF and wrapped as
    {vrf_name: {peer_ip: {...}, "vrfName": ..., "vrfId": ...}} for
    `vrf all`. Non-peer keys (vrfName / vrfId) are skipped."""
    def _is_peer(obj) -> bool:
        return isinstance(obj, dict) and (
            "addressFamilyInfo" in obj or "bgpState" in obj
        )

    out: Dict[str, Dict] = {}
    if not isinstance(payload, dict):
        return out
    for key, val in payload.items():
        if _is_peer(val):
            out[key] = val
        elif isinstance(val, dict):
            for k2, v2 in val.items():
                if _is_peer(v2):
                    out[k2] = v2
    return out


def bgp_peer_prefix_info(peer: Dict) -> Dict[str, Any]:
    """v0.5.428: per-neighbor prefix counts + ebgp-requires-policy
    state for /api/bgp/status, from one peer entry of
    get_bgp_status_json()["peers"].

    Returns:
      prefixes_received   int accepted prefixes (pfxRcd /
                          acceptedPrefixCounter); None unless Established
      prefixes_sent       int advertised prefixes (pfxSnt /
                          sentPrefixCounter); None unless Established
      policy_blocked      True when FRR discards inbound UPDATEs for lack
                          of an inbound policy ("(Policy)" in PfxRcd)
      policy_blocked_out  True when FRR withholds outbound UPDATEs for
                          lack of an outbound policy ("(Policy)" in
                          PfxSnt; expected for an eBGP neighbor with no
                          route pools attached)

    When the summary says `peerState: "Policy"` but the direction
    wasn't resolved: if prefixes are being accepted (FRR only counts
    accepted prefixes, so an inbound policy exists) only the outbound
    side is flagged; otherwise both flags are True rather than
    claiming a clean session.
    """
    info: Dict[str, Any] = {
        "prefixes_received": None,
        "prefixes_sent": None,
        "policy_blocked": False,
        "policy_blocked_out": False,
    }
    if not isinstance(peer, dict) or str(peer.get("state") or "") != "Established":
        return info

    def _as_int(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip())
        return None

    def _is_policy_marker(v) -> bool:
        return isinstance(v, str) and "policy" in v.lower()

    rcd = peer.get("pfxRcd", peer.get("acceptedPrefixCounter"))
    snt = peer.get("pfxSnt", peer.get("sentPrefixCounter"))
    in_blocked = bool(peer.get("inboundEbgpRequiresPolicy")) or _is_policy_marker(rcd)
    out_blocked = bool(peer.get("outboundEbgpRequiresPolicy")) or _is_policy_marker(snt)
    if (
        str(peer.get("peerState") or "").strip().lower() == "policy"
        and not peer.get("policyDirectionKnown")
        and not (in_blocked or out_blocked)
    ):
        _accepted = _as_int(rcd)
        if _accepted is not None and _accepted > 0:
            in_blocked, out_blocked = False, True
        else:
            in_blocked = out_blocked = True

    info["prefixes_received"] = _as_int(rcd)
    info["prefixes_sent"] = _as_int(snt)
    info["policy_blocked"] = in_blocked
    info["policy_blocked_out"] = out_blocked
    return info


def get_bgp_status_json(device_id: str, device_name: str = None) -> Dict:
    """Get BGP status as structured JSON from FRR.

    v0.5.273: this replaces the text-parsing chain that has been
    rewritten six times (v0.5.264 ranking, v0.5.272 uptime shapes,
    plus everything in between). FRR's `show bgp summary json` emits
    an explicit `state` field per peer for every FSM state defined
    in RFC 4271 §8.2.2 (Idle / Connect / Active / OpenSent /
    OpenConfirm / Established) — no need to guess from field
    positions, prefix-count int() heuristics, or uptime-shape
    checks. Supported by every FRR version since ~7.0 (2019).

    Runs the query TWICE — once for `show bgp <vrf> summary json`
    (IPv4 unicast) and once for `show bgp <vrf> ipv6 summary json`
    (IPv6 unicast) — and merges the two `peers` dicts into a
    single flat structure keyed by peer IP:

        {
            "status": "success",              # or "error"
            "peers": {
                "192.168.0.1":  {"state": "Established",
                                 "remoteAs": 65000,
                                 "pfxRcd": 0,
                                 "peerUptimeMsec": 251206000,
                                 "family": "ipv4"},
                "2001:db8::1":  {"state": "Established", ...,
                                 "family": "ipv6"},
                ...
            },
            "container_name": "frr-<device>",
            "raw_v4":  {...},                  # original FRR JSON
            "raw_v6":  {...},
        }

    On any exec failure or malformed JSON, returns
    `{"status": "error", "reason": "<why>"}` — the endpoint layer
    will then fall back to text parsing for the container/version
    combo that doesn't support JSON. That fallback is what keeps
    the pre-FRR-7.x compatibility contract intact while giving
    modern deployments a robust primary path.
    """
    try:
        # v0.5.419 (audit stream-GG8): reconnect docker client.
        frr_manager._ensure_client()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)
        scope = _bgp_vtysh_scope(device_id)

        def _run(cmd: str) -> Optional[Dict]:
            """Exec a vtysh command and parse its stdout as JSON.
            Returns None on non-zero exit, timeout, error-marker in
            output, or unparseable output.

            v0.5.419 (audit stream-GG4 + GG6): timeout + output scan.
            Pre-fix bare `container.exec_run` with no timeout and no
            `%` scan — a stuck mgmtd pinned the Flask worker, and a
            `% Can't find …` on stdout parsed as "no neighbors" when
            the real answer was "query rejected".
            """
            res = _exec_run_with_timeout(container, f"vtysh -c '{cmd}'", timeout_sec=10.0)
            if res is None:
                return None
            if res.exit_code != 0:
                return None
            raw = (
                res.output.decode("utf-8", errors="replace")
                if isinstance(res.output, bytes) else str(res.output)
            )
            if not raw or not raw.strip():
                return None
            if _vtysh_output_has_error(raw):
                return None
            import json as _json
            try:
                return _json.loads(raw)
            except (ValueError, TypeError):
                return None

        v4 = _run(f"show bgp {scope} summary json") or {}
        v6 = _run(f"show bgp {scope} ipv6 summary json") or {}

        # A per-VRF query wraps its answer inside `{<vrf-name>: {...}}`
        # when scope=="vrf all". Unwrap that so callers don't need to
        # know the VRF name. Single-scope queries return the vrf
        # object at top-level already; leave those alone.
        def _unwrap_vrf(payload: Dict) -> Dict:
            if not isinstance(payload, dict):
                return {}
            # Structured payload from `vrf all` — a dict keyed by
            # VRF name, each value having `ipv4Unicast` / `ipv6Unicast`
            # sub-objects. Merge every non-default VRF's peers up.
            if any(
                isinstance(v, dict) and ("ipv4Unicast" in v or "ipv6Unicast" in v)
                for v in payload.values()
            ):
                merged: Dict[str, Any] = {}
                for _vrf, obj in payload.items():
                    if isinstance(obj, dict):
                        for k, v in obj.items():
                            # Later VRFs' peers override earlier ones
                            # on IP collision — with per-device VRFs
                            # that should never happen anyway.
                            if k in merged and isinstance(merged[k], dict) \
                                    and isinstance(v, dict):
                                merged[k].update(v)
                            else:
                                merged[k] = v
                return merged
            return payload

        v4 = _unwrap_vrf(v4)
        v6 = _unwrap_vrf(v6)

        peers: Dict[str, Dict[str, Any]] = {}

        def _collect(payload: Dict, key: str, family: str) -> None:
            afi = payload.get(key) or {}
            _peers = afi.get("peers") or {}
            for peer_ip, peer_obj in _peers.items():
                if not isinstance(peer_obj, dict):
                    continue
                entry = dict(peer_obj)
                entry["family"] = family
                peers[peer_ip] = entry

        _collect(v4, "ipv4Unicast", "ipv4")
        _collect(v6, "ipv6Unicast", "ipv6")

        # v0.5.428: summary JSON flags ebgp-requires-policy only as
        # `peerState: "Policy"`, which means inbound OR outbound policy
        # is missing (whatever the session state). Outbound is left
        # alone on purpose, so every eBGP neighbor without route pools
        # keeps reporting Policy; querying whenever Policy shows up
        # would add a third exec to nearly every status poll. Only
        # resolve the direction from `show bgp neighbors json` when
        # INBOUND blocking is actually possible: an Established peer
        # (bgp_peer_prefix_info ignores policy otherwise) that accepted
        # nothing (FRR only counts prefixes it accepted, so pfxRcd > 0
        # proves an inbound policy exists and bgp_peer_prefix_info
        # blames the outbound side). An eBGP peer whose DUT sends no
        # routes still pays the extra exec. Failure here is non-fatal;
        # bgp_peer_prefix_info() then reports both directions as
        # blocked.
        def _inbound_block_possible(p: Dict) -> bool:
            if str(p.get("peerState") or "").strip().lower() != "policy":
                return False
            if str(p.get("state") or "") != "Established":
                return False
            rcd = p.get("pfxRcd")
            return not (isinstance(rcd, int) and not isinstance(rcd, bool) and rcd > 0)

        if any(_inbound_block_possible(p) for p in peers.values()):
            nbr_payload = _run(f"show bgp {scope} neighbors json")
            if isinstance(nbr_payload, dict):
                nbrs = _flatten_bgp_neighbors_json(nbr_payload)
                for peer_ip, entry in peers.items():
                    info = nbrs.get(peer_ip)
                    if not isinstance(info, dict):
                        continue
                    afi_key = "ipv6Unicast" if entry.get("family") == "ipv6" else "ipv4Unicast"
                    af = (info.get("addressFamilyInfo") or {}).get(afi_key)
                    if not isinstance(af, dict):
                        continue
                    entry["policyDirectionKnown"] = True
                    for k in ("acceptedPrefixCounter", "sentPrefixCounter",
                              "inboundEbgpRequiresPolicy",
                              "outboundEbgpRequiresPolicy"):
                        if k in af:
                            entry[k] = af[k]

        return {
            "status": "success",
            "peers": peers,
            "container_name": container_name,
            "raw_v4": v4,
            "raw_v6": v6,
        }
    except Exception as exc:
        logger.warning(
            f"[FRR] JSON BGP status for {device_id} failed: {exc}"
        )
        return {
            "status": "error",
            "reason": str(exc),
        }


def get_bgp_neighbors(device_id: str, device_name: str = None) -> Dict:
    """Get BGP neighbors from FRR container.

    VRF-scoped — see get_bgp_status for the why.
    """
    try:
        # v0.5.419 (audit stream-GG8): reconnect docker client.
        frr_manager._ensure_client()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)

        # Get BGP neighbors, scoped to the device's VRF.
        scope = _bgp_vtysh_scope(device_id)
        # v0.5.419 (audit stream-GG4 + GG6): timeout + output scan.
        result = _exec_run_with_timeout(container, f"vtysh -c 'show bgp {scope} neighbors'", timeout_sec=10.0)
        if result is None:
            return {"status": "error", "error": "vtysh show bgp neighbors exceeded 10s timeout (v0.5.419 GG6)", "container_name": container_name}

        if result.exit_code == 0:
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            if _vtysh_output_has_error(output_str):
                return {"status": "error", "error": f"vtysh output contained error markers (v0.5.419 GG4): {output_str}", "container_name": container_name}
            return {
                "status": "success",
                "output": output_str,
                "container_name": container_name
            }
        else:
            output_str = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
            return {
                "status": "error",
                "output": output_str,
                "container_name": container_name
            }
        
    except Exception as e:
        logger.error(f"[FRR] Failed to get BGP neighbors for device {device_id}: {e}")
        return {
            "status": "error",
            "output": str(e),
            "container_name": "unknown"
        }


def get_bgp_routes(device_id: str, device_name: str = None) -> Dict:
    """Get the device's BGP RIB (IPv4 + IPv6 unicast) from its FRR
    container.

    v0.5.428: `/api/device/frr/routes/<id>` has always imported this
    name, but it was never defined, so the endpoint returned HTTP 500
    ("cannot import name 'get_bgp_routes'") on every call. Same shape
    and safety rails as get_bgp_neighbors: VRF-scoped query, 10 s
    timeout per exec, and `%`-error-marker scan so a rejected query
    is reported as an error instead of an empty table.

    Returns {"status", "container_name", "ipv4", "ipv6", "output"},
    where "output" is the two AF tables concatenated.
    """
    try:
        frr_manager._ensure_client()
        container_name = frr_manager._get_container_name(device_id, device_name)
        container = frr_manager.client.containers.get(container_name)

        scope = _bgp_vtysh_scope(device_id)
        tables: Dict[str, str] = {}
        for afi in ("ipv4", "ipv6"):
            result = _exec_run_with_timeout(
                container, f"vtysh -c 'show bgp {scope} {afi} unicast'",
                timeout_sec=10.0,
            )
            if result is None:
                return {
                    "status": "error",
                    "error": f"vtysh show bgp {afi} unicast exceeded 10s timeout",
                    "container_name": container_name,
                }
            output_str = (
                result.output.decode("utf-8", errors="replace")
                if isinstance(result.output, bytes) else str(result.output)
            )
            if result.exit_code != 0:
                return {
                    "status": "error",
                    "output": output_str,
                    "container_name": container_name,
                }
            if _vtysh_output_has_error(output_str):
                return {
                    "status": "error",
                    "error": f"vtysh output contained error markers: {output_str}",
                    "container_name": container_name,
                }
            tables[afi] = output_str

        return {
            "status": "success",
            "container_name": container_name,
            "ipv4": tables["ipv4"],
            "ipv6": tables["ipv6"],
            "output": "\n".join(t for t in (tables["ipv4"], tables["ipv6"]) if t),
        }

    except Exception as e:
        logger.error(f"[FRR] Failed to get BGP routes for device {device_id}: {e}")
        return {
            "status": "error",
            "output": str(e),
            "container_name": "unknown"
        }