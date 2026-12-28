"""
Test module for functional tests of the ceph osd ok-to-upgrade feature.

The command under test:
    ceph osd ok-to-upgrade <crush_bucket> <ceph_version> [max]

Parameters:
    crush_bucket: Valid CRUSH bucket of type osd, host, chassis, or rack.
    ceph_version: Valid short ceph version (e.g. 20.2.0-abc).
    max: (Optional) Maximum number of OSDs to select for upgrade.

The helpers at the bottom add batch safety verification for
IBMCEPH-23179 (mgr: osd ok-to-[stop|upgrade] skips PGs whose last acting
OSD is not in the set): 'osd ok-to-upgrade' builds its OSD batch with the
same DaemonServer::_check_offlines_pgs() that the hotfix fixed, so every
batch it returns is verified against a client side oracle computed from
'ceph osd dump' and 'ceph pg dump'.
"""

import re
import time
from dataclasses import dataclass
from typing import Optional, Tuple

from ceph.ceph import CommandFailed
from ceph.rados.core_workflows import RadosOrchestrator
from ceph.rados.osd_ok_to_stop_utils import OkToStopSnapshot
from utility.log import Log
from utility.utils import get_ceph_version_from_cluster

log = Log(__name__)

# Constants for retry logic
MAX_RETRY_ATTEMPTS = 3
RETRY_SLEEP_SECONDS = 10

# Fallback target version for the batch safety verification (mirrors
# DEFAULT_CEPH_VERSION of tests/rados/test_ok_to_upgrade.py)
FALLBACK_CEPH_VERSION = "20.2.1-120.el9cp"


@dataclass(frozen=True)
class OsdOkToUpgradeCommandOutput:
    """
    Immutable result of a successful 'ceph osd ok-to-upgrade' command.

    Attributes:
        ok_to_upgrade: Whether it is safe to upgrade OSDs in the bucket.
        all_osds_upgraded: Whether all OSDs in the bucket are already at target version.
        osds_in_crush_bucket: OSD IDs in the given CRUSH bucket.
        osds_ok_to_upgrade: OSD IDs that are safe to upgrade.
        osds_upgraded: OSD IDs already at the target version.
        bad_no_version: OSD IDs that could not report version (bad or no version).
    """

    ok_to_upgrade: bool
    all_osds_upgraded: bool
    osds_in_crush_bucket: list
    osds_ok_to_upgrade: list
    osds_upgraded: list
    bad_no_version: list

    def __str__(self):
        """Return a human-readable summary of the command output."""
        return (
            f"ok_to_upgrade: {self.ok_to_upgrade}\n"
            f"all_osds_upgraded: {self.all_osds_upgraded}\n"
            f"osds_in_crush_bucket: {self.osds_in_crush_bucket}\n"
            f"osds_ok_to_upgrade: {self.osds_ok_to_upgrade}\n"
            f"osds_upgraded: {self.osds_upgraded}\n"
            f"bad_no_version: {self.bad_no_version}\n"
        )

    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def __eq__(self, other):
        if not isinstance(other, OsdOkToUpgradeCommandOutput):
            return NotImplemented

        log.info("\nComparing expected and actual objects...")
        log.info(f"\nExpected:\n{self}")
        log.info(f"\nActual:\n{other}")

        # Compare simple fields first
        if self.ok_to_upgrade != other.ok_to_upgrade:
            log.warning("Mismatch: ok_to_upgrade")
            return False

        if self.all_osds_upgraded != other.all_osds_upgraded:
            log.warning("Mismatch: all_osds_upgraded")
            return False

        # Compare list fields
        list_fields = [
            "osds_in_crush_bucket",
            "osds_ok_to_upgrade",
            "osds_upgraded",
            "bad_no_version",
        ]
        for field in list_fields:
            self_val = getattr(self, field)
            other_val = getattr(other, field)
            self_val.sort()
            other_val.sort()
            if self_val != other_val:
                log.warning(
                    f"Mismatch in {field}: expected={self_val}, actual={other_val}"
                )
                return False

        # All fields matched
        return True


class OsdOkToUpgradeCommand:
    """
    Builder for 'ceph osd ok-to-upgrade' with optional max limit.

    Args:
        crush_bucket: CRUSH bucket name (e.g. rack1, host1).
        ceph_version: Target ceph version (e.g. 20.2.0-abc).
        rados_obj: RadosOrchestrator instance used to run the command.

    Example:
        output = OsdOkToUpgradeCommand("rack1", "20.2.0-abc", rados_obj).execute()
        output = OsdOkToUpgradeCommand("rack1", "20.2.0-abc", rados_obj).add_max(30).execute()

    Returns:
        OsdOkToUpgradeCommandOutput with ok_to_upgrade, all_osds_upgraded,
        osds_in_crush_bucket, osds_ok_to_upgrade, osds_upgraded, bad_no_version.
    """

    def __init__(
        self,
        crush_bucket: str,
        ceph_version: str,
        rados_obj: RadosOrchestrator,
        max: str = "",
    ):
        self.command = f"ceph osd ok-to-upgrade {crush_bucket} {ceph_version} {max}"
        self.rados_obj: RadosOrchestrator = rados_obj
        log.debug(
            "OsdOkToUpgradeCommand initialized: crush_bucket=%s, ceph_version=%s",
            crush_bucket,
            ceph_version,
        )

    def execute(self, ignore_errors: bool = False):
        """
        Run the ok-to-upgrade command and return parsed output.

        Returns:
            OsdOkToUpgradeCommandOutput with command result fields.

        Raises:
            CommandFailed: If the command fails or returns stderr.
        """
        log.info("Executing: %s", self.command)
        out, err = None, None
        last_exception = None

        for i in range(MAX_RETRY_ATTEMPTS):
            try:
                out, err = self.rados_obj.run_ceph_command(
                    cmd=self.command,
                    print_output=True,
                    client_exec=True,
                    return_err=True,
                )
                log.info("Command executed successfully. out: %s", out)
                break
            except Exception as e:
                last_exception = e
                if ignore_errors is True:
                    log.info("Ignoring the command execution errors: %s", str(e))
                    break
                log.error(
                    f"Command execution failed (attempt {i+1}/{MAX_RETRY_ATTEMPTS}): {str(e)}"
                )
                if i <= MAX_RETRY_ATTEMPTS - 1:
                    log.info(
                        f"Sleeping for {RETRY_SLEEP_SECONDS} seconds before retry..."
                    )
                    time.sleep(RETRY_SLEEP_SECONDS)

        # If all retries failed, raise the last exception
        if out is None:
            log.error("All retry attempts exhausted. Last error: %s", last_exception)
            raise CommandFailed(
                f"Command execution failed after {MAX_RETRY_ATTEMPTS} attempts. Last error: {last_exception}"
            )

        if ignore_errors is False and err and len(err) > 0:
            log.error("ok-to-upgrade command failed. err: %s", err)
            raise CommandFailed(f"Command execution failed. err: {err}")

        result = OsdOkToUpgradeCommandOutput(
            ok_to_upgrade=out["ok_to_upgrade"],
            all_osds_upgraded=out["all_osds_upgraded"],
            osds_in_crush_bucket=out["osds_in_crush_bucket"],
            osds_upgraded=out["osds_upgraded"],
            osds_ok_to_upgrade=out["osds_ok_to_upgrade"],
            bad_no_version=out["bad_no_version"],
        )
        log.info(
            "ok-to-upgrade succeeded: ok_to_upgrade=%s, all_osds_upgraded=%s, osds_ok_to_upgrade=%s",
            result.ok_to_upgrade,
            result.all_osds_upgraded,
            result.osds_ok_to_upgrade,
        )
        return result


def execute_negative_scenario(
    command: OsdOkToUpgradeCommand, expected_err_substring: str
) -> None:
    """
    Run a command that is expected to fail and verify the error message.

    Args:
        command: The OsdOkToUpgradeCommand to run (expected to raise CommandFailed).
        expected_err_substring: String that must appear in the raised error message.

    Raises:
        Exception: If the command succeeds, or if the error does not contain
            expected_err_substring, or if an unexpected exception type is raised.
    """
    log.info(
        "Running negative scenario: command=%s, expected_err_substring=%s",
        command.command,
        expected_err_substring,
    )
    try:
        _ = command.execute()
        log.error("Command should have failed but succeeded")
        assert False, "Command should have failed"
    except CommandFailed as e:
        if expected_err_substring in str(e):
            log.info("Expected error received: %s", str(e))
        else:
            log.error(
                "Unexpected error message: %s (expected substring: %s)",
                e,
                expected_err_substring,
            )
            raise Exception(e) from e
    except Exception as e:
        log.error("Unexpected exception in negative scenario: %s", e)
        raise Exception(e) from e


def discover_crush_buckets(
    rados_obj: RadosOrchestrator, bucket_types=("host", "rack", "chassis")
) -> dict:
    """Map crush bucket names of the given types to their OSD ids.

    Used by the ok-to-upgrade batch safety verification (IBMCEPH-23179) to
    enumerate every bucket whose OSD batch has to be checked against the
    pg dump oracle.

    Args:
        rados_obj: RadosOrchestrator instance
        bucket_types: crush bucket types to enumerate

    Returns:
        Dict of {bucket_name: sorted OSD ids} for every bucket of the given
        types that hosts at least one OSD
    """
    tree = rados_obj.run_ceph_command(cmd="ceph osd tree")
    nodes_by_id = {node["id"]: node for node in tree.get("nodes", [])}

    def _collect_osds(node_id) -> set:
        node = nodes_by_id.get(node_id)
        if node is None:
            return set()
        if node.get("type") == "osd":
            return {int(node["id"])}
        osds = set()
        for child in node.get("children") or []:
            osds |= _collect_osds(child)
        return osds

    buckets = {}
    for node in tree.get("nodes", []):
        if node.get("type") in bucket_types:
            osds = _collect_osds(node["id"])
            if osds:
                buckets[str(node["name"])] = sorted(osds)
    log.debug("Discovered crush buckets: %s", buckets)
    return buckets


def derive_distinct_ceph_version(rados_obj: RadosOrchestrator) -> str:
    """Return a well-formed ceph version that differs from the running one.

    'ceph osd ok-to-upgrade' treats OSDs already at the target version as
    upgraded and excludes them from the batch. The batch safety verification
    therefore needs a target version no running OSD reports. The running
    version's patch level is bumped so the result is always distinct yet
    well-formed (e.g. '20.2.1-405.8.el9cp' -> '20.2.2-0.el9cp').

    Args:
        rados_obj: RadosOrchestrator instance (needs .client)

    Returns:
        Short ceph version string distinct from the running version
    """
    version = get_ceph_version_from_cluster(rados_obj.client)
    if version:
        match = re.match(r"(\d+)\.(\d+)\.(\d+)-(\d+)", str(version))
        if match:
            derived = (
                f"{match.group(1)}.{match.group(2)}.{int(match.group(3)) + 1}"
                f"-0.el9cp"
            )
            if derived != version:
                log.info("Derived distinct upgrade target version: %s", derived)
                return derived
    log.warning(
        "Unable to derive a distinct version from %r; falling back to %s",
        version,
        FALLBACK_CEPH_VERSION,
    )
    return FALLBACK_CEPH_VERSION


def _assert_batch_safety(
    result: OsdOkToUpgradeCommandOutput, snapshot: OkToStopSnapshot
) -> None:
    """Assert that an ok-to-upgrade batch never leaves a PG below min_size."""
    batch = result.osds_ok_to_upgrade
    assert result.all_osds_upgraded is False, (
        "Every OSD in the bucket already reports the target version, so the "
        "batch safety verification is vacuous. Use a target version that "
        f"differs from the running one.\n{result}"
    )
    assert (
        result.ok_to_upgrade is True and batch
    ), f"ok-to-upgrade reported no upgradable OSDs for the bucket.\n{result}"
    assert set(batch) <= set(result.osds_in_crush_bucket), (
        f"The batch {batch} contains OSDs outside the crush bucket "
        f"{result.osds_in_crush_bucket}.\n{result}"
    )
    assert not (
        set(batch) & set(result.osds_upgraded)
    ), f"The batch {batch} contains OSDs that are already upgraded.\n{result}"
    _, expected_bad = snapshot.evaluate(batch)
    assert not expected_bad, (
        f"The ok-to-upgrade batch {batch} would leave the PGs "
        f"{sorted(expected_bad)} below min_size - regression of "
        f"IBMCEPH-23179 (the batch maximizer skips PGs whose last acting "
        f"OSD is not in the checked set).\n{result}"
    )


def verify_ok_to_upgrade_batch_safety(
    rados_obj: RadosOrchestrator,
    crush_bucket: str,
    target_version: str,
    snapshot: Optional[OkToStopSnapshot] = None,
) -> Tuple[OsdOkToUpgradeCommandOutput, OkToStopSnapshot]:
    """Run ok-to-upgrade for a bucket and verify the returned batch's safety.

    Regression coverage for IBMCEPH-23179: 'osd ok-to-upgrade' builds its
    OSD batch (_maximize_ok_to_upgrade_set) with _check_offlines_pgs().
    Pre-fix, a PG whose *last* acting OSD was outside the candidate set was
    silently skipped, so the batch could include an OSD combination that
    leaves PGs below min_size. Post-fix every returned batch must be safe
    per the pg dump based oracle.

    Args:
        rados_obj:      RadosOrchestrator instance
        crush_bucket:   bucket to run ok-to-upgrade for
        target_version: upgrade target version (must differ from the running
                        version so that no OSD counts as already upgraded)
        snapshot:       reusable oracle snapshot; rebuilt automatically when
                        the first comparison fails (the PG map may drift)

    Returns:
        Tuple of the verified OsdOkToUpgradeCommandOutput and the snapshot
        used, so callers can reuse a refreshed snapshot for subsequent
        verifications.
    """
    snap = snapshot if snapshot is not None else OkToStopSnapshot.build(rados_obj)
    result = OsdOkToUpgradeCommand(
        crush_bucket=crush_bucket, ceph_version=target_version, rados_obj=rados_obj
    ).execute(ignore_errors=True)
    log.info("ok-to-upgrade batch for %s: %s", crush_bucket, result.osds_ok_to_upgrade)
    try:
        _assert_batch_safety(result, snap)
    except AssertionError:
        log.warning(
            "Batch safety mismatch - refreshing the PG dump and retrying the "
            "verification once before failing"
        )
        snap = OkToStopSnapshot.build(rados_obj)
        result = OsdOkToUpgradeCommand(
            crush_bucket=crush_bucket,
            ceph_version=target_version,
            rados_obj=rados_obj,
        ).execute(ignore_errors=True)
        _assert_batch_safety(result, snap)
    return result, snap
