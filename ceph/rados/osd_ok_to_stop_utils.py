"""
Utilities for end to end verification of the 'ceph osd ok-to-stop' command.

Command under test::

    ceph osd ok-to-stop <ids>...

When every evaluated PG would stay at or above its pool's ``min_size`` after
stopping the given OSDs, the command exits with return code 0 and prints a
JSON verdict::

    {"ok_to_stop": true, "osds": [1], "num_ok_pgs": 4, "num_not_ok_pgs": 0,
     "ok_become_degraded": ["34.0", "34.2"]}

When at least one PG would drop below ``min_size``, the command still prints
the JSON verdict on stdout but exits with a non-zero code and reports on
stderr::

    Error EBUSY: unsafe to stop osd(s) at this time (1 PGs are or would
    become offline)

Output quirks accounted for by this module:
    * ``ok_become_degraded`` / ``bad_become_inactive`` are omitted altogether
      when the respective list would be empty.
    * ``osds`` echoes the queried ids sorted numerically.
    * The verdict is JSON by default; ``-f json`` is appended for safety.

Bug reference (hotfix verification these helpers were written for):
    IBMCEPH-23179 - [9.2z Backport] mgr: osd ok-to-[stop|upgrade] skips PGs
    whose last acting OSD is not in the set
    Upstream tracker : https://tracker.ceph.com/issues/81468
    Upstream fix PR  : https://github.com/ceph/ceph/pull/73230
    Hotfix build     : ceph-21.1.1-16 (CEPHHF-4, 9.2z2)

Regression summary:
    ``DaemonServer::_check_offlines_pgs()`` walks the acting set (or
    ``avail_no_missing`` for a degraded PG) of every PG and decides with a
    ``found`` flag whether the PG has to be evaluated at all.  The 9.1
    regression overwrote ``found`` on every iteration, so only the *last*
    acting member decided; ``if (!found) continue;`` then skipped every PG
    whose last acting OSD was not part of the checked set, and
    ``ceph osd ok-to-stop`` answered "safe" for sets that would leave PGs
    below ``min_size``.  Every result produced by this module is therefore
    cross-checked against a client side oracle computed from
    ``ceph osd dump`` and ``ceph pg dump``.
"""

import json
import random
import re
from dataclasses import dataclass
from itertools import permutations
from typing import Dict, List, Optional, Sequence, Set, Tuple

from ceph.ceph import CommandFailed
from utility.log import Log

log = Log(__name__)

EBUSY_ERROR_PATTERN = re.compile(
    r"unsafe to stop osd\(s\) at this time \((\d+) PGs? are or would become offline\)"
)

# During degraded windows the pg dump fills the slots of down OSDs in the
# up/acting arrays with INT32_MAX (the "none" placeholder). The placeholders
# must not be counted as surviving members - the manager skips them when it
# evaluates ok-to-stop (CI verified on the umbrella build: PG with acting
# [2147483647, 26, 10] and min_size 2 is refused for stopping osd.10).
UNKNOWN_OSD_PLACEHOLDER = 2147483647


def log_test_steps(steps) -> None:
    """Log the steps of a test in an easy to read, numbered format.

    Call this once at the beginning of a test::

        log_test_steps(["create the pool", "verify the verdicts", "cleanup"])

    which logs::

        ##############################################################################
        test steps:-
        1. create the pool
        2. verify the verdicts
        3. cleanup
        ##############################################################################

    Args:
        steps: list of short step descriptions
    """
    log.info("#" * 80)
    log.info("test steps:-")
    for number, step in enumerate(steps, start=1):
        log.info("%d. %s", number, step)
    log.info("#" * 80)


def log_step(number, description) -> None:
    """Log a banner right before a test step starts executing.

    Args:
        number: step number as used in the log_test_steps listing
        description: short description of the step being started
    """
    log.info("#" * 80)
    log.info("step %s :- %s", number, description)
    log.info("#" * 80)


# PG states for which the acting set reported by 'ceph pg dump' may differ
# from the set of OSDs evaluated by the manager (avail_no_missing).  For such
# PGs only the safe direction of the oracle is asserted: a PG that the oracle
# expects to go below min_size must never be reported as safe.  Note that
# 'undersized' is deliberately not part of this list - an undersized PG
# without degraded objects is evaluated on its (reduced) acting set.
UNCERTAIN_STATE_MARKERS = (
    "degraded",
    "recovering",
    "backfilling",
    "incomplete",
    "peering",
    "repair",
    "wait",
    "creating",
    "starting",
    "activating",
)


def extract_json(text: str):
    """Extract the first JSON value (object or array) found in ``text``.

    Some ceph commands (e.g. 'ceph pg dump') print a human readable prefix
    such as 'dumped all' before the formatted JSON payload.  Parsing from the
    first opening bracket to the last closing bracket handles plain, prefixed
    and list payloads alike.
    """
    try:
        return json.loads(text)
    except ValueError:
        pass
    starts = [pos for pos in (text.find("{"), text.find("[")) if pos != -1]
    if not starts:
        raise CommandFailed(f"No JSON payload found in command output: {text!r}")
    start = min(starts)
    end = max(text.rfind("}"), text.rfind("]"))
    if end < start:
        raise CommandFailed(f"No JSON payload found in command output: {text!r}")
    try:
        return json.loads(text[start : end + 1])
    except ValueError as err:
        raise CommandFailed(
            f"Unable to parse the JSON payload of command output: {text!r}"
        ) from err


def execute_raw(rados_obj, cmd: str) -> Tuple[str, str, int]:
    """Run ``cmd`` on the client node and return (stdout, stderr, exit code)."""
    out, err, rc, _ = rados_obj.client.exec_command(
        cmd=cmd, sudo=True, check_ec=False, verbose=True
    )
    log.info("Executed '%s' -> exit code %s", cmd, rc)
    return out, err, rc


def run_json(rados_obj, cmd: str):
    """Run ``cmd`` on the client node and return its parsed JSON payload."""
    out, err, rc = execute_raw(rados_obj, cmd)
    if rc != 0:
        raise CommandFailed(f"{cmd} returned {err} and code {rc}")
    return extract_json(out)


def extract_pg_stats(payload) -> list:
    """Return the pg_stats list from any known 'ceph pg dump' JSON shape.

    The JSON layout differs across releases and command variants:
        * 'ceph pg dump pgs -f json' emits {"pg_stats": [...]}
        * 'ceph pg dump_json pgs' and the full 'ceph pg dump' wrap the stats
          in {"pg_map": {"pg_stats": [...]}}
    A bare JSON array of stats is accepted as well.

    Args:
        payload: parsed JSON payload of a pg dump command

    Returns:
        List of per-PG stat dictionaries

    Raises:
        CommandFailed: when the payload carries no pg_stats section
    """
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        pg_map = payload.get("pg_map")
        if isinstance(pg_map, dict) and "pg_stats" in pg_map:
            return pg_map["pg_stats"]
        if "pg_stats" in payload:
            return payload["pg_stats"]
    detail = sorted(payload) if isinstance(payload, dict) else repr(payload)
    raise CommandFailed(f"No pg_stats section found in pg dump payload: {detail}")


def fetch_pg_stats(rados_obj) -> list:
    """Fetch the per-PG stats via 'ceph pg dump pgs -f json'.

    'ceph pg dump' emits different JSON layouts across releases; the
    tolerant extraction keeps this working on all of them (see
    extract_pg_stats). When the primary command yields an unknown layout,
    the deprecated 'ceph pg dump_json pgs' variant is tried before giving
    up.

    Args:
        rados_obj: RadosOrchestrator instance (needs .client.exec_command)

    Returns:
        List of per-PG stat dictionaries
    """
    payload = run_json(rados_obj, "ceph pg dump pgs -f json")
    try:
        return extract_pg_stats(payload)
    except CommandFailed:
        log.warning(
            "Unexpected 'ceph pg dump pgs' payload (%s); falling back to "
            "'ceph pg dump_json pgs'",
            sorted(payload) if isinstance(payload, dict) else repr(payload),
        )
    return extract_pg_stats(run_json(rados_obj, "ceph pg dump_json pgs"))


def host_ok_to_stop_verdict(out: str, err: str, rc: int) -> bool:
    """Extract the verdict of 'ceph orch host ok-to-stop' from its output.

    The command reports its verdict in release dependent layouts:
        * human readable text: unsafe runs exit with a non-zero code and
          'Error EBUSY: unsafe to stop osd(s) ...' while safe runs print
          'It is presumed safe to stop host ...'
        * JSON: {"ok_to_stop": bool, "daemons": [...]}
    Both layouts are tolerated.

    Args:
        out: stdout of the command
        err: stderr of the command
        rc:  exit code of the command

    Returns:
        True when the host is safe to stop, False otherwise

    Raises:
        CommandFailed: when the verdict cannot be determined
    """
    try:
        payload = extract_json(out)
    except (CommandFailed, ValueError):
        payload = None
    if isinstance(payload, dict) and "ok_to_stop" in payload:
        return bool(payload["ok_to_stop"])

    combined = f"{out}\n{err}"
    if "EBUSY" in combined:
        return False
    if rc == 0 and ("presumed safe" in combined or "safe to stop" in combined):
        return True
    raise CommandFailed(
        f"Unable to determine the ok-to-stop verdict: rc={rc}, "
        f"out={out!r}, err={err!r}"
    )


@dataclass(frozen=True)
class OkToStopResult:
    """Immutable result of a 'ceph osd ok-to-stop' invocation."""

    ok_to_stop: bool
    osds: List[int]
    num_ok_pgs: int
    num_not_ok_pgs: int
    ok_become_degraded: List[str]
    bad_become_inactive: List[str]
    exit_code: int
    stderr: str

    @property
    def ok_set(self) -> Set[str]:
        """Set of PG ids that would degrade but stay above min_size."""
        return set(self.ok_become_degraded)

    @property
    def bad_set(self) -> Set[str]:
        """Set of PG ids that would go below min_size (offline)."""
        return set(self.bad_become_inactive)

    @property
    def failed(self) -> bool:
        """Whether the command exited with a non-zero code."""
        return self.exit_code != 0

    def __str__(self):
        """Return a human readable summary of the command result."""
        return (
            f"ok_to_stop: {self.ok_to_stop}\n"
            f"osds: {self.osds} (exit code {self.exit_code})\n"
            f"num_ok_pgs: {self.num_ok_pgs}\n"
            f"num_not_ok_pgs: {self.num_not_ok_pgs}\n"
            f"ok_become_degraded: {sorted(self.ok_become_degraded)}\n"
            f"bad_become_inactive: {sorted(self.bad_become_inactive)}\n"
            f"stderr: {self.stderr.strip()}"
        )


def execute_ok_to_stop(
    rados_obj, osd_ids: Sequence[int], max_value: Optional[int] = None
) -> OkToStopResult:
    """Run 'ceph osd ok-to-stop <ids> [--max N]' and return the parsed result.

    The result is validated for internal consistency before being returned:
        * the echoed 'osds' list must match the queried ids (a superset when
          --max grows the set: growth only ever adds OSDs)
        * num_ok_pgs / num_not_ok_pgs must not be smaller than the length of
          the respective lists (already degraded PGs are counted without
          being listed as becoming degraded)
        * ok_to_stop=true must come with exit code 0 and no EBUSY error
        * ok_to_stop=false must come with a non-zero exit code and an EBUSY
          error whose PG count matches num_not_ok_pgs

    Args:
        rados_obj: RadosOrchestrator instance (needs .client.exec_command)
        osd_ids:   OSD ids to query; the order is preserved on the command line
        max_value: optional value for the --max growth option

    Returns:
        OkToStopResult with the parsed verdict

    Raises:
        CommandFailed: when the output cannot be parsed as JSON
        AssertionError: when the result is not self consistent
    """
    ids = [int(osd) for osd in osd_ids]
    if not ids:
        raise CommandFailed("ceph osd ok-to-stop requires at least one OSD id")
    cmd = "ceph osd ok-to-stop " + " ".join(str(osd) for osd in ids)
    if max_value is not None:
        cmd += f" --max {max_value}"
    cmd += " -f json"
    out, err, rc = execute_raw(rados_obj, cmd)
    try:
        payload = extract_json(out)
    except (CommandFailed, ValueError) as parse_error:
        raise CommandFailed(
            f"Unable to parse the ok-to-stop output of '{cmd}': "
            f"out={out!r} err={err!r}"
        ) from parse_error

    result = OkToStopResult(
        ok_to_stop=bool(payload["ok_to_stop"]),
        osds=[int(osd) for osd in payload["osds"]],
        num_ok_pgs=int(payload["num_ok_pgs"]),
        num_not_ok_pgs=int(payload["num_not_ok_pgs"]),
        ok_become_degraded=[
            str(pgid) for pgid in payload.get("ok_become_degraded", [])
        ],
        bad_become_inactive=[
            str(pgid) for pgid in payload.get("bad_become_inactive", [])
        ],
        exit_code=rc,
        stderr=err or "",
    )
    log.info("ok-to-stop result:\n%s", result)
    _assert_self_consistency(result, ids, out, grown=max_value is not None)
    return result


def _assert_self_consistency(
    result: OkToStopResult, ids: List[int], output: str = "", grown: bool = False
) -> None:
    """Validate the internal consistency of a command result.

    The EBUSY verdict is looked for in both streams: the ceph CLI prints
    command errors on stderr, but interleaving them with the JSON on
    stdout is tolerated.

    Args:
        grown: the query used --max; the echoed set may then be a superset
               of the queried ids (growth only ever adds OSDs)
    """
    if grown:
        assert set(ids) <= set(result.osds), (
            f"ok-to-stop dropped queried OSD ids during --max growth: "
            f"queried {sorted(ids)}, got {result.osds}"
        )
    else:
        assert set(result.osds) == set(ids), (
            f"ok-to-stop echoed unexpected OSD ids: queried {sorted(ids)}, "
            f"got {result.osds}"
        )
    # The manager counts every evaluated PG that stays >= min_size, but the
    # become-* lists only carry PGs that would *transition*: PGs that are
    # already degraded (degraded cluster windows) are counted without being
    # listed, so on degraded clusters the counts may exceed the list
    # lengths. The reverse direction is never expected.
    assert result.num_ok_pgs >= len(result.ok_become_degraded), (
        f"num_ok_pgs ({result.num_ok_pgs}) is smaller than the length of "
        f"ok_become_degraded ({result.ok_become_degraded})"
    )
    assert result.num_not_ok_pgs >= len(result.bad_become_inactive), (
        f"num_not_ok_pgs ({result.num_not_ok_pgs}) is smaller than the "
        f"length of bad_become_inactive ({result.bad_become_inactive})"
    )
    if result.num_ok_pgs != len(result.ok_become_degraded) or (
        result.num_not_ok_pgs != len(result.bad_become_inactive)
    ):
        log.info(
            "ok-to-stop counts exceed the listed PGs (already degraded PGs "
            "are counted but not listed as becoming degraded): num_ok_pgs=%d "
            "(%d listed), num_not_ok_pgs=%d (%d listed)",
            result.num_ok_pgs,
            len(result.ok_become_degraded),
            result.num_not_ok_pgs,
            len(result.bad_become_inactive),
        )
    error_text = f"{result.stderr}\n{output}"
    if result.ok_to_stop:
        assert result.exit_code == 0, (
            f"ok_to_stop=true but the command exited with {result.exit_code}: "
            f"{result.stderr!r}"
        )
        assert "EBUSY" not in error_text, (
            f"ok_to_stop=true but the command reported an error: " f"{error_text!r}"
        )
        return

    assert result.exit_code != 0, (
        "ok_to_stop=false but the command exited with 0; the verdict must be "
        "reflected in the exit code as well"
    )
    assert "EBUSY" in error_text and "unsafe to stop osd(s)" in error_text, (
        f"ok_to_stop=false but neither stream carries the EBUSY verdict: "
        f"{error_text!r}"
    )
    match = EBUSY_ERROR_PATTERN.search(error_text)
    assert match, f"Unable to parse the offline PG count from: {error_text!r}"
    assert int(match.group(1)) == result.num_not_ok_pgs, (
        f"The EBUSY error reports {match.group(1)} offline PGs while the JSON "
        f"verdict reports {result.num_not_ok_pgs}"
    )


class OkToStopSnapshot:
    """Client side oracle built from 'ceph osd dump' and 'ceph pg dump'.

    Mirrors the evaluation performed by DaemonServer::_check_offlines_pgs():
    a PG is evaluated only when at least one of its acting OSDs is part of the
    checked set, it is expected under 'bad_become_inactive' when the
    surviving acting members would drop below the pool's min_size and under
    'ok_become_degraded' otherwise.
    """

    def __init__(self, pool_props: Dict[int, dict], pg_stats: Dict[str, dict]):
        # pool id -> {"name": str, "size": int, "min_size": int}
        self.pool_props = pool_props
        # pgid -> {"acting": set<int>, "up": set<int>, "state": str}
        self.pg_stats = pg_stats

    @classmethod
    def build(cls, rados_obj) -> "OkToStopSnapshot":
        """Build a snapshot from the current cluster state."""
        osd_dump = run_json(rados_obj, "ceph osd dump -f json")
        pool_props = {}
        for pool in osd_dump.get("pools", []):
            pool_props[int(pool["pool"])] = {
                "name": pool["pool_name"],
                "size": int(pool["size"]),
                "min_size": int(pool["min_size"]),
            }
        pg_stats = {}
        for pg in fetch_pg_stats(rados_obj):
            pg_stats[str(pg["pgid"])] = {
                "acting": {
                    int(osd)
                    for osd in pg["acting"]
                    if 0 <= int(osd) < UNKNOWN_OSD_PLACEHOLDER
                },
                "up": {
                    int(osd)
                    for osd in pg.get("up", [])
                    if 0 <= int(osd) < UNKNOWN_OSD_PLACEHOLDER
                },
                "state": str(pg.get("state", "")),
            }
        snapshot = cls(pool_props, pg_stats)
        log.debug(
            "Built ok-to-stop oracle for %d pools and %d PGs",
            len(pool_props),
            len(pg_stats),
        )
        return snapshot

    def pool_id(self, pool_name: str) -> Optional[int]:
        """Return the id of the given pool, None when absent."""
        for pool_id, props in self.pool_props.items():
            if props["name"] == pool_name:
                return pool_id
        return None

    def pool_info(self, pool_name: str) -> dict:
        """Return {"name": .., "size": .., "min_size": ..} of the given pool."""
        pool_id = self.pool_id(pool_name)
        if pool_id is None:
            raise CommandFailed(f"Pool {pool_name} not found in ceph osd dump")
        return self.pool_props[pool_id]

    @staticmethod
    def _pg_sort_key(pgid: str) -> int:
        try:
            return int(pgid.split(".")[-1], 16)
        except ValueError:
            return int(pgid.split(".")[-1])

    def pool_pgids(self, pool_name: str) -> List[str]:
        """Return the PG ids of the given pool in ascending PG number order."""
        pool_id = self.pool_id(pool_name)
        if pool_id is None:
            raise CommandFailed(f"Pool {pool_name} not found in ceph osd dump")
        prefix = f"{pool_id}."
        pgids = [pgid for pgid in self.pg_stats if pgid.startswith(prefix)]
        return sorted(pgids, key=self._pg_sort_key)

    def pg_acting(self, pgid: str) -> Set[int]:
        """Return the acting set of the given PG."""
        return set(self.pg_stats[pgid]["acting"])

    def pg_up(self, pgid: str) -> Set[int]:
        """Return the up set of the given PG."""
        return set(self.pg_stats[pgid]["up"])

    def pg_state(self, pgid: str) -> str:
        """Return the state string of the given PG."""
        return self.pg_stats[pgid]["state"]

    def pool_osds(self, pool_name: str) -> Set[int]:
        """Return every OSD serving at least one PG of the given pool."""
        osds: Set[int] = set()
        for pgid in self.pool_pgids(pool_name):
            osds |= self.pg_acting(pgid)
        return osds

    def is_uncertain(self, pgid: str) -> bool:
        """Whether the PG state allows avail_no_missing to differ from acting."""
        state = self.pg_state(pgid).lower()
        return any(marker in state for marker in UNCERTAIN_STATE_MARKERS)

    def evaluate(self, osd_ids: Sequence[int]) -> Tuple[Set[str], Set[str]]:
        """Predict ok-to-stop's classification of every PG.

        Args:
            osd_ids: the OSD ids that would be stopped

        Returns:
            Tuple of (ok_become_degraded pgids, bad_become_inactive pgids)
        """
        checked = {int(osd) for osd in osd_ids}
        ok_pgs: Set[str] = set()
        bad_pgs: Set[str] = set()
        for pgid, pg in self.pg_stats.items():
            if not (pg["acting"] & checked):
                # The PG is not evaluated by ok-to-stop at all
                continue
            pool_id = int(pgid.split(".")[0])
            min_size = self.pool_props.get(pool_id, {}).get("min_size", 2)
            survivors = len(pg["acting"] - checked)
            if survivors >= min_size:
                ok_pgs.add(pgid)
            else:
                bad_pgs.add(pgid)
        return ok_pgs, bad_pgs


def _compare_with_oracle(
    result: OkToStopResult, snapshot: OkToStopSnapshot, osd_ids: Sequence[int]
) -> None:
    """Assert that a command result matches the snapshot based oracle."""
    checked = {int(osd) for osd in osd_ids}
    expected_ok, expected_bad = snapshot.evaluate(checked)

    # 1) Every reported PG must actually be evaluated (acting intersected with
    #    the checked set); the 9.1 regression made PGs disappear from the
    #    report instead.
    for pgid in result.ok_set | result.bad_set:
        pg = snapshot.pg_stats.get(pgid)
        assert pg is not None, (
            f"PG {pgid} reported by ok-to-stop is missing from the PG dump "
            f"snapshot - the PG map drifted"
        )
        assert pg["acting"] & checked, (
            f"PG {pgid} was reported by ok-to-stop although none of its "
            f"acting OSDs {sorted(pg['acting'])} is part of the checked set "
            f"{sorted(checked)}; the PG must have been skipped"
        )

    # 2) A PG that would certainly drop below min_size must never be reported
    #    as safe.  This is exactly the direction broken by the 9.1 regression:
    #    the PG was silently skipped and the verdict was 'ok'.
    for pgid in expected_bad:
        assert pgid in result.bad_set, (
            f"PG {pgid} would go below min_size when stopping {sorted(checked)} "
            f"but is missing from bad_become_inactive - regression of "
            f"IBMCEPH-23179.\n{result}"
        )

    # 3) For PGs whose state allows an exact prediction the classification
    #    must match the oracle in both directions.  PGs in uncertain states
    #    (degraded, recovering, ...) are skipped because the manager
    #    evaluates them on avail_no_missing which cannot be derived from the
    #    PG dump.
    certain_expected_ok = {
        pgid for pgid in expected_ok if not snapshot.is_uncertain(pgid)
    }
    certain_expected_bad = {
        pgid for pgid in expected_bad if not snapshot.is_uncertain(pgid)
    }
    certain_result_ok = {
        pgid for pgid in result.ok_set if not snapshot.is_uncertain(pgid)
    }
    certain_result_bad = {
        pgid for pgid in result.bad_set if not snapshot.is_uncertain(pgid)
    }
    assert certain_expected_ok == certain_result_ok, (
        f"ok_become_degraded mismatch when stopping {sorted(checked)}: "
        f"expected {sorted(certain_expected_ok)}, "
        f"got {sorted(certain_result_ok)}.\n{result}"
    )
    assert certain_expected_bad == certain_result_bad, (
        f"bad_become_inactive mismatch when stopping {sorted(checked)}: "
        f"expected {sorted(certain_expected_bad)}, "
        f"got {sorted(certain_result_bad)}.\n{result}"
    )


def verify_ok_to_stop(
    rados_obj,
    osd_ids: Sequence[int],
    snapshot: Optional[OkToStopSnapshot] = None,
    expect_safe: Optional[bool] = None,
) -> Tuple[OkToStopResult, OkToStopSnapshot]:
    """Run ok-to-stop and verify the result against the oracle.

    Args:
        rados_obj: RadosOrchestrator instance (needs .client.exec_command)
        osd_ids:   OSD ids to check; the order is preserved on the command line
        snapshot:  reusable oracle snapshot; rebuilt automatically when the
                   first comparison fails (the PG map may have drifted)
        expect_safe: when set, the overall verdict must match this expectation

    Returns:
        Tuple of the verified OkToStopResult and the snapshot used, so callers
        can reuse a refreshed snapshot for subsequent verifications.

    Raises:
        AssertionError: when the result is not self consistent, does not match
                        the oracle or violates the expected verdict
    """
    result = execute_ok_to_stop(rados_obj, osd_ids)
    snap = snapshot if snapshot is not None else OkToStopSnapshot.build(rados_obj)
    try:
        _compare_with_oracle(result, snap, osd_ids)
    except AssertionError:
        log.warning(
            "Oracle mismatch - refreshing the PG dump and retrying the "
            "verification once before failing"
        )
        snap = OkToStopSnapshot.build(rados_obj)
        result = execute_ok_to_stop(rados_obj, osd_ids)
        _compare_with_oracle(result, snap, osd_ids)

    if expect_safe is not None:
        assert result.ok_to_stop == expect_safe, (
            f"ok-to-stop for {sorted(int(osd) for osd in osd_ids)} returned "
            f"ok_to_stop={result.ok_to_stop}, expected {expect_safe}.\n{result}"
        )
    return result, snap


def build_permutations(
    osd_ids: Sequence[int],
    max_permutations: Optional[int] = None,
    seed: int = 1234,
) -> List[List[int]]:
    """Return alternative argument orders for the given OSD ids.

    All permutations are returned when they fit within ``max_permutations``
    (default 6); otherwise a deterministic random selection that always
    includes the reversed order is returned.  The original order is never
    part of the result.
    """
    ids = [int(osd) for osd in osd_ids]
    if len(ids) < 2:
        return []
    if max_permutations is None:
        max_permutations = 6

    total = 1
    for factor in range(2, len(ids) + 1):
        total *= factor
    if total - 1 <= max_permutations:
        return [list(order) for order in permutations(ids) if list(order) != ids]

    rng = random.Random(seed)
    selected = [list(reversed(ids))]
    while len(selected) < max_permutations:
        order = list(rng.sample(ids, len(ids)))
        if order != ids and order not in selected:
            selected.append(order)
    return selected


def verify_permutation_invariance(
    rados_obj,
    osd_ids: Sequence[int],
    max_permutations: Optional[int] = None,
    seed: int = 1234,
    base_result: Optional[OkToStopResult] = None,
) -> OkToStopResult:
    """The verdict must not depend on the order of the OSD arguments.

    The regression fixed by IBMCEPH-23179 made the PG evaluation depend on
    the acting set order; running the same checked set in several argument
    orders guards the whole chain (CLI -> mgr -> DaemonServer).

    Args:
        rados_obj: RadosOrchestrator instance (needs .client.exec_command)
        osd_ids:   OSD ids to check
        max_permutations: maximum number of alternative orders to probe
        seed:      seed for the deterministic order selection
        base_result: already verified result for ``osd_ids``; when omitted the
                     command is executed once to establish the base line

    Returns:
        The base line OkToStopResult for the given order
    """
    base = (
        base_result
        if base_result is not None
        else execute_ok_to_stop(rados_obj, osd_ids)
    )
    base_signature = (
        base.ok_to_stop,
        base.failed,
        frozenset(base.ok_set),
        frozenset(base.bad_set),
    )
    for order in build_permutations(osd_ids, max_permutations, seed):
        result = execute_ok_to_stop(rados_obj, order)
        signature = (
            result.ok_to_stop,
            result.failed,
            frozenset(result.ok_set),
            frozenset(result.bad_set),
        )
        assert signature == base_signature, (
            f"The ok-to-stop verdict changed with the argument order.\n"
            f"Order {sorted(int(osd) for osd in osd_ids)}:\n{base}\n"
            f"Order {order}:\n{result}"
        )
    return base


def random_combinations(
    osd_ids,
    sizes: Sequence[int] = (1, 2, 3),
    count: int = 6,
    seed: int = 1234,
) -> List[List[int]]:
    """Return deterministic random OSD combinations for extended checks.

    Args:
        osd_ids: pool of OSD ids to combine
        sizes:   allowed combination sizes
        count:   number of combinations to return
        seed:    seed for the deterministic selection

    Returns:
        List of unique, sorted OSD id combinations
    """
    ids = sorted({int(osd) for osd in osd_ids})
    rng = random.Random(seed)
    combinations, seen = [], set()
    for _ in range(count * 10):
        if len(combinations) >= count:
            break
        size = rng.choice(sizes)
        if size > len(ids):
            continue
        combo = tuple(sorted(rng.sample(ids, size)))
        if combo in seen:
            continue
        seen.add(combo)
        combinations.append(list(combo))
    return combinations
