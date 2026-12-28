"""
Test module for end to end verification of the 'ceph osd ok-to-stop' command.

Bug reference (hotfix bug verification):
    IBMCEPH-23179 - [9.2z Backport] mgr: osd ok-to-[stop|upgrade] skips PGs
    whose last acting OSD is not in the set
    Upstream tracker : https://tracker.ceph.com/issues/81468
    Upstream fix PR  : https://github.com/ceph/ceph/pull/73230
    Hotfix build     : ceph-21.1.1-16 (CEPHHF-4, 9.2z2)

Regression summary:
    DaemonServer::_check_offlines_pgs() evaluated a PG only when its *last*
    acting OSD was among the OSDs being checked ('found' was overwritten on
    every iteration instead of staying sticky).  'ceph osd ok-to-stop'
    thereby answered "safe" for sets that would leave PGs below min_size,
    and every consumer of the verdict (the OSD phase of 'ceph orch upgrade',
    the 'ceph osd ok-to-upgrade' batching and admins' maintenance runbooks)
    inherited the bug.

Test approach:
    For every pool scenario a pool with a *fixed* PG count and disabled pg
    autoscaling is created and every 'ceph osd ok-to-stop' invocation is
    verified against a client side oracle built from 'ceph osd dump' and
    'ceph pg dump':
        1. exit code 0 <-> ok_to_stop true, non-zero exit code <-> EBUSY
           error whose PG count matches num_not_ok_pgs
        2. PGs surviving with >= min_size members must be listed under
           ok_become_degraded, PGs dropping below min_size under
           bad_become_inactive
        3. the verdict must be identical for every permutation of the same
           OSD arguments
        4. for every PG, stopping all but the *last* acting member must be
           refused with the PG reported in bad_become_inactive - the exact
           reproducer of IBMCEPH-23179
        5. randomized OSD combinations must match the oracle

Scenarios (config.scenarios):
    replicated_size3_minsize2 : replicated pool size 3 / min_size 2
    replicated_size4_minsize2 : replicated pool size 4 / min_size 2
    ec_k4_m2                  : erasure coded pool k=4 m=2 (osd failure domain)
    ec_k8_m3                  : erasure coded pool k=8 m=3 (osd failure domain)
    degraded_replicated       : complex; an OSD daemon is stopped so PGs peer
                                undersized, then every acting member of an
                                undersized PG must be reported unsafe
                                (pre-fix only the *last* acting member was)
    cluster_wide_random       : complex; randomized combinations across all
                                OSDs of the cluster verified against the oracle
    orch_host_ok_to_stop      : complex; 'ceph orch host ok-to-stop' verdict
                                cross-checked against the OSD level command
    negative                  : invalid invocations must fail cleanly
"""

import time
from typing import List

from ceph.ceph import CommandFailed
from ceph.ceph_admin import CephAdmin
from ceph.rados.core_workflows import RadosOrchestrator
from ceph.rados.osd_ok_to_stop_utils import (
    OkToStopSnapshot,
    execute_ok_to_stop,
    execute_raw,
    extract_json,
    fetch_pg_stats,
    host_ok_to_stop_verdict,
    log_step,
    log_test_steps,
    random_combinations,
    run_json,
    verify_ok_to_stop,
    verify_permutation_invariance,
)
from ceph.rados.osd_ok_to_upgrade_utils import (
    derive_distinct_ceph_version,
    discover_crush_buckets,
)
from utility.log import Log

log = Log(__name__)

DEFAULT_PG_NUM = 8
DEFAULT_PGS_TO_VERIFY = 3
DEFAULT_RANDOM_CHECKS = 6
DEFAULT_CLUSTER_WIDE_CHECKS = 10
DEFAULT_SINGLE_CHECKS = 4
DEFAULT_RANDOM_SEED = 1234
DEFAULT_ORCH_HOSTS = 2
PG_ACTIVE_TIMEOUT = 600

# Daemon types that make the host level verdict of 'ceph orch host
# ok-to-stop' diverge from the pure OSD evaluation.  Hosts serving any of
# these are excluded from the cross-check scenario.
NON_OSD_DAEMON_TYPES = (
    "mon",
    "mgr",
    "mds",
    "rgw",
    "nfs",
    "smb",
    "iscsi",
    "nvmeof",
    "ingress",
    "rbd-mirror",
    "cephfs-mirror",
    "snmp-gateway",
)


class ScenarioResources:
    """Track cluster side effects so the finally block can restore them."""

    def __init__(self):
        self.pools: List[str] = []
        self.crush_rules: List[str] = []
        self.ec_profiles: List[str] = []
        self.stopped_osds: List[int] = []
        self.flags_set: List[str] = []
        self.balancer_was_on = True


def run(ceph_cluster, **kw):
    """
    Verify the 'ceph osd ok-to-stop' command end to end.

    Args:
        ceph_cluster: Ceph cluster object
        **kw:     Key/value pairs of configuration information, most notably
                  config.scenarios with the scenario names to execute

    Returns:
        int - 0 when the execution is successful else 1 (for failure)
    """
    config = kw["config"]
    scenarios = config.get("scenarios", [])
    log.info("Testing ceph osd ok-to-stop. Scenarios: %s", scenarios)
    cephadm = CephAdmin(cluster=ceph_cluster, **config)
    rados_obj = RadosOrchestrator(node=cephadm)
    resources = ScenarioResources()

    if not scenarios:
        log.error("config.scenarios cannot be empty")
        return 1

    try:
        _log_cluster_state(rados_obj)
        # A drifting upmap could invalidate the oracle mid test
        resources.balancer_was_on = _disable_balancer(rados_obj)

        for scenario in scenarios:
            handler = SCENARIO_HANDLERS.get(scenario)
            if handler is None:
                log.error(
                    "Unknown scenario '%s'. Valid scenarios: %s",
                    scenario,
                    sorted(SCENARIO_HANDLERS),
                )
                return 1
            log.info("#" * 80)
            log.info("Scenario: %s", scenario)
            log.info("#" * 80)
            handler(rados_obj, config, resources)
            log.info("Scenario %s completed successfully", scenario)
    except Exception as err:
        log.error(f"Execution failed: {err}")
        log.exception(err)
        return 1
    finally:
        _cleanup(rados_obj, resources)
    return 0


def _log_cluster_state(rados_obj: RadosOrchestrator) -> None:
    """Log versions and topology for bug verification evidence."""
    try:
        log.info("Cluster versions: %s", run_json(rados_obj, "ceph versions -f json"))
    except Exception as err:
        log.warning(f"Unable to fetch ceph versions: {err}")
    try:
        rados_obj.client.exec_command(cmd="ceph osd tree", pretty_print=True)
    except Exception as err:
        log.warning(f"Unable to log ceph osd tree: {err}")


def _disable_balancer(rados_obj: RadosOrchestrator) -> bool:
    """Turn the balancer off; return whether it was active before."""
    was_on = True
    try:
        status = run_json(rados_obj, "ceph balancer status -f json")
        was_on = bool(status.get("active", False))
    except Exception as err:
        log.warning(f"Unable to fetch the balancer status: {err}")
    rados_obj.client.exec_command(cmd="ceph balancer off", sudo=True, check_ec=False)
    log.info("Balancer disabled (was active: %s)", was_on)
    return was_on


def _run_best_effort(rados_obj: RadosOrchestrator, cmd: str) -> None:
    """Run a cleanup command, logging instead of failing on errors."""
    try:
        rados_obj.client.exec_command(cmd=cmd, sudo=True, check_ec=False)
        log.info("Executed '%s'", cmd)
    except Exception as err:
        log.error(f"Failed to execute '{cmd}': {err}")


def _start_osd(rados_obj: RadosOrchestrator, osd: int) -> None:
    """Start an OSD daemon stopped by the degraded scenario."""
    try:
        if not rados_obj.change_osd_state(action="start", target=osd):
            log.error(f"Failed to start osd.{osd}")
    except Exception as err:
        log.error(f"Failed to start osd.{osd}: {err}")


def _cleanup(rados_obj: RadosOrchestrator, resources: ScenarioResources) -> None:
    """Restore the cluster state altered by the scenarios."""
    log.info("Finally: restoring the cluster state")
    # Restart any OSD stopped by the degraded scenario before anything else
    for osd in resources.stopped_osds:
        _start_osd(rados_obj, osd)
    for flag in resources.flags_set:
        _run_best_effort(rados_obj, f"ceph osd unset {flag}")
    for pool in resources.pools:
        try:
            if rados_obj.delete_pool(pool=pool):
                log.info("Deleted pool %s", pool)
            else:
                log.error(f"Failed to delete pool {pool}")
        except Exception as err:
            log.error(f"Failed to delete pool {pool}: {err}")
    for rule in resources.crush_rules:
        _run_best_effort(rados_obj, f"ceph osd crush rule rm {rule}")
    for profile in resources.ec_profiles:
        _run_best_effort(rados_obj, f"ceph osd erasure-code-profile rm {profile}")
    if resources.balancer_was_on:
        _run_best_effort(rados_obj, "ceph balancer on")
    try:
        _wait_for_clean_pgs(rados_obj)
    except Exception as err:
        log.error(f"Cluster did not return to active+clean: {err}")


def _wait_for_clean_pgs(rados_obj: RadosOrchestrator, timeout: int = 1800) -> None:
    """Wait for every PG on the cluster to be active+clean."""
    log.info("Waiting for all PGs to be active+clean")
    if not rados_obj.wait_for_clean_pg_sets(timeout=timeout):
        raise TimeoutError("PGs did not reach active+clean within the timeout")


def _wait_for_pgs_active(
    rados_obj: RadosOrchestrator,
    timeout: int = PG_ACTIVE_TIMEOUT,
    interval: int = 15,
) -> None:
    """Wait until every PG is active (undersized/degraded allowed)."""
    blocking_states = (
        "peering",
        "creating",
        "starting",
        "activating",
        "recovering",
        "backfilling",
        "incomplete",
        "wait",
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        blocked = []
        for pg in fetch_pg_stats(rados_obj):
            state = str(pg.get("state", ""))
            if "active" not in state or any(
                marker in state.lower() for marker in blocking_states
            ):
                blocked.append(str(pg["pgid"]))
        if not blocked:
            log.info("All PGs are active")
            return
        log.info(
            "Waiting for %d PG(s) to become active: %s", len(blocked), blocked[:10]
        )
        time.sleep(interval)
    raise TimeoutError(f"PGs did not become active within {timeout}s")


def _create_replicated_pool(
    rados_obj: RadosOrchestrator,
    config: dict,
    resources: ScenarioResources,
    pool_name: str,
    size: int,
    min_size: int,
) -> None:
    """Create a replicated pool with crush failure domain 'osd'."""
    pg_num = config.get("pg_num", DEFAULT_PG_NUM)
    rule_name = f"rule_{pool_name}_osd_fd"
    log.info(
        "Creating replicated pool %s (size=%s, min_size=%s, pg_num=%s) with "
        "crush failure domain 'osd'",
        pool_name,
        size,
        min_size,
        pg_num,
    )
    rados_obj.client.exec_command(
        cmd=f"ceph osd crush rule create-replicated {rule_name} default osd",
        sudo=True,
    )
    assert rados_obj.create_pool(
        pool_name=pool_name,
        pg_num=pg_num,
        pg_num_min=pg_num,
        crush_rule=rule_name,
        size=size,
        min_size=min_size,
        disable_pg_autoscale=True,
        app_name="rados",
    ), f"Failed to create replicated pool {pool_name}"
    resources.pools.append(pool_name)
    resources.crush_rules.append(rule_name)


def _create_ec_pool(
    rados_obj: RadosOrchestrator,
    config: dict,
    resources: ScenarioResources,
    pool_name: str,
    k: int,
    m: int,
) -> None:
    """Create an erasure coded pool with crush failure domain 'osd'."""
    pg_num = config.get("pg_num", DEFAULT_PG_NUM)
    log.info(
        "Creating EC pool %s (k=%s, m=%s, pg_num=%s) with crush failure "
        "domain 'osd'",
        pool_name,
        k,
        m,
        pg_num,
    )
    assert rados_obj.create_erasure_pool(
        pool_name=pool_name,
        k=k,
        m=m,
        pg_num=pg_num,
        pg_num_min=pg_num,
        disable_pg_autoscale=True,
        **{"crush-failure-domain": "osd"},
    ), f"Failed to create EC pool {pool_name}"
    resources.pools.append(pool_name)
    resources.ec_profiles.append(f"ecp_{pool_name}")


def _pool_scenario_steps(create_step: str) -> List[str]:
    """Step list shared by the pool verification scenarios."""
    return [
        create_step,
        "Build the client side oracle (ceph osd dump + ceph pg dump) and"
        " select the PGs of the pool to verify",
        "Stop all acting members except the LAST one - must be refused with"
        " EBUSY (the exact IBMCEPH-23179 reproducer)",
        "Re-run the same OSD set in every argument order - the verdict must"
        " be identical",
        "Verify complementary subsets (all but the first member, last two"
        " members) against the oracle",
        "Verify each single acting member alone is safe and only degrades" " the PG",
        "Verify random OSD combinations of the pool against the oracle",
    ]


def _verify_pool_end_to_end(
    rados_obj: RadosOrchestrator, config: dict, pool_name: str, steps: List[str]
) -> None:
    """Run the full ok-to-stop verification battery against a clean pool."""
    pgs_to_verify = config.get("pgs_to_verify", DEFAULT_PGS_TO_VERIFY)
    random_checks = config.get("random_checks", DEFAULT_RANDOM_CHECKS)
    single_checks = config.get("single_checks", DEFAULT_SINGLE_CHECKS)
    seed = config.get("random_seed", DEFAULT_RANDOM_SEED)

    log_step(2, steps[1])
    snapshot = OkToStopSnapshot.build(rados_obj)
    pool_pgids = snapshot.pool_pgids(pool_name)
    assert pool_pgids, f"No PGs found for pool {pool_name}"
    log.info(
        "Verifying ok-to-stop against %d of %d PGs of pool %s",
        min(pgs_to_verify, len(pool_pgids)),
        len(pool_pgids),
        pool_name,
    )

    for pgid in pool_pgids[:pgs_to_verify]:
        acting = sorted(snapshot.pg_acting(pgid))
        assert len(acting) >= 2, f"PG {pgid} has less than 2 acting OSDs: {acting}"
        log.info("=" * 80)
        log.info("PG %s acting set: %s", pgid, acting)

        # Exact reproducer of IBMCEPH-23179: stopping every acting member
        # except the *last* one must be refused (pre-fix the PG was silently
        # skipped and the command answered "safe").
        log_step(3, f"PG {pgid}: {steps[2]}")
        all_but_last = acting[:-1]
        result, snapshot = verify_ok_to_stop(
            rados_obj, all_but_last, snapshot=snapshot, expect_safe=False
        )
        assert pgid in result.bad_set, (
            f"PG {pgid} is missing from bad_become_inactive when stopping "
            f"{all_but_last} - regression of IBMCEPH-23179.\n{result}"
        )

        log_step(4, f"PG {pgid}: {steps[3]}")
        verify_permutation_invariance(rados_obj, all_but_last, base_result=result)

        log_step(5, f"PG {pgid}: {steps[4]}")
        _, snapshot = verify_ok_to_stop(rados_obj, acting[1:], snapshot=snapshot)
        if len(acting) > 2:
            _, snapshot = verify_ok_to_stop(rados_obj, acting[-2:], snapshot=snapshot)

        log_step(6, f"PG {pgid}: {steps[5]}")
        for osd in acting[:single_checks]:
            result, snapshot = verify_ok_to_stop(rados_obj, [osd], snapshot=snapshot)
            assert pgid in result.ok_set, (
                f"PG {pgid} is missing from ok_become_degraded when stopping "
                f"osd.{osd}.\n{result}"
            )

    log_step(7, steps[6])
    pool_osds = snapshot.pool_osds(pool_name)
    log.info("Randomized oracle checks over pool OSDs: %s", sorted(pool_osds))
    for combo in random_combinations(pool_osds, count=random_checks, seed=seed):
        _, snapshot = verify_ok_to_stop(rados_obj, combo, snapshot=snapshot)

    log.info("Pool %s verified successfully against the oracle", pool_name)


def _run_replicated_scenario(
    rados_obj: RadosOrchestrator,
    config: dict,
    resources: ScenarioResources,
    size: int,
    min_size: int,
    pool_name: str,
) -> None:
    """Create a replicated pool (osd failure domain) and verify ok-to-stop."""
    steps = _pool_scenario_steps(
        f"Create replicated pool {pool_name} (size={size}, min_size={min_size},"
        " crush failure domain osd) and wait for all PGs to be active+clean"
    )
    log_test_steps(steps)
    log_step(1, steps[0])
    _create_replicated_pool(rados_obj, config, resources, pool_name, size, min_size)
    _wait_for_clean_pgs(rados_obj)
    _verify_pool_end_to_end(rados_obj, config, pool_name, steps)


def _run_ec_scenario(
    rados_obj: RadosOrchestrator,
    config: dict,
    resources: ScenarioResources,
    k: int,
    m: int,
    pool_name: str,
) -> None:
    """Create an EC pool (osd failure domain) and verify ok-to-stop."""
    steps = _pool_scenario_steps(
        f"Create erasure coded pool {pool_name} (k={k}, m={m},"
        " crush failure domain osd) and wait for all PGs to be active+clean"
    )
    log_test_steps(steps)
    log_step(1, steps[0])
    _create_ec_pool(rados_obj, config, resources, pool_name, k, m)
    _wait_for_clean_pgs(rados_obj)
    _verify_pool_end_to_end(rados_obj, config, pool_name, steps)


def _scenario_replicated_size3_minsize2(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Verify ok-to-stop on a replicated pool size 3 / min_size 2."""
    _run_replicated_scenario(
        rados_obj,
        config,
        resources,
        size=3,
        min_size=2,
        pool_name=config.get("rep3_pool_name", "ok_to_stop_rep3"),
    )


def _scenario_replicated_size4_minsize2(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Verify ok-to-stop on a replicated pool size 4 / min_size 2."""
    _run_replicated_scenario(
        rados_obj,
        config,
        resources,
        size=4,
        min_size=2,
        pool_name=config.get("rep4_pool_name", "ok_to_stop_rep4"),
    )


def _scenario_ec_k4_m2(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Verify ok-to-stop on an erasure coded pool k=4 m=2."""
    _run_ec_scenario(
        rados_obj,
        config,
        resources,
        k=4,
        m=2,
        pool_name=config.get("ec42_pool_name", "ok_to_stop_ec42"),
    )


def _scenario_ec_k8_m3(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Verify ok-to-stop on an erasure coded pool k=8 m=3."""
    _run_ec_scenario(
        rados_obj,
        config,
        resources,
        k=8,
        m=3,
        pool_name=config.get("ec83_pool_name", "ok_to_stop_ec83"),
    )


def _scenario_degraded_replicated(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Complex scenario: undersized PGs must never be reported safe.

    An OSD daemon carrying PGs of the test pool is stopped (down but still
    'in', with noout set, so no remapping happens).  The affected PGs peer
    undersized, which is the state the hotfix bug verification reproduced
    the regression in: pre-fix, stopping any acting member except the *last*
    one was answered with "safe" although the PG would go below min_size.
    """
    pool_name = config.get("degraded_pool_name", "ok_to_stop_degraded")
    pgs_to_verify = config.get("pgs_to_verify", DEFAULT_PGS_TO_VERIFY)
    random_checks = config.get("random_checks", DEFAULT_RANDOM_CHECKS)
    seed = config.get("random_seed", DEFAULT_RANDOM_SEED)

    steps = [
        f"Create replicated pool {pool_name} (size=3, min_size=2, crush"
        " failure domain osd) and wait for all PGs to be active+clean",
        "Build the oracle and pick the OSD serving the most PGs of the pool",
        "Set noout and stop that OSD daemon - its PGs must peer undersized"
        " (down but still 'in', no remapping)",
        "Wait for all PGs to become active again (undersized is expected)",
        "For every undersized PG: stopping EACH acting member alone must be"
        " refused with EBUSY (pre-fix only the LAST acting member was"
        " flagged - the degraded reproducer of IBMCEPH-23179)",
        "Re-run the undersized PG's members in every argument order - the"
        " verdict must be identical",
        "Verify random OSD combinations against the oracle (exact for"
        " certain PGs, safe direction for degraded ones)",
    ]
    log_test_steps(steps)

    log_step(1, steps[0])
    _create_replicated_pool(rados_obj, config, resources, pool_name, size=3, min_size=2)
    _wait_for_clean_pgs(rados_obj)

    log_step(2, steps[1])
    snapshot = OkToStopSnapshot.build(rados_obj)
    pool_pgids = snapshot.pool_pgids(pool_name)
    osd_frequency: dict = {}
    for pgid in pool_pgids:
        for osd in snapshot.pg_acting(pgid):
            osd_frequency[osd] = osd_frequency.get(osd, 0) + 1
    assert osd_frequency, f"Pool {pool_name} has no acting OSDs"
    victim = sorted(osd_frequency.items(), key=lambda item: (-item[1], item[0]))[0][0]
    log.info(
        "Stopping osd.%s (serves %d of %d PGs of pool %s) to create " "undersized PGs",
        victim,
        osd_frequency[victim],
        len(pool_pgids),
        pool_name,
    )

    log_step(3, steps[2])
    # noout keeps the OSD 'in' so the affected PGs peer undersized instead of
    # being remapped (mirrors the manual hotfix verification).
    rados_obj.client.exec_command(cmd="ceph osd set noout", sudo=True, check_ec=False)
    resources.flags_set.append("noout")
    assert rados_obj.change_osd_state(
        action="stop", target=victim
    ), f"Failed to stop osd.{victim}"
    resources.stopped_osds.append(victim)

    log_step(4, steps[3])
    _wait_for_pgs_active(rados_obj)

    snapshot = OkToStopSnapshot.build(rados_obj)
    pool_size = snapshot.pool_info(pool_name)["size"]
    undersized = [
        pgid
        for pgid in snapshot.pool_pgids(pool_name)
        if len(snapshot.pg_acting(pgid)) < pool_size
        or "undersized" in snapshot.pg_state(pgid).lower()
    ]
    assert undersized, (
        f"No undersized PGs after stopping osd.{victim}; the scenario cannot "
        "verify the degraded path"
    )
    log.info("Undersized PGs of pool %s: %s", pool_name, undersized)

    for pgid in undersized[:pgs_to_verify]:
        members = sorted(snapshot.pg_acting(pgid) & snapshot.pg_up(pgid))
        if not members:
            members = sorted(snapshot.pg_acting(pgid))
        log.info("=" * 80)
        log.info(
            "Undersized PG %s acting set: %s (state: %s)",
            pgid,
            members,
            snapshot.pg_state(pgid),
        )
        # Every single acting member of an undersized PG must be reported
        # unsafe - pre-fix only the *last* acting member was flagged.
        log_step(5, f"PG {pgid}: {steps[4]}")
        for osd in members:
            result, snapshot = verify_ok_to_stop(
                rados_obj, [osd], snapshot=snapshot, expect_safe=False
            )
            assert pgid in result.bad_set, (
                f"PG {pgid} is missing from bad_become_inactive when stopping "
                f"osd.{osd} on a degraded cluster - regression of "
                f"IBMCEPH-23179.\n{result}"
            )

        log_step(6, f"PG {pgid}: {steps[5]}")
        if len(members) >= 2:
            verify_permutation_invariance(rados_obj, members)

    log_step(7, steps[6])
    pool_osds = snapshot.pool_osds(pool_name)
    for combo in random_combinations(pool_osds, count=random_checks, seed=seed):
        _, snapshot = verify_ok_to_stop(rados_obj, combo, snapshot=snapshot)

    log.info("Degraded cluster verification of pool %s completed", pool_name)


def _scenario_cluster_wide_random(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Complex scenario: randomized combinations across the whole cluster."""
    steps = [
        "Wait for all PGs on the cluster to be active+clean",
        "Collect every OSD id on the cluster (ceph osd ls)",
        "Query every single OSD individually against the oracle"
        " (single-OSD baseline)",
        "Verify random OSD combinations (sizes 1-3) against the oracle,"
        " covering OSDs with and without PGs",
    ]
    log_test_steps(steps)
    log_step(1, steps[0])
    _wait_for_clean_pgs(rados_obj)
    log_step(2, steps[1])
    all_osds = run_json(rados_obj, "ceph osd ls -f json")
    assert all_osds, "ceph osd ls returned no OSDs"
    count = config.get("random_checks", DEFAULT_CLUSTER_WIDE_CHECKS)
    seed = config.get("random_seed", DEFAULT_RANDOM_SEED)
    log.info("Running randomized ok-to-stop checks over %d OSDs", len(all_osds))
    log_step(3, steps[2])
    snapshot = None
    for osd in all_osds:
        _, snapshot = verify_ok_to_stop(rados_obj, [int(osd)], snapshot=snapshot)
    log_step(4, steps[3])
    for combo in random_combinations(all_osds, sizes=(1, 2, 3), count=count, seed=seed):
        _, snapshot = verify_ok_to_stop(rados_obj, combo, snapshot=snapshot)


def _assert_oracle_safe(rados_obj, result, snapshot):
    """Assert the OSD set of a result keeps every PG at or above min_size.

    Refreshes the snapshot once before failing (the PG map may drift).
    Returns the snapshot that was used for the assertion.
    """
    try:
        _, expected_bad = snapshot.evaluate(result.osds)
        assert not expected_bad, (
            f"The OSD set {result.osds} would leave the PGs "
            f"{sorted(expected_bad)} below min_size.\n{result}"
        )
    except AssertionError:
        snapshot = OkToStopSnapshot.build(rados_obj)
        _, expected_bad = snapshot.evaluate(result.osds)
        assert not expected_bad, (
            f"The OSD set {result.osds} would leave the PGs "
            f"{sorted(expected_bad)} below min_size.\n{result}"
        )
    return snapshot


def _scenario_orch_host_ok_to_stop(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Complex scenario: cross-check orch host ok-to-stop with the OSD level.

    On clusters with OSD-only hosts the host level verdict must equal the
    OSD level verdict of the host's OSDs. On collocated clusters (every OSD
    host also runs mon/mgr/rgw/...) the host level verdict additionally
    covers those daemons, so only the safety implication is asserted: a
    host whose OSDs are unsafe to stop must never be reported safe.
    """
    steps = [
        "Wait for all PGs to be active+clean and list the cluster daemons"
        " (ceph orch ps)",
        "Find the hosts carrying OSDs (OSD-only hosts preferred; on"
        " collocated clusters all OSD hosts are used)",
        "For every host: run 'ceph orch host ok-to-stop' and parse the" " verdict",
        "For every host: run 'ceph osd ok-to-stop' with the host's OSDs and"
        " compare the verdicts (equality on OSD-only hosts; on collocated"
        " clusters a host whose OSDs are unsafe must never be reported safe)",
    ]
    log_test_steps(steps)
    log_step(1, steps[0])
    _wait_for_clean_pgs(rados_obj)
    daemons = run_json(rados_obj, "ceph orch ps -f json")
    hosts: dict = {}
    for daemon in daemons:
        hosts.setdefault(daemon["hostname"], set()).add(daemon["daemon_type"])
    log_step(2, steps[1])
    osd_hosts = [host for host, types in hosts.items() if "osd" in types]
    assert osd_hosts, (
        "No host with OSDs found for the orch host ok-to-stop cross-check; "
        f"hosts and their daemon types: {hosts}"
    )
    osd_only_hosts = [
        host for host in osd_hosts if not (hosts[host] & set(NON_OSD_DAEMON_TYPES))
    ]
    if osd_only_hosts:
        hosts_to_verify = osd_only_hosts[
            : config.get("orch_hosts_to_verify", DEFAULT_ORCH_HOSTS)
        ]
        verify_equality = True
        log.info("OSD-only hosts available for the cross-check: %s", osd_only_hosts)
    else:
        hosts_to_verify = osd_hosts
        verify_equality = False
        log.info(
            "No OSD-only hosts on this cluster (daemons collocated with the "
            "OSDs); falling back to the one-way safety check on all %d OSD "
            "hosts: a host whose OSDs are unsafe to stop must never be "
            "reported safe to stop",
            len(osd_hosts),
        )

    for host in hosts_to_verify:
        osd_ids = [
            int(daemon["daemon_id"])
            for daemon in daemons
            if daemon["hostname"] == host and daemon["daemon_type"] == "osd"
        ]
        log.info("=" * 80)
        log.info("Cross-checking host %s with OSDs %s", host, osd_ids)
        log_step(3, f"host {host}: {steps[2]}")
        out, err, rc = execute_raw(
            rados_obj, f"ceph orch host ok-to-stop {host} -f json"
        )
        host_ok_to_stop = host_ok_to_stop_verdict(out, err, rc)
        log_step(4, f"host {host}: {steps[3]}")
        osd_result, _ = verify_ok_to_stop(rados_obj, osd_ids)
        if verify_equality:
            assert host_ok_to_stop == osd_result.ok_to_stop, (
                f"'ceph orch host ok-to-stop {host}' returned "
                f"ok_to_stop={host_ok_to_stop} while the OSD level command "
                f"returned ok_to_stop={osd_result.ok_to_stop} for the same OSDs "
                f"{osd_ids}.\norch output: {out!r}\n{osd_result}"
            )
        else:
            assert osd_result.ok_to_stop or not host_ok_to_stop, (
                f"'ceph orch host ok-to-stop {host}' reported the host safe "
                f"to stop while the OSD level command reports its OSDs "
                f"unsafe: {osd_ids}.\norch output: {out!r}\n{osd_result}"
            )
        log.info(
            "Host %s: orch verdict=%s, OSD level verdict=%s (consistent)",
            host,
            host_ok_to_stop,
            osd_result.ok_to_stop,
        )


def _scenario_negative(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Invalid invocations must not crash or yield an availability verdict.

    The CLI/mgr behaviour for malformed input varies across releases: an
    invocation may be rejected outright (argument validation error, rc != 0)
    or accepted and answered with a well formed verdict that classifies no
    PG at all (rc == 0). Both outcomes are acceptable as long as the command
    does not crash and does not answer an availability (EBUSY) verdict for a
    nonsensical request.
    """
    all_osds = run_json(rados_obj, "ceph osd ls -f json")
    invalid_id = max(int(osd) for osd in all_osds) + 1000
    steps = [
        "Collect the OSD ids and derive a non-existent OSD id",
        "Invoke 'ceph osd ok-to-stop' with no OSD id - it must be rejected"
        " or answered with an empty verdict, never an availability (EBUSY)"
        " verdict",
        f"Invoke 'ceph osd ok-to-stop {invalid_id}' (non-existent OSD id) -"
        " never an availability (EBUSY) verdict",
        "Invoke 'ceph osd ok-to-stop abc' (non-numeric OSD id) - never an"
        " availability (EBUSY) verdict",
        "Invoke 'ceph osd ok-to-stop -1' (negative OSD id) - never an"
        " availability (EBUSY) verdict",
        "Invoke 'ceph osd ok-to-stop 99999999999999999999' (huge OSD id) -"
        " never an availability (EBUSY) verdict",
        "Duplicate ids must be deduplicated ('X X' answers like 'X')",
        "The whole-cluster OSD set must be refused with every evaluated PG"
        " flagged bad (oracle exact)",
        "Lenient id forms ('osd.X Y' and zero padded) must answer exactly"
        " like the plain form",
        "Output formats (--format=json-pretty / yaml) must carry the same"
        " verdict as the plain JSON form",
    ]
    log_test_steps(steps)
    log_step(1, steps[0])
    checks = [
        ("ceph osd ok-to-stop -f json", steps[1]),
        (f"ceph osd ok-to-stop {invalid_id} -f json", steps[2]),
        ("ceph osd ok-to-stop abc -f json", steps[3]),
        ("ceph osd ok-to-stop -- -1 -f json", steps[4]),
        ("ceph osd ok-to-stop 99999999999999999999 -f json", steps[5]),
    ]
    for step_no, (cmd, step_desc) in enumerate(checks, start=2):
        log_step(step_no, step_desc)
        out, err, rc = execute_raw(rados_obj, cmd)
        output = f"{out}\n{err}"
        assert "EBUSY" not in output and "Traceback" not in output, (
            f"'{cmd}' was answered with an availability error or a "
            f"crash instead of argument validation: out={out!r} err={err!r}"
        )
        if rc != 0:
            log.info(
                "Negative check passed: rejected with rc=%s, err=%s",
                rc,
                err.strip(),
            )
            continue
        # Accepted: the verdict must classify no PG at all
        payload = extract_json(out)
        assert payload["ok_to_stop"] is True, (
            f"'{cmd}' was accepted but reported an unexpected " f"verdict: {payload!r}"
        )
        assert not payload.get("bad_become_inactive", []) and not payload.get(
            "ok_become_degraded", []
        ), (
            f"'{cmd}' was accepted but classified PGs for a "
            f"nonsensical request: {payload!r}"
        )
        log.info(
            "Negative check passed: invocation accepted with an empty verdict (rc=0)",
        )

    # Steps 7-10 need real OSD ids: build the oracle and pick a PG.
    log_step(7, steps[6])
    snapshot = OkToStopSnapshot.build(rados_obj)
    pgid, pg = next(iter(snapshot.pg_stats.items()))
    acting = sorted(pg["acting"])
    single_osd = acting[0]
    try:
        duplicate = execute_ok_to_stop(rados_obj, [single_osd, single_osd])
        plain = execute_ok_to_stop(rados_obj, [single_osd])
        assert (duplicate.ok_to_stop, sorted(duplicate.osds)) == (
            plain.ok_to_stop,
            sorted(plain.osds),
        ), (
            "Duplicate ids answer differently from the deduplicated query:"
            f"\n{duplicate}\n---\n{plain}"
        )
        log.info("Duplicate ids deduplicated: 'X X' answers like 'X'")
    except CommandFailed as err:
        log.warning(f"Duplicate ids rejected by this build (recorded): {err}")

    log_step(8, steps[7])
    result = execute_ok_to_stop(rados_obj, [int(osd) for osd in all_osds])
    expected_ok, expected_bad = snapshot.evaluate([int(osd) for osd in all_osds])
    assert (
        not result.ok_to_stop
    ), f"The whole-cluster OSD set was reported safe:\n{result}"
    assert result.bad_set == expected_bad, (
        f"Whole-cluster set: expected {sorted(expected_bad)} in "
        f"bad_become_inactive, got {sorted(result.bad_set)}.\n{result}"
    )
    log.info(
        "Whole-cluster set refused with all %d evaluated PGs flagged bad",
        len(expected_bad),
    )

    log_step(9, steps[8])
    pair = acting[:-1]
    plain_pair = execute_ok_to_stop(rados_obj, pair)
    lenient_forms = [
        f"ceph osd ok-to-stop osd.{pair[0]} {pair[1]} -f json",
        f"ceph osd ok-to-stop {pair[0]} 0{pair[1]} -f json",
    ]
    for lenient_cmd in lenient_forms:
        out, err, rc = execute_raw(rados_obj, lenient_cmd)
        if rc == 0:
            payload = extract_json(out)
            assert payload["ok_to_stop"] == plain_pair.ok_to_stop and sorted(
                payload["osds"]
            ) == sorted(plain_pair.osds), (
                f"Lenient form '{lenient_cmd}' answers differently from the"
                f" plain form:\n{out!r}\n---\n{plain_pair}"
            )
            log.info("Lenient form matches the plain form: %s", lenient_cmd)
        else:
            log.warning(
                "Lenient form rejected by this build (recorded): '%s' -> %s",
                lenient_cmd,
                err.strip(),
            )

    log_step(10, steps[9])
    pair_ids = " ".join(str(osd) for osd in pair)
    for fmt in ("json-pretty", "yaml"):
        out, err, rc = execute_raw(
            rados_obj, f"ceph osd ok-to-stop {single_osd} --format={fmt}"
        )
        assert rc == 0 and "ok_to_stop" in out, (
            f"--format={fmt} safe query failed or carries no verdict: "
            f"out={out!r} err={err!r}"
        )
        out, err, rc = execute_raw(
            rados_obj, f"ceph osd ok-to-stop {pair_ids} --format={fmt}"
        )
        assert rc != 0 and "ok_to_stop" in out, (
            f"--format={fmt} unsafe query must fail with the verdict in the "
            f"output: out={out!r} err={err!r}"
        )
    log.info("Format battery (json-pretty, yaml) matches the plain form")


def _scenario_parallel_load(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Complex scenario: concurrent queries must all answer correctly.

    Mirrors the manual hotfix validation test_22: parallel ok-to-stop and
    ok-to-upgrade queries must all answer correctly and identically within
    their class (no races in the shared _check_offlines_pgs/pg map access).
    """
    pool_name = config.get("parallel_pool_name", "ok_to_stop_par")
    rounds = config.get("parallel_rounds", 15)

    steps = [
        f"Create replicated pool {pool_name} (size=3, min_size=2, crush"
        " failure domain osd) and wait for all PGs to be active+clean",
        "Build the oracle and pick one SAFE and one UNSAFE OSD set",
        f"Run {rounds} parallel UNSAFE and {rounds} parallel SAFE ok-to-stop"
        " queries on the client - every answer must be correct and identical"
        " within its class",
        "Run 10 parallel ok-to-upgrade queries on a host bucket - all"
        " answers must be identical",
    ]
    log_test_steps(steps)

    log_step(1, steps[0])
    _create_replicated_pool(rados_obj, config, resources, pool_name, size=3, min_size=2)
    _wait_for_clean_pgs(rados_obj)

    log_step(2, steps[1])
    snapshot = OkToStopSnapshot.build(rados_obj)
    pool_pgids = snapshot.pool_pgids(pool_name)
    assert pool_pgids, f"No PGs found for pool {pool_name}"
    pgid = pool_pgids[0]
    acting = sorted(snapshot.pg_acting(pgid))
    unsafe_ids = " ".join(str(osd) for osd in acting[:-1])
    safe_ids = str(acting[0])

    def _grab(marker, text):
        for line in text.splitlines():
            if line.startswith(marker):
                return line[len(marker) :].strip()
        return ""

    log_step(3, steps[2])
    script = (
        "P=$(mktemp -d /tmp/ots_par.XXXXXX); cd $P; "
        f"for i in $(seq 1 {rounds}); do "
        f"(ceph osd ok-to-stop {unsafe_ids} -f json >u.$i.out 2>u.$i.err; "
        "echo $? >u.$i.rc) & done; "
        f"for i in $(seq 1 {rounds}); do "
        f"(ceph osd ok-to-stop {safe_ids} -f json >s.$i.out 2>s.$i.err; "
        "echo $? >s.$i.rc) & done; "
        "wait; "
        "echo RC_U=$(cat u.*.rc | sort | tr '\\n' ' '); "
        "echo RC_S=$(cat s.*.rc | sort | tr '\\n' ' '); "
        "echo UNIQ_U=$(md5sum u.*.out | awk '{print $1}' | sort -u | wc -l); "
        "echo UNIQ_S=$(md5sum s.*.out | awk '{print $1}' | sort -u | wc -l); "
        "echo SAMPLE_U=$(cat u.1.out | tr -d '\\n'); "
        "echo SAMPLE_S=$(cat s.1.out | tr -d '\\n'); "
        "echo SAMPLE_UE=$(cat u.1.err | tr -d '\\n'); "
        "cd /tmp; rm -rf $P"
    )
    out, err, rc = execute_raw(rados_obj, script)
    assert rc == 0, f"parallel query script failed: out={out!r} err={err!r}"
    _assert_parallel_ok_to_stop(rounds, pgid, out, _grab)
    log.info(
        "%d parallel UNSAFE + %d parallel SAFE ok-to-stop queries: all "
        "correct, all identical within their class",
        rounds,
        rounds,
    )

    log_step(4, steps[3])
    buckets = discover_crush_buckets(rados_obj, bucket_types=("host",))
    assert buckets, "No host crush bucket found for the parallel ok-to-upgrade check"
    bucket = sorted(buckets)[0]
    target_version = derive_distinct_ceph_version(rados_obj)
    log.info(
        "Running 10 parallel ok-to-upgrade queries on bucket %s with target"
        " version %s",
        bucket,
        target_version,
    )
    script = (
        "P=$(mktemp -d /tmp/ots_par.XXXXXX); cd $P; "
        "for i in $(seq 1 10); do "
        f"(ceph osd ok-to-upgrade {bucket} {target_version} -f json "
        ">g.$i.out 2>g.$i.err; echo $? >g.$i.rc) & done; "
        "wait; "
        "echo RC_G=$(cat g.*.rc | sort | tr '\\n' ' '); "
        "echo UNIQ_G=$(md5sum g.*.out | awk '{print $1}' | sort -u | wc -l); "
        "echo SAMPLE_G=$(cat g.1.out | tr -d '\\n'); "
        "cd /tmp; rm -rf $P"
    )
    out, err, rc = execute_raw(rados_obj, script)
    assert rc == 0, f"parallel ok-to-upgrade script failed: out={out!r} err={err!r}"
    upgrade_rcs = [int(v) for v in _grab("RC_G=", out).split()]
    assert len(upgrade_rcs) == 10 and all(r == 0 for r in upgrade_rcs), (
        f"parallel ok-to-upgrade queries: expected 10 zero rcs, got "
        f"{_grab('RC_G=', out)!r}"
    )
    assert _grab("UNIQ_G=", out) == "1", (
        "parallel ok-to-upgrade queries produced differing answers (unique="
        f"{_grab('UNIQ_G=', out)}): {_grab('SAMPLE_G=', out)!r}"
    )
    payload = extract_json(_grab("SAMPLE_G=", out))
    assert (
        payload["ok_to_upgrade"] is True and payload["osds_ok_to_upgrade"]
    ), f"parallel ok-to-upgrade sample answer is wrong: {_grab('SAMPLE_G=', out)!r}"
    log.info("10 parallel ok-to-upgrade queries: all rc=0, all identical")


def _assert_parallel_ok_to_stop(rounds, pgid, out, _grab):
    """Assert the parallel ok-to-stop answers are correct and consistent."""
    unsafe_rcs = [int(v) for v in _grab("RC_U=", out).split()]
    safe_rcs = [int(v) for v in _grab("RC_S=", out).split()]
    assert len(unsafe_rcs) == rounds and all(r != 0 for r in unsafe_rcs), (
        f"parallel UNSAFE queries: expected {rounds} non-zero rcs, got "
        f"{_grab('RC_U=', out)!r}"
    )
    assert len(safe_rcs) == rounds and all(r == 0 for r in safe_rcs), (
        f"parallel SAFE queries: expected {rounds} zero rcs, got "
        f"{_grab('RC_S=', out)!r}"
    )
    assert _grab("UNIQ_U=", out) == "1", (
        "parallel UNSAFE queries produced differing answers (unique="
        f"{_grab('UNIQ_U=', out)}): {_grab('SAMPLE_U=', out)!r}"
    )
    assert _grab("UNIQ_S=", out) == "1", (
        "parallel SAFE queries produced differing answers (unique="
        f"{_grab('UNIQ_S=', out)}): {_grab('SAMPLE_S=', out)!r}"
    )
    payload = extract_json(_grab("SAMPLE_U=", out))
    assert payload["ok_to_stop"] is False and pgid in payload.get(
        "bad_become_inactive", []
    ), f"parallel UNSAFE sample answer is wrong: {_grab('SAMPLE_U=', out)!r}"
    assert "EBUSY" in _grab(
        "SAMPLE_UE=", out
    ), f"parallel UNSAFE sample stderr misses EBUSY: {_grab('SAMPLE_UE=', out)!r}"
    assert (
        extract_json(_grab("SAMPLE_S=", out))["ok_to_stop"] is True
    ), f"parallel SAFE sample answer is wrong: {_grab('SAMPLE_S=', out)!r}"


def _scenario_ok_to_stop_max_growth(
    rados_obj: RadosOrchestrator, config: dict, resources: ScenarioResources
) -> None:
    """Complex scenario: the --max growth path must never grow into unsafe sets.

    Pre-fix, the growth path silently skipped PGs whose last acting OSD was
    outside the candidate set and grew sets that left PGs below min_size
    (manual hotfix validation test_06/test_13: 'ok-to-stop 13 6 --max 4'
    was grown instead of refused).  This scenario verifies, for a set of
    start sets and --max values, that every grown set keeps all PGs at or
    above min_size.
    """
    pool_name = config.get("max_growth_pool_name", "ok_to_stop_max")
    max_values = config.get("max_values", [3, 8])

    steps = [
        f"Create replicated pool {pool_name} (size=3, min_size=2, crush"
        " failure domain osd) and wait for all PGs to be active+clean",
        "Build the oracle and pick a PG of the pool with its acting set",
        "Grow safe start sets with --max: every grown set must keep all PGs"
        " at or above min_size and must contain the start set",
        "An already-unsafe start set must stay refused with --max (pre-fix"
        " the growth silently skipped PGs)",
        "Duplicate ids with --max must behave exactly like the" " deduplicated query",
        "--max 0 and --max 1 are recorded and must stay oracle-safe",
    ]
    log_test_steps(steps)

    log_step(1, steps[0])
    _create_replicated_pool(rados_obj, config, resources, pool_name, size=3, min_size=2)
    _wait_for_clean_pgs(rados_obj)

    log_step(2, steps[1])
    snapshot = OkToStopSnapshot.build(rados_obj)
    pool_pgids = snapshot.pool_pgids(pool_name)
    assert pool_pgids, f"No PGs found for pool {pool_name}"
    pgid = pool_pgids[0]
    acting = sorted(snapshot.pg_acting(pgid))
    assert len(acting) >= 2, f"PG {pgid} has less than 2 acting OSDs: {acting}"
    log.info("PG %s acting set: %s", pgid, acting)

    log_step(3, steps[2])
    # NOTE: only single-OSD start sets are grown here - a two member start
    # set of a size 3 / min_size 2 PG is already the unsafe all-but-last
    # reproducer and is covered by step 4 below.
    for start in ([acting[0]],):
        for max_value in max_values:
            result = execute_ok_to_stop(rados_obj, start, max_value=max_value)
            log.info(
                "start=%s --max %s -> grown set %s (added %s)",
                start,
                max_value,
                result.osds,
                sorted(set(result.osds) - set(start)),
            )
            assert result.ok_to_stop, (
                f"A safe single-OSD start set was refused with --max "
                f"{max_value}:\n{result}"
            )
            snapshot = _assert_oracle_safe(rados_obj, result, snapshot)

    log_step(4, steps[3])
    all_but_last = acting[:-1]
    result = execute_ok_to_stop(rados_obj, all_but_last, max_value=4)
    assert not result.ok_to_stop, (
        "An already-unsafe start set was grown/reported safe with --max:" f"\n{result}"
    )
    assert pgid in result.bad_set, (
        f"PG {pgid} is missing from bad_become_inactive for the unsafe start"
        f" set {all_but_last} with --max.\n{result}"
    )

    log_step(5, steps[4])
    single = execute_ok_to_stop(rados_obj, [acting[0], acting[0]], max_value=5)
    plain = execute_ok_to_stop(rados_obj, [acting[0]], max_value=5)
    assert (single.ok_to_stop, sorted(single.osds)) == (
        plain.ok_to_stop,
        sorted(plain.osds),
    ), (
        "Duplicate ids with --max behave differently from the deduplicated"
        f" query:\n{single}\n---\n{plain}"
    )
    snapshot = _assert_oracle_safe(rados_obj, plain, snapshot)

    log_step(6, steps[5])
    for max_value in (0, 1):
        result = execute_ok_to_stop(rados_obj, [acting[0]], max_value=max_value)
        log.info("--max %s -> %s", max_value, result.osds)
        snapshot = _assert_oracle_safe(rados_obj, result, snapshot)

    log.info("--max growth path verified: every grown set is oracle-safe")


SCENARIO_HANDLERS = {
    "replicated_size3_minsize2": _scenario_replicated_size3_minsize2,
    "replicated_size4_minsize2": _scenario_replicated_size4_minsize2,
    "ec_k4_m2": _scenario_ec_k4_m2,
    "ec_k8_m3": _scenario_ec_k8_m3,
    "degraded_replicated": _scenario_degraded_replicated,
    "cluster_wide_random": _scenario_cluster_wide_random,
    "orch_host_ok_to_stop": _scenario_orch_host_ok_to_stop,
    "ok_to_stop_max_growth": _scenario_ok_to_stop_max_growth,
    "parallel_load": _scenario_parallel_load,
    "negative": _scenario_negative,
}
