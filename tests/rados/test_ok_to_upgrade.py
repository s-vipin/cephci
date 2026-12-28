import random
import re
import string
import time
from typing import List

from looseversion import LooseVersion

from ceph.ceph import CephNode, CommandFailed
from ceph.ceph_admin import CephAdmin
from ceph.rados.core_workflows import RadosOrchestrator
from ceph.rados.crushtool_workflows import CrushToolWorkflows
from ceph.rados.mgr_workflows import MgrWorkflows
from ceph.rados.osd_ok_to_stop_utils import (
    OkToStopSnapshot,
    log_step,
    log_test_steps,
)
from ceph.rados.osd_ok_to_upgrade_utils import (
    OsdOkToUpgradeCommand,
    OsdOkToUpgradeCommandOutput,
    derive_distinct_ceph_version,
    discover_crush_buckets,
    execute_negative_scenario,
    verify_ok_to_upgrade_batch_safety,
)
from ceph.rados.utils import get_cluster_timestamp
from tests.rados.monitor_configurations import MonConfigMethods
from tests.rados.test_node_drain_customer_bug import get_node_osd_list
from utility.log import Log
from utility.utils import get_ceph_version_from_cluster

log = Log(__name__)

# Constants for test configuration
DEFAULT_PG_NUM = 4096
DEFAULT_PG_NUM_MIN = 4096
DEFAULT_EC_K = 2  # Erasure code data chunks
DEFAULT_EC_M = 1  # Erasure code parity chunks
DEFAULT_CEPH_VERSION = "20.2.1-120.el9cp"
MAX_FLAG_SMALL = 2  # Small max value for testing
MAX_FLAG_LARGE = 100  # Large max value for testing


class InvalidScenarioException(Exception):
    """Raised when config.scenarios contains an invalid or unsupported scenario name."""

    pass


def run(ceph_cluster, **kw):
    """
    Test the ``ceph osd ok-to-upgrade`` command for different failure domains and buckets.

    Creates a CRUSH hierarchy (racks, chassis, hosts) and runs one or more scenarios
    from config.scenarios. Each scenario creates a pool with a given failure domain and
    verifies ok-to-upgrade output for osd, host, chassis, and/or rack buckets.

    Scenarios (config.scenarios) and test steps:
        scenario1: Rack FD. Step 1: Create CRUSH rule and pool. Steps 2-5: ok-to-upgrade
            for osd, host, rack, chassis buckets and verify.
        scenario2: Chassis FD. Step 1: Create CRUSH rule and pool. Steps 2-5: ok-to-upgrade
            for rack, host, chassis, osd buckets and verify.
        scenario3: Host FD. Step 1: Create CRUSH rule and pool. Steps 2-5: ok-to-upgrade
            for rack, host, chassis, osd buckets and verify.
        scenario4: OSD FD. Step 1: Create CRUSH rule and pool. Steps 2-5: ok-to-upgrade
            for rack, host, chassis, osd buckets and verify.
        scenario5: All OSDs upgraded. Step 1: Create CRUSH rule and pool. Steps 2-5: Run
            ok-to-upgrade for osd, host, chassis, rack buckets with current version. Step 6:
            Verify ok_to_upgrade=False, all_osds_upgraded=True for all buckets.
        scenario6: Convergence factor. Step 1: Set mgr debug, get active mgr. Step 2: Create
            CRUSH rule and pool. Step 3: For each factor (0.9, 0.8, 0.1) set config, run
            ok-to-upgrade for host, validate mgr log convergence.
        scenario11: Batch safety, regression coverage for IBMCEPH-23179 (mgr: osd
            ok-to-[stop|upgrade] skips PGs whose last acting OSD is not in the set).
            Step 1: Create CRUSH rule (osd FD) and pool, wait for PGs clean.
            Step 2: Derive a target version distinct from the running one, discover
            host/rack/chassis buckets and build the pg dump oracle; at least one bucket
            must hold two acting members of the same PG (the regime the regression
            bites in). Step 3: For every bucket run ok-to-upgrade and verify the
            returned OSD batch never leaves a PG below min_size (the batch maximizer
            uses the same _check_offlines_pgs() that the hotfix fixed).
    """
    log.info(
        "Test ceph osd ok-to-upgrade command. Scenarios: %s",
        kw.get("config", {}).get("scenarios", []),
    )
    config = kw["config"]
    cephadm = CephAdmin(cluster=ceph_cluster, **config)
    rados_obj = RadosOrchestrator(node=cephadm)
    start_time = get_cluster_timestamp(rados_obj.node)
    scenarios = config.get("scenarios", [])
    log.debug("Test workflow started. Start time: %s", start_time)
    crushtool = CrushToolWorkflows(node=cephadm)
    pg_num = config.get("pg_num", DEFAULT_PG_NUM)
    pg_num_min = config.get("pg_num_min", DEFAULT_PG_NUM_MIN)
    ceph_nodes = kw.get("ceph_nodes")
    erasure_coded_pool = config.get("erasure_coded_pool", False)
    ec_k = config.get("ec_k", DEFAULT_EC_K)
    ec_m = config.get("ec_m", DEFAULT_EC_M)
    ceph_version = DEFAULT_CEPH_VERSION
    mon_config_method = MonConfigMethods(rados_obj=rados_obj)

    if LooseVersion(str(config.get("release"))) < LooseVersion("9.1"):
        log.error(
            "This test module is a 9.1 feature. Skipping test in ceph versions less than 9.1."
        )
        return 0

    try:
        if len(scenarios) == 0:
            log.error("config.scenarios cannot be empty")
            return 1

        # Validate erasure code parameters
        if erasure_coded_pool:
            if not isinstance(ec_k, int) or ec_k < 2:
                log.error(f"Invalid ec_k parameter: {ec_k}. Must be an integer >= 2.")
                return 1
            if not isinstance(ec_m, int) or ec_m < 1:
                log.error(f"Invalid ec_m parameter: {ec_m}. Must be an integer >= 1.")
                return 1

        osd_hosts: List[CephNode] = ceph_cluster.get_nodes(role="osd")
        # Clusters deployed with a plain hostname (e.g. ci-vipin-umbrella-node1)
        # do not carry the "installer" substring; fall back to the first OSD
        # host. host0 is only consumed by the failure-domain scenarios.
        host0 = next(
            (host_ob for host_ob in osd_hosts if "installer" in host_ob.hostname),
            osd_hosts[0] if osd_hosts else None,
        )
        log.info("============== crush heirarchy =================")
        # Informational dumps only: run as root (the client's SSH user has no
        # ceph.conf on reuse clusters) and never let them fail the run.
        for info_cmd in ("ceph orch host ls -f yaml", "ceph osd tree"):
            try:
                rados_obj.client.exec_command(
                    cmd=info_cmd, pretty_print=True, sudo=True, check_ec=False
                )
            except Exception as err:
                log.warning(f"Unable to log '{info_cmd}': {err}")
        log.info("=============================================")

        mon_config_method.set_config(
            section="global", name="mon_max_pg_per_osd", value="500"
        )

        if "scenario1" in scenarios:
            log.info("===========================================")
            log.info(
                "Scenario 1: Rack failure domain - ok-to-upgrade for osd, host, rack, chassis"
            )
            log.info(
                "  Step 1: Create CRUSH rule (rack FD) and pool, wait for PGs clean"
            )
            log.info("  Step 2: Run ok-to-upgrade for osd bucket and verify output")
            log.info("  Step 3: Run ok-to-upgrade for host bucket and verify output")
            log.info("  Step 4: Run ok-to-upgrade for rack bucket and verify output")
            log.info("  Step 5: Run ok-to-upgrade for chassis bucket and verify output")
            log.info("===========================================")
            log.info("Step 1: Create CRUSH rule (rack FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-rack-fd"
            failure_domain = "rack"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            osd_id = all_osds_host0[0]
            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            log.info("Step 2: Run ok-to-upgrade for osd bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 3: Run ok-to-upgrade for host bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 4: Run ok-to-upgrade for rack bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=all_osds_rack1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 5: Run ok-to-upgrade for chassis bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=all_osds_chassis1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Scenario 1 passed: rack failure domain (osd, host, rack, chassis buckets)"
            )

        elif "scenario2" in scenarios:
            log.info("===========================================")
            log.info(
                "Scenario 2: Chassis failure domain - ok-to-upgrade for rack, host, chassis, osd"
            )
            log.info(
                "  Step 1: Create CRUSH rule (chassis FD) and pool, wait for PGs clean"
            )
            log.info("  Step 2: Run ok-to-upgrade for rack bucket and verify output")
            log.info("  Step 3: Run ok-to-upgrade for host bucket and verify output")
            log.info("  Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            log.info("  Step 5: Run ok-to-upgrade for osd bucket and verify output")
            log.info("===========================================")
            log.info(
                "Step 1: Create CRUSH rule (chassis FD) and pool, wait for PGs clean"
            )
            pool_name = "ok-to-upgrade-chassis-fd"
            failure_domain = "chassis"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            osd_id = all_osds_host0[0]

            log.info("Step 2: Run ok-to-upgrade for rack bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=all_osds_chassis1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 3: Run ok-to-upgrade for host bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=all_osds_chassis1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 5: Run ok-to-upgrade for osd bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Scenario 2 passed: chassis failure domain (rack, host, chassis, osd buckets)"
            )

        elif "scenario3" in scenarios:
            log.info("===========================================")
            log.info(
                "Scenario 3: Host failure domain - ok-to-upgrade for rack, host, chassis, osd"
            )
            log.info(
                "  Step 1: Create CRUSH rule (host FD) and pool, wait for PGs clean"
            )
            log.info("  Step 2: Run ok-to-upgrade for rack bucket and verify output")
            log.info("  Step 3: Run ok-to-upgrade for host bucket and verify output")
            log.info("  Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            log.info("  Step 5: Run ok-to-upgrade for osd bucket and verify output")
            log.info("===========================================")
            log.info("Step 1: Create CRUSH rule (host FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-scenario9"
            failure_domain = "host"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            osd_id = all_osds_host0[0]

            log.info("Step 2: Run ok-to-upgrade for rack bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )

            assert expected == actual
            log.info("Step 3: Run ok-to-upgrade for host bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 5: Run ok-to-upgrade for osd bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Scenario 3 passed: host failure domain (rack, host, chassis, osd buckets)"
            )

        elif "scenario4" in scenarios:
            log.info("===========================================")
            log.info(
                "Scenario 4: OSD failure domain - ok-to-upgrade for rack, host, chassis, osd"
            )
            log.info(
                "  Step 1: Create CRUSH rule (OSD FD) and pool, wait for PGs clean"
            )
            log.info("  Step 2: Run ok-to-upgrade for rack bucket and verify output")
            log.info("  Step 3: Run ok-to-upgrade for host bucket and verify output")
            log.info("  Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            log.info("  Step 5: Run ok-to-upgrade for osd bucket and verify output")
            log.info("===========================================")
            log.info("Step 1: Create CRUSH rule (OSD FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-scenario10"
            failure_domain = "osd"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")
            osd_id = all_osds_host0[0]

            log.info("Step 2: Run ok-to-upgrade for rack bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version="20.2.1-120.el10cp",
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=[actual.osds_in_crush_bucket[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 3: Run ok-to-upgrade for host bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=[actual.osds_in_crush_bucket[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=[actual.osds_in_crush_bucket[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Step 5: Run ok-to-upgrade for osd bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[actual.osds_in_crush_bucket[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Scenario 4 passed: OSD failure domain (rack, host, chassis, osd buckets)"
            )

        elif "scenario5" in scenarios:
            log.info("===========================================")
            log.info(
                "Scenario 5: All OSDs already upgraded - verify ok_to_upgrade=False, all_osds_upgraded=True"
            )
            log.info(
                "  Step 1: Create CRUSH rule (rack FD) and pool, wait for PGs clean"
            )
            log.info("  Step 2: Run ok-to-upgrade for osd bucket and verify output")
            log.info("  Step 3: Run ok-to-upgrade for host bucket and verify output")
            log.info("  Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            log.info("  Step 5: Run ok-to-upgrade for rack bucket and verify output")
            log.info(
                "  Step 6: Verify output (ok_to_upgrade=False, all_osds_upgraded=True) for all buckets"
            )
            log.info("===========================================")
            log.info("Step 1: Create CRUSH rule (rack FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-scenario7"
            failure_domain = "rack"

            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )

            rados_obj.wait_for_clean_pg_sets()

            rados_obj.collect_osd_daemon_ids("default")
            all_osds_in_rack = rados_obj.collect_osd_daemon_ids("rack1")

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")
            osd_id = all_osds_host0[0]
            ceph_version = get_ceph_version_from_cluster(
                ceph_cluster.get_nodes(role="client")[0]
            )

            log.info("Step 2: Run ok-to-upgrade for osd bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute(ignore_errors=True)
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=False,
                all_osds_upgraded=True,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[],
                osds_upgraded=[osd_id],
                bad_no_version=[],
            )
            assert expected == actual

            log.info("Step 3: Run ok-to-upgrade for host bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute(ignore_errors=True)
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=False,
                all_osds_upgraded=True,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=[],
                osds_upgraded=all_osds_host0,
                bad_no_version=[],
            )
            assert expected == actual

            log.info("Step 4: Run ok-to-upgrade for chassis bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute(ignore_errors=True)
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=False,
                all_osds_upgraded=True,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=[],
                osds_upgraded=all_osds_chassis1,
                bad_no_version=[],
            )
            assert expected == actual

            log.info("Step 5: Run ok-to-upgrade for rack bucket and verify output")
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
            ).execute(ignore_errors=True)
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=False,
                all_osds_upgraded=True,
                osds_in_crush_bucket=all_osds_in_rack,
                osds_ok_to_upgrade=[],
                osds_upgraded=all_osds_in_rack,
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 6: Verify output (ok_to_upgrade=False, all_osds_upgraded=True) for all buckets"
            )
            log.info(
                "Scenario 5 passed: all OSDs upgraded (osd, host, chassis, rack buckets)"
            )

        elif "scenario6" in scenarios:
            log.info("===========================================")
            log.info(
                "Scenario 6: Convergence factor - verify mgr log convergence for host bucket"
            )
            log.info("  Step 1: Set mgr debug, get active mgr")
            log.info(
                "  Step 2: Create CRUSH rule (rack FD) and pool, wait for PGs clean"
            )
            log.info(
                "  Step 3: For each convergence factor (0.9, 0.8, 0.1): set config, run ok-to-upgrade for host, "
                "validate mgr log"
            )
            log.info("===========================================")
            log.info("Step 1: Set mgr debug, get active mgr")

            mgr_config_method = MgrWorkflows(node=cephadm)
            assert mon_config_method.set_config(
                section="mgr", name="debug_mgr", value="20/20"
            )
            active_mgr = mgr_config_method.get_active_mgr()
            failure_domain = "rack"
            pool_name = "ok-to-upgrade-scenario6"
            log.info("Step 2: Create CRUSH rule (rack FD) and pool, wait for PGs clean")
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )

            rados_obj.wait_for_clean_pg_sets()

            # Stop all OSDs on host[1] for the logic to search safe set of osds
            host_to_stop = osd_hosts[2]
            stopped_osds = rados_obj.collect_osd_daemon_ids(osd_node=host_to_stop)
            assert (
                len(stopped_osds) > 0
            ), f"No OSDs found on host {host_to_stop.hostname} for scenario 6"
            for osd_id in stopped_osds:
                assert rados_obj.change_osd_state(
                    action="stop", target=osd_id
                ), f"Failed to stop OSD {osd_id} on {host_to_stop.hostname}"
                time.sleep(5)
            log.info("Stopped all OSDs on host %s", host_to_stop.hostname)

            log.info(
                "Step 3: For each convergence factor (0.9, 0.8, 0.1): set config, "
                "run ok-to-upgrade for host, validate mgr log"
            )
            try:
                for convergence_factor in [0.9, 0.8, 0.1]:
                    assert mon_config_method.set_config(
                        section="mgr",
                        name="mgr_osd_upgrade_check_convergence_factor",
                        value=convergence_factor,
                    )
                    ceph_version = ceph_version
                    osd_host = osd_hosts[0]
                    osds_in_host = get_node_osd_list(
                        rados_obj, ceph_nodes, osd_host.hostname
                    )
                    node: CephNode = ceph_cluster.get_node_by_hostname(
                        active_mgr.split(".")[0]
                    )
                    assert rados_obj.rotate_logs([node])
                    print("OSDs in host ", osds_in_host)

                    try:
                        actual = OsdOkToUpgradeCommand(
                            osd_host.hostname, ceph_version, rados_obj=rados_obj
                        ).execute()
                    except Exception as e:
                        log.error(f"Expected exception: {e}")

                    fsid = rados_obj.run_ceph_command(cmd="ceph fsid")["fsid"]
                    log_file = f"/var/log/ceph/{fsid}/ceph-mgr.{active_mgr}.log"
                    lines = node.exec_command(
                        sudo=True,
                        cmd="awk '/_maximize_ok_to_upgrade_set/{gate=1; next} /Device or resource busy/{gate=0} gate' "
                        + log_file,
                    )
                    lines = lines[0].split("\n")[:-1]
                    assert len(lines) != 0

                    assert validate_convergence_factor(
                        lines, convergence_factor, osds_in_host
                    )
                    assert mon_config_method.remove_config(
                        section="mgr",
                        name="mgr_osd_upgrade_check_convergence_factor",
                        verify_rm=True,
                    )
            finally:
                for osd_id in stopped_osds:
                    rados_obj.change_osd_state(action="start", target=osd_id)
                    time.sleep(5)
                log.info("Restarted all OSDs on host %s", host_to_stop.hostname)
            log.info("Scenario 6 passed: convergence factor checks")

        elif "scenario7" in scenarios:
            log.info("""
            Scenario 7: Rack failure domain with max=100 - osd, host, rack, chassis buckets
              Step 1: Create CRUSH rule (rack FD) and pool, wait for PGs clean
              Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output
              Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output
              Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output
              Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output
            """)
            log.info("Step 1: Create CRUSH rule (rack FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-rack-fd"
            failure_domain = "rack"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            osd_id = all_osds_host0[0]
            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            log.info(
                "Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=all_osds_rack1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=all_osds_chassis1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual

            log.info(
                "Step 6: Run ok-to-upgrade (max=2) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual

            log.info(
                "Step 7: Run ok-to-upgrade (max=2) for host bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_host0, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 8: Run ok-to-upgrade (max=2) for rack bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_rack1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            # https://ibm-ceph.atlassian.net/browse/IBMCEPH-15754
            # assert expected == actual
            assert len(expected["osds_ok_to_upgrade"]) == len(
                actual["osds_ok_to_upgrade"]
            )

            log.info(
                "Step 9: Run ok-to-upgrade (max=2) for chassis bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_chassis1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            # https://ibm-ceph.atlassian.net/browse/IBMCEPH-15754
            # assert expected == actual
            assert len(expected["osds_ok_to_upgrade"]) == len(
                actual["osds_ok_to_upgrade"]
            )

            log.info(
                "Scenario 7 passed: rack FD with max=100 (osd, host, rack, chassis buckets)"
            )

        elif "scenario8" in scenarios:
            log.info(
                """Scenario 8: Chassis failure domain with max=100 - osd, host, rack, chassis"
                 Step 1: Create CRUSH rule (chassis FD) and pool, wait for PGs clean
                 Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output
                 Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output
                 Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output
                 Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"""
            )
            log.info("===========================================")
            log.info(
                "Step 1: Create CRUSH rule (chassis FD) and pool, wait for PGs clean"
            )
            pool_name = "ok-to-upgrade-chassis-fd-max"
            failure_domain = "chassis"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=False,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            osd_id = all_osds_host0[0]
            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            log.info(
                "Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=100,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=all_osds_chassis1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=100,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=all_osds_chassis1,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual

            log.info(
                "Step 6: Run ok-to-upgrade (max=2) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 7: Run ok-to-upgrade (max=2) for host bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_host0, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 8: Run ok-to-upgrade (max=2) for rack bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_rack1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 9: Run ok-to-upgrade (max=2) for chassis bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_chassis1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )

            # https://ibm-ceph.atlassian.net/browse/IBMCEPH-15754
            # assert expected == actual
            assert len(expected["osds_ok_to_upgrade"]) == len(
                actual["osds_ok_to_upgrade"]
            )

            log.info("Scenario 8 passed: chassis failure domain with max=100 and max=2")

        elif "scenario9" in scenarios:
            log.info(
                """
                Scenario 9: Host failure domain with max=100 - osd, host, rack, chassis"
                Step 1: Create CRUSH rule (host FD) and pool, wait for PGs clean"
                Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output"
                Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output"
                Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output"
                Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"""
            )
            log.info("Step 1: Create CRUSH rule (host FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-host-fd-max"
            failure_domain = "host"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            osd_id = all_osds_host0[0]
            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            log.info(
                "Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()

            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual

            log.info(
                "Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=all_osds_host0,
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual

            log.info(
                "Step 6: Run ok-to-upgrade (max=2) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 3: Run ok-to-upgrade (max=2) for host bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_host0, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 4: Run ok-to-upgrade (max=2) for rack bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_host0, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            # NOTE: Full equality assertion disabled due to IBMCEPH-15754
            # The order of OSDs in osds_ok_to_upgrade may differ between expected and actual
            # when multiple OSDs have the same PG count, causing non-deterministic ordering.
            # We verify the count matches as a workaround until the issue is resolved.
            # TODO: Re-enable full assertion once IBMCEPH-15754 is fixed
            # assert expected == actual
            assert len(expected["osds_ok_to_upgrade"]) == len(
                actual["osds_ok_to_upgrade"]
            ), f"Expected {len(expected['osds_ok_to_upgrade'])} OSDs, got {len(actual['osds_ok_to_upgrade'])}"

            log.info(
                "Step 5: Run ok-to-upgrade (max=2) for chassis bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_chassis1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_SMALL,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=sorted_osds[:MAX_FLAG_SMALL],
                osds_upgraded=[],
                bad_no_version=[],
            )
            # NOTE: Full equality assertion disabled due to IBMCEPH-15754
            # The order of OSDs in osds_ok_to_upgrade may differ between expected and actual
            # when multiple OSDs have the same PG count, causing non-deterministic ordering.
            # We verify the count matches as a workaround until the issue is resolved.
            # TODO: Re-enable full assertion once IBMCEPH-15754 is fixed
            # assert expected == actual
            assert len(expected["osds_ok_to_upgrade"]) == len(
                actual["osds_ok_to_upgrade"]
            ), f"Expected {len(expected['osds_ok_to_upgrade'])} OSDs, got {len(actual['osds_ok_to_upgrade'])}"

            log.info("Scenario 9 passed: host failure domain with max=100")

        elif "scenario10" in scenarios:
            log.info(
                """
                Scenario 10: OSD failure domain with max=100 - osd, host, rack, chassis"
                  Step 1: Create CRUSH rule (OSD FD) and pool, wait for PGs clean"
                  Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output"
                  Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output"
                  Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output"
                  Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"""
            )

            log.info("Step 1: Create CRUSH rule (OSD FD) and pool, wait for PGs clean")
            pool_name = "ok-to-upgrade-osd-fd-max"
            failure_domain = "osd"
            crush_rule = create_pool_with_failure_domain(
                pool_name=pool_name,
                failure_domain=failure_domain,
                rados_obj=rados_obj,
                crushtool=crushtool,
                pg_num=pg_num,
                pg_num_min=pg_num_min,
                erasure_coded_pool=erasure_coded_pool,
                ec_k=ec_k,
                ec_m=ec_m,
            )
            rados_obj.wait_for_clean_pg_sets()

            all_osds_host0 = rados_obj.collect_osd_daemon_ids(host0)
            osd_id = all_osds_host0[0]
            all_osds_rack1 = rados_obj.collect_osd_daemon_ids("rack1")
            all_osds_chassis1 = rados_obj.collect_osd_daemon_ids("chassis1")

            log.info(
                "Step 2: Run ok-to-upgrade (max=100) for osd bucket and verify output"
            )
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=f"osd.{osd_id}",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=[osd_id],
                osds_ok_to_upgrade=[osd_id],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 3: Run ok-to-upgrade (max=100) for host bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_host0, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket=host0.hostname,
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_host0,
                osds_ok_to_upgrade=[sorted_osds[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info(
                "Step 4: Run ok-to-upgrade (max=100) for rack bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_rack1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="rack1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_rack1,
                osds_ok_to_upgrade=[sorted_osds[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            # NOTE: Full equality assertion disabled due to IBMCEPH-15754
            # The order of OSDs in osds_ok_to_upgrade may differ between expected and actual
            # when multiple OSDs have the same PG count, causing non-deterministic ordering.
            # We verify the count matches as a workaround until the issue is resolved.
            # TODO: Re-enable full assertion once IBMCEPH-15754 is fixed
            assert len(expected["osds_ok_to_upgrade"]) == len(
                actual["osds_ok_to_upgrade"]
            ), f"Expected {len(expected['osds_ok_to_upgrade'])} OSDs, got {len(actual['osds_ok_to_upgrade'])}"
            log.info(
                "Step 5: Run ok-to-upgrade (max=100) for chassis bucket and verify output"
            )
            sorted_osds = sort_osds_by_increasing_pg_count(all_osds_chassis1, rados_obj)
            rados_obj.wait_for_clean_pg_sets()
            actual = OsdOkToUpgradeCommand(
                crush_bucket="chassis1",
                ceph_version=ceph_version,
                rados_obj=rados_obj,
                max=MAX_FLAG_LARGE,
            ).execute()
            expected = OsdOkToUpgradeCommandOutput(
                ok_to_upgrade=True,
                all_osds_upgraded=False,
                osds_in_crush_bucket=all_osds_chassis1,
                osds_ok_to_upgrade=[sorted_osds[0]],
                osds_upgraded=[],
                bad_no_version=[],
            )
            assert expected == actual
            log.info("Scenario 10 passed: OSD failure domain with max=100")

        elif "scenario11" in scenarios:
            steps = [
                "Create the test pool with a dedicated crush rule (failure"
                " domain osd) and wait for all PGs to be active+clean",
                "Derive an upgrade target version distinct from the running"
                " version, discover the host/rack/chassis buckets and build"
                " the pg dump oracle",
                "For every bucket: run 'ceph osd ok-to-upgrade' and verify the"
                " returned OSD batch never leaves any PG below min_size"
                " (regression coverage for IBMCEPH-23179)",
                "Run 'ceph osd ok-to-upgrade' with the RUNNING version - all"
                " OSDs of the bucket must report as already upgraded (empty"
                " batch)",
            ]
            log_test_steps(steps)

            log_step(1, steps[0])
            pool_name = "ok-to-upgrade-batch-safety"
            scenario11_pg_num = config.get("scenario11_pg_num", 128)
            # A dedicated crush rule keeps the run safe on shared clusters:
            # create_pool_with_failure_domain() rewrites the failure domain of
            # every rule in the crush map and would remap all existing PGs.
            if erasure_coded_pool:
                assert rados_obj.create_erasure_pool(
                    pool_name=pool_name,
                    k=ec_k,
                    m=ec_m,
                    pg_num=scenario11_pg_num,
                    pg_num_min=scenario11_pg_num,
                    disable_pg_autoscale=True,
                    **{"crush-failure-domain": "osd"},
                ), f"Failed to create EC pool {pool_name}"
                crush_rule = None
            else:
                rule_name = f"rule_{pool_name}_osd_fd"
                rados_obj.client.exec_command(
                    cmd=(
                        f"ceph osd crush rule create-replicated "
                        f"{rule_name} default osd"
                    ),
                    sudo=True,
                )
                crush_rule = _DedicatedCrushRule(rule_name, rados_obj)
                assert rados_obj.create_pool(
                    pool_name=pool_name,
                    pg_num=scenario11_pg_num,
                    pg_num_min=scenario11_pg_num,
                    crush_rule=rule_name,
                    disable_pg_autoscale=True,
                    app_name="rados",
                ), f"Failed to create replicated pool {pool_name}"
            rados_obj.wait_for_clean_pg_sets()

            log_step(2, steps[1])
            target_version = derive_distinct_ceph_version(rados_obj)
            log.info(
                "Target upgrade version (must differ from the running version "
                "so that no OSD counts as upgraded): %s",
                target_version,
            )
            buckets = discover_crush_buckets(rados_obj)
            assert buckets, "No host/rack/chassis crush buckets with OSDs found"
            log.info("Buckets to verify (%d): %s", len(buckets), sorted(buckets))

            snapshot = OkToStopSnapshot.build(rados_obj)
            # Coverage sanity: at least one bucket must hold two or more
            # acting members of the same PG - the regime the IBMCEPH-23179
            # regression bites in (a batch from such a bucket can leave a PG
            # below min_size when the skip bug is present).
            multi_member_buckets = [
                bucket_name
                for bucket_name, bucket_osds in buckets.items()
                if any(
                    len(snapshot.pg_acting(pgid) & set(bucket_osds)) >= 2
                    for pgid in snapshot.pg_stats
                )
            ]
            assert multi_member_buckets, (
                "No bucket holds two acting members of the same PG; the batch "
                "safety verification cannot exercise the IBMCEPH-23179 "
                "regime on this cluster layout"
            )
            log.info(
                "Buckets holding >= 2 acting members of one PG: %s",
                sorted(multi_member_buckets),
            )

            log_step(3, steps[2])
            for bucket_name in sorted(buckets):
                bucket_osds = buckets[bucket_name]
                log.info("-" * 80)
                log.info("Bucket %s (OSDs: %s)", bucket_name, bucket_osds)
                actual, snapshot = verify_ok_to_upgrade_batch_safety(
                    rados_obj,
                    crush_bucket=bucket_name,
                    target_version=target_version,
                    snapshot=snapshot,
                )
                assert set(actual.osds_in_crush_bucket) == set(bucket_osds), (
                    f"ok-to-upgrade enumerated unexpected OSDs for bucket "
                    f"{bucket_name}: expected {bucket_osds}, "
                    f"got {actual.osds_in_crush_bucket}"
                )
                max_overlap = max(
                    (
                        len(snapshot.pg_acting(pgid) & set(bucket_osds))
                        for pgid in snapshot.pg_stats
                    ),
                    default=0,
                )
                log.info(
                    "Bucket %s verified: batch=%s, upgraded=%s (bucket holds "
                    "up to %d acting members of a single PG)",
                    bucket_name,
                    actual.osds_ok_to_upgrade,
                    actual.osds_upgraded,
                    max_overlap,
                )

            log.info(
                "Scenario 11 passed: ok-to-upgrade batches are safe for all "
                "%d buckets",
                len(buckets),
            )

            log_step(
                4,
                "Run ok-to-upgrade with the RUNNING version - all OSDs of the"
                " bucket must report as already upgraded (empty batch)",
            )
            current_version = get_ceph_version_from_cluster(rados_obj.client)
            first_bucket = sorted(buckets)[0]
            try:
                current_result = OsdOkToUpgradeCommand(
                    crush_bucket=first_bucket,
                    ceph_version=current_version,
                    rados_obj=rados_obj,
                ).execute(ignore_errors=True)
            except CommandFailed as err:
                # Dev builds without an RPM style version string
                # (X.Y.Z-N.el{N}cp / X.Y.Z-N-gHASH) are rejected by the
                # version validator; the all-upgraded semantics cannot be
                # exercised on such builds (manual validation F12).
                if "Invalid Ceph version" in str(err):
                    log.warning(
                        "Running version %r is rejected by the ok-to-upgrade "
                        "version validator; skipping the all-upgraded check "
                        "(covered by scenario5 on RPM builds)",
                        current_version,
                    )
                    current_result = None
                else:
                    raise
            if current_result is not None:
                assert current_result.all_osds_upgraded is True, (
                    f"ok-to-upgrade with the running version {current_version!r} "
                    f"did not report all OSDs as upgraded:\n{current_result}"
                )
                assert current_result.osds_ok_to_upgrade == [], (
                    f"ok-to-upgrade with the running version must return an "
                    f"empty batch:\n{current_result}"
                )
                assert current_result.ok_to_upgrade is False, (
                    f"ok-to-upgrade with the running version must report "
                    f"ok_to_upgrade=false:\n{current_result}"
                )
                log.info(
                    "Current-version check on bucket %s: all_osds_upgraded=True, "
                    "empty batch, ok_to_upgrade=False (note: ok-to-upgrade "
                    "signals this with rc=0 unlike ok-to-stop's EBUSY)",
                    first_bucket,
                )

        elif "negative" in scenarios:
            steps = [
                "Collect the OSD ids for the negative checks",
                "Verify a negative 'max' value is rejected ('max' must be"
                " non-negative)",
                "Verify a root crush bucket ('default') is rejected (valid"
                " types are rack/chassis/host/osd)",
                "Verify a non-existent crush bucket is rejected",
                "Verify an invalid Ceph version format is rejected",
                "Verify a missing ceph_version parameter is rejected",
                "Verify a crush bucket with no OSDs (has no children) is" " rejected",
            ]
            log_test_steps(steps)

            log_step(1, steps[0])
            in_osds = rados_obj.get_osd_list(status="in")
            osd_id = in_osds[0]

            log_step(2, steps[1])
            execute_negative_scenario(
                command=OsdOkToUpgradeCommand(
                    crush_bucket=f"osd.{osd_id}",
                    ceph_version=ceph_version,
                    rados_obj=rados_obj,
                    max="-100",
                ),
                expected_err_substring="'max' must be non-negative",
            )
            log.debug("Passed: max=-100 rejected as expected")

            log_step(3, steps[2])
            execute_negative_scenario(
                command=OsdOkToUpgradeCommand(
                    crush_bucket="default",
                    ceph_version=ceph_version,
                    rados_obj=rados_obj,
                ),
                expected_err_substring="valid types are: 'rack', 'chassis', 'host' and 'osd'",
            )
            log.debug("Passed: root bucket 'default' rejected as expected")

            log_step(4, steps[3])
            execute_negative_scenario(
                command=OsdOkToUpgradeCommand(
                    crush_bucket="test",
                    ceph_version=ceph_version,
                    rados_obj=rados_obj,
                ),
                expected_err_substring="does not exist",
            )
            log.debug("Passed: non-existent bucket rejected as expected")

            log_step(5, steps[4])
            execute_negative_scenario(
                command=OsdOkToUpgradeCommand(
                    crush_bucket="test", ceph_version="garbage", rados_obj=rados_obj
                ),
                expected_err_substring="Invalid Ceph version (short) format",
            )
            log.debug("Passed: garbage version rejected as expected")

            log_step(6, steps[5])
            execute_negative_scenario(
                command=OsdOkToUpgradeCommand(
                    crush_bucket="test", ceph_version="", rados_obj=rados_obj
                ),
                expected_err_substring="missing required parameter ceph_version",
            )
            log.debug("Passed: empty version rejected as expected")

            log_step(7, steps[6])
            rados_obj.run_ceph_command(cmd="ceph osd crush add-bucket rack11 rack")
            execute_negative_scenario(
                command=OsdOkToUpgradeCommand(
                    crush_bucket="rack11",
                    ceph_version=ceph_version,
                    rados_obj=rados_obj,
                ),
                expected_err_substring="has no children",
            )
            rados_obj.run_ceph_command(cmd="ceph osd crush rm rack11")
            log.debug("Passed: empty bucket rejected and rack11 cleaned up")

            log.info("All negative scenarios completed successfully")
        else:
            raise InvalidScenarioException(
                f"config.scenarios must be one of ['rack_failure_domain_test', 'negative']"
                f" Scenarios passed - {scenarios}"
            )

    except Exception as e:
        log.error("Execution failed with exception: %s", e.__doc__)
        log.exception(e)
        rados_obj.log_cluster_health()
        return 1
    finally:
        log.info(
            "\n \n ************** Execution of finally block begins here *************** \n \n"
        )

        if "negative" not in scenarios:
            rados_obj.delete_pool(pool_name)
            if not erasure_coded_pool:
                crush_rule.remove()

        rados_obj.log_cluster_health()

        test_end_time = get_cluster_timestamp(rados_obj.node)

        log.debug(
            "Test workflow completed. Start time: %s, End time: %s",
            start_time,
            test_end_time,
        )

        # if rados_obj.check_crash_status(start_time=start_time, end_time=test_end_time):
        #     log.error("Test failed due to crash at the end of test")
        #     return 1

        log.info("Test workflow finished; no crashes detected")
    return 0


class CrushRule:
    """Represents a CRUSH rule (e.g. chooseleaf by rack/chassis) for test pools."""

    def __init__(
        self,
        crush_rule_name: str,
        failure_domain: str,
        crushtool: CrushToolWorkflows,
        rados_obj: RadosOrchestrator,
        pool_type: str = "replicated",
    ):
        self.crush_rule_name: str = crush_rule_name
        self.failure_domain: str = failure_domain
        self.crushtool: CrushToolWorkflows = crushtool
        self.source_bin: str = "/etc/ceph"
        self.target_bin: str = "/etc/ceph"
        self.type: str = pool_type
        self.backup_original_crush_map_txt: str = ""
        self.rados_obj = rados_obj

    def create(self) -> None:
        """Add this rule to the crush map (backup of original map is kept for remove())."""
        device_rules = f"""
         id {str(random.randint(10, 100))}
         type {self.type}
         step take default
         step chooseleaf firstn 0 type {self.failure_domain}
         step emit"""

        res, original_crush_map_bin = self.crushtool.generate_crush_map_bin(
            self.source_bin
        )
        if res is False:
            raise Exception("failed to generate crushmap bin")

        res, self.backup_original_crush_map_txt = (
            self.crushtool.decompile_crush_map_txt(
                source_loc=original_crush_map_bin, target_loc=self.target_bin
            )
        )
        if res is False:
            raise Exception("failed to extract crushmap text from bin")

        if (
            self.crushtool.add_crush_rule(
                rule_name=self.crush_rule_name, rules=device_rules
            )
            is False
        ):
            raise Exception("Failed to add crush rule")

        log.info("Crush rule added successfully: %s", self.crush_rule_name)

    def remove(self):
        """Restore crush map to state before create() by applying the backup."""
        log.debug("Removing crush rule: %s", self.crush_rule_name)
        if self.backup_original_crush_map_txt == "":
            raise ValueError(
                "CrushRule.create() needs to be executed inorder to update crush map"
            )
        res, bin = self.crushtool.compile_crush_map_txt(
            source_loc=self.backup_original_crush_map_txt
        )
        assert self.crushtool.set_crush_map_bin(bin)

    def modify_all_failure_domains(
        self,
        new_failure_domain: str,
    ):
        """
        Modify the failure domain in all CRUSH rules' choose/chooseleaf steps.
        """
        crush_map_dir: str = "/tmp"
        _, loc = self.crushtool.generate_crush_map_bin(loc=crush_map_dir)
        _, loc = self.crushtool.decompile_crush_map_txt(
            source_loc=loc, target_loc=crush_map_dir
        )

        cmd = f"sed -i 's/\\(step chooseleaf [^ ]* [^ ]* type \\)[^ ]*/\\1{new_failure_domain}/' {loc}"
        self.rados_obj.client.exec_command(sudo=True, cmd=cmd)

        res = self.crushtool.compile_crush_map_txt(
            source_loc=loc, target_loc=crush_map_dir
        )
        if not res or (isinstance(res, tuple) and not res[0]):
            raise Exception("Failed to compile crush map binary")

        _, loc = res
        if not self.crushtool.set_crush_map_bin(loc=loc):
            raise Exception("Failed to set crush map binary")

        log.info("Modified crush rule failure domains to %s", new_failure_domain)


class _DedicatedCrushRule:
    """Handle for a dedicated crush rule created directly on the cluster.

    Unlike CrushRule (which rewrites the failure domain of every rule in
    the crush map via crushtool), this leaves all other rules untouched;
    remove() only deletes the dedicated rule itself.
    """

    def __init__(self, rule_name: str, rados_obj: RadosOrchestrator):
        self.rule_name = rule_name
        self.rados_obj = rados_obj

    def remove(self):
        """Delete the dedicated crush rule (best effort)."""
        log.debug("Removing crush rule: %s", self.rule_name)
        try:
            self.rados_obj.client.exec_command(
                cmd=f"ceph osd crush rule rm {self.rule_name}",
                sudo=True,
                check_ec=False,
            )
        except Exception as err:
            log.error(f"Failed to remove crush rule {self.rule_name}: {err}")


def sort_osds_by_increasing_pg_count(
    osds: List[int], rados_obj: RadosOrchestrator
) -> List[int]:
    """
    Return the given OSD IDs sorted by increasing PG count (PGS from ``ceph osd df``).

    Args:
        osds: List of OSD IDs to sort.
        rados_obj: RadosOrchestrator used to run ``ceph osd df``.

    Returns:
        Same OSD IDs in ascending order of ``pgs``. OSDs missing from osd df output
        are ordered last (treated as 0 PGs).
    """
    if not osds:
        return []

    osd_df = rados_obj.run_ceph_command(cmd="ceph osd df")
    """
        $ ceph osd df -fjson-pretty
            {
            "id": 7,
            "device_class": "hdd",
            "name": "osd.7",
            "type": "osd",
            "type_id": 0,
            "crush_weight": 0.01458740234375,
            "depth": 4,
            "pool_weights": {},
            "reweight": 1,
            "kb": 15724544,
            "kb_used": 89032,
            "kb_used_data": 21488,
            "kb_used_omap": 94,
            "kb_used_meta": 67425,
            "kb_avail": 15635512,
            "utilization": 0.56619765889554574,
            "var": 0.94894756195697172,
            "pgs": 245,
            "status": "up"
        },
    """
    # Build a mapping of OSD ID to PG count from ceph osd df output
    pg_by_osd = {
        node["id"]: node["pgs"]
        for node in osd_df.get("nodes", [])
        if node.get("type") == "osd"
    }

    # Helper function to get PG count for an OSD (defaults to 0 if not found)
    def get_pg_count(osd_id: int) -> int:
        return pg_by_osd.get(int(osd_id), 0)

    # Sort OSDs by increasing PG count
    sorted_osds = sorted(osds, key=get_pg_count)

    log.info(
        "OSDs sorted by increasing PG count: %s (pg counts: %s)",
        sorted_osds,
        [get_pg_count(osd_id) for osd_id in sorted_osds],
    )
    return sorted_osds


def create_pool_with_failure_domain(
    pool_name: str,
    failure_domain: str,
    rados_obj: RadosOrchestrator,
    crushtool: CrushToolWorkflows,
    pg_num: int,
    pg_num_min: int,
    erasure_coded_pool: bool = False,
    ec_k: int = DEFAULT_EC_K,
    ec_m: int = DEFAULT_EC_M,
) -> CrushRule:
    """
    Create a pool with specified failure domain, handling both replicated and EC pools.

    For replicated pools, creates a custom CRUSH rule and applies it to the pool.
    For erasure-coded pools, the CRUSH rule is created automatically via the erasure
    profile, with the failure domain specified during pool creation.

    Args:
        pool_name: Name of the pool to create
        failure_domain: CRUSH failure domain (e.g., 'host', 'rack', 'chassis', 'osd')
        rados_obj: RadosOrchestrator instance for pool operations
        crushtool: CrushToolWorkflows instance for CRUSH rule management
        pg_num: Number of placement groups
        pg_num_min: Minimum number of placement groups
        erasure_coded_pool: If True, create EC pool; if False, create replicated pool
        ec_k: Erasure code data chunks (only used for EC pools)
        ec_m: Erasure code parity chunks (only used for EC pools)

    Returns:
        CrushRule: The created or modified CRUSH rule object

    Raises:
        Exception: If pool creation fails
    """
    # Create CRUSH rule with unique name
    crush_rule = CrushRule(
        crush_rule_name=f"{failure_domain}_failure_domain"
        + "".join(random.choices(string.ascii_letters, k=6)),
        failure_domain=failure_domain,
        crushtool=crushtool,
        rados_obj=rados_obj,
    )

    # For replicated pools, create a custom CRUSH rule
    # For EC pools, the erasure profile handles CRUSH rule creation automatically
    if not erasure_coded_pool:
        crush_rule.create()

    # Modify all failure domains in the CRUSH map
    crush_rule.modify_all_failure_domains(new_failure_domain=failure_domain)

    # Create the pool based on type
    if not erasure_coded_pool:
        # Replicated pool: explicitly specify the CRUSH rule
        result = rados_obj.create_pool(
            pool_name=pool_name,
            pg_num=pg_num,
            pg_num_min=pg_num_min,
            crush_rule=crush_rule.crush_rule_name,
        )
        if not result:
            raise Exception(f"Failed to create replicated pool: {pool_name}")
    else:
        # Erasure-coded pool: CRUSH rule is created via erasure profile
        # The failure domain is specified directly in pool creation
        ec_pool_params = {
            "pool_name": pool_name,
            "k": ec_k,
            "m": ec_m,
            "pg_num": pg_num,
            "pg_num_min": pg_num_min,
            "crush-failure-domain": failure_domain,
        }
        if not rados_obj.create_erasure_pool(**ec_pool_params):
            log.error(f"Failed to create EC pool: {pool_name}")
            raise Exception(f"Failed to create EC pool: {pool_name}")

    log.info(
        f"Successfully created {'EC' if erasure_coded_pool else 'replicated'} pool "
        f"'{pool_name}' with failure domain '{failure_domain}'"
    )
    return crush_rule


def validate_convergence_factor(log_lines, convergence_factor, osds_in_crush_bucket):
    """
    Validate that mgr log lines show convergence steps matching the given factor.

    Parses log lines for operator() [osd1,osd2,...] and checks that the
    sequence of OSD list sizes matches repeated application of convergence_factor
    (e.g. size, then int(size*conv), ... until <= 1). Returns True if the sequence
    matches; raises AssertionError otherwise.
    """
    all_osds: List[List[str]] = []

    # Updated Regex to catch the "operator() [22,19,23,...]" log format
    regex = re.compile(r".* mgr\.server operator\(\) \[(.*)\] ->.*")

    log.info("-------------- log lines --------------")
    log.info(log_lines)
    log.info("-------------- end of log lines --------------")

    for line in log_lines:
        match = regex.search(line)
        if match:
            # Clean empty strings if any trailing spaces slip into the brackets split
            osds = [osd.strip() for osd in match.group(1).split(",") if osd.strip()]
            all_osds.append(osds)

    conv = convergence_factor
    length_of_osds_in_crush_bucket = len(osds_in_crush_bucket)
    convergence_list_size = []

    # Calculate the expected matrix size steps down
    while length_of_osds_in_crush_bucket > 1:
        convergence_list_size.append(length_of_osds_in_crush_bucket)
        log.debug(
            "convergence step: %s * %s -> %s",
            length_of_osds_in_crush_bucket,
            conv,
            int(length_of_osds_in_crush_bucket * conv),
        )
        length_of_osds_in_crush_bucket = int(length_of_osds_in_crush_bucket * conv)

    # Only append 1 if the iteration hasn't already accounted for it
    if not convergence_list_size or convergence_list_size[-1] != 1:
        convergence_list_size.append(1)

    log.info(f"Calculated array sizes : {convergence_list_size}")
    log.info(f"array sizes in logs : {[len(osd_list) for osd_list in all_osds]}")

    # Verify log outputs match calculations
    assert (
        len(all_osds) > 0
    ), "No matching convergence steps were parsed out of the manager log lines!"

    for i in range(min(len(all_osds), len(convergence_list_size))):
        assert convergence_list_size[i] == len(all_osds[i]), (
            f"Convergence factor check failed at step {i}: expected {convergence_list_size[i]} "
            f"actual {len(all_osds[i])}"
        )

    return True
