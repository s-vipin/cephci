"""
IBMCEPH-21941: Fast EC same-page two-write data corruption.

A single OSD op with two non-adjacent writes into the same 4K shard page,
where the gap has nothing to read (past old EOF or above a same-op truncate),
silently zeroes the LOWER extent via pad_and_rebuild_to_ec_align().
PRE-FIX: triggers corrupt, controls pass. FIXED (21.1.1-14+): all pass.
Refs: tracker.ceph.com/issues/80963, PR #72139, backport PR #73835
"""

import time

from ceph.ceph_admin import CephAdmin
from ceph.rados.core_workflows import RadosOrchestrator
from utility.log import Log

log = Log(__name__)


def run(ceph_cluster, **kw):
    """Test for silent EC data corruption via same-page two-write pattern."""
    log.info(run.__doc__)
    config = kw.get("config", {})
    cephadm = CephAdmin(cluster=ceph_cluster, **config)
    rados_obj = RadosOrchestrator(node=cephadm)
    client = ceph_cluster.get_nodes(role="client")[0]

    ec_k = config.get("ec_k", 2)
    ec_m = config.get("ec_m", 1)
    ec_pool = config.get("ec_pool_name", "ec_bug_21941_data")
    meta_pool = config.get("meta_pool_name", "ec_bug_21941_meta")
    profile = config.get("profile_name", "ec_bug_21941_prof")
    pools_created = []
    try:
        log.info("Creating EC pool k=%s m=%s with Fast EC...", ec_k, ec_m)
        if not rados_obj.create_erasure_pool(
            pool_name=ec_pool,
            profile_name=profile,
            k=ec_k,
            m=ec_m,
            plugin="jerasure",
            technique="reed_sol_van",
            enable_fast_ec_features=True,
            pg_num=8,
            pgp_num=8,
            app_name="rbd",
        ):
            return 1
        pools_created.append(ec_pool)
        rados_obj.change_pool_properties(pool_name=ec_pool, enable_ec_overwrites=True)
        if not rados_obj.create_pool(pool_name=meta_pool, pg_num=8):
            return 1
        pools_created.append(meta_pool)
        time.sleep(10)

        # Execute test script on client node
        script = build_test_script(ec_pool, meta_pool)
        client.exec_command(
            cmd=f"cat > /tmp/ec_bug_21941.py << 'ENDSCRIPT'\n{script}\nENDSCRIPT",
            check_ec=False,
        )
        rc, out = client.exec_command(
            cmd="python3 /tmp/ec_bug_21941.py 2>&1", check_ec=False
        )
        output = out.read().decode() if hasattr(out, "read") else str(out)
        log.info("Test output:\n%s", output)

        total_pass = total_fail = 0
        for line in output.splitlines():
            if line.startswith("PASS"):
                log.info("  %s", line)
                total_pass += 1
            elif line.startswith("FAIL"):
                log.error("  %s", line)
                total_fail += 1

        log.info("RESULTS: %s PASS, %s FAIL", total_pass, total_fail)
        if total_fail > 0:
            log.error(
                "IBMCEPH-21941 REPRODUCED: %s pattern(s) corrupted. "
                "Fix NOT present.",
                total_fail,
            )
            return 1
        log.info("IBMCEPH-21941 VERIFIED FIXED: all %s patterns pass.", total_pass)
        return 0

    except Exception as e:
        log.error("Exception: %s", str(e))
        return 1
    finally:
        for pool in pools_created:
            try:
                rados_obj.delete_pool(pool_name=pool)
            except Exception:
                pass
        try:
            rados_obj.erasure_profile_delete(profile)
        except Exception:
            pass


def build_test_script(ec_pool, meta_pool):
    """Generate the Python test script to run on the client node."""
    return f"""import rados, rbd, sys, time
cluster = rados.Rados(conffile="/etc/ceph/ceph.conf", name="client.admin")
cluster.connect()
ioctx = cluster.open_ioctx("{ec_pool}")
AA = b"\\xAA"*512; BB = b"\\xBB"*512; P55 = b"\\x55"*512
EE = b"\\xEE"*512; W11 = b"\\x11"*200; W22 = b"\\x22"*300
P55_2K = b"\\x55"*2048; P55_4K = b"\\x55"*4096; Z512 = b"\\x00"*512

def check(data, off, length, expected, label):
    if len(data) < off + length:
        print(f"CORRUPT {{label}}: short read"); return False
    actual = data[off:off+length]
    ok = (actual == expected)
    print(f"  {{'OK' if ok else 'CORRUPT'}} {{label}}")
    return ok

def report(name, checks):
    if all(checks):
        print(f"PASS {{name}}"); return 0
    print(f"FAIL {{name}}"); return 1

def cleanup(suffixes):
    for s in suffixes:
        try: ioctx.remove(f"bug_{{s}}")
        except: pass

# TRIGGER 1: create2 - two writes past EOF in ONE op
cleanup(["create2"])
op = rados.WriteOp(); op.write(AA, 0); op.write(BB, 1024)
ioctx.operate_write_op(op, "bug_create2")
d = ioctx.read("bug_create2", 2048, 0)
r1 = report("librados_create2", [
    check(d, 0, 512, AA, "lower"), check(d, 512, 512, Z512, "gap"),
    check(d, 1024, 512, BB, "upper")])

# TRIGGER 2: create2b - different offsets, same page
cleanup(["create2b"])
op = rados.WriteOp(); op.write(W11, 100); op.write(W22, 1000)
ioctx.operate_write_op(op, "bug_create2b")
d = ioctx.read("bug_create2b", 2048, 0)
r2 = report("librados_create2b", [
    check(d, 0, 100, b"\\x00"*100, "head"),
    check(d, 100, 200, W11, "lower"),
    check(d, 300, 700, b"\\x00"*700, "gap"),
    check(d, 1000, 300, W22, "upper")])

# TRIGGER 3: trunc - truncate + write above it in ONE op
cleanup(["trunc"])
ioctx.write_full(P55_2K, "bug_trunc"); time.sleep(0.5)
op = rados.WriteOp(); op.truncate(512); op.write(EE, 1024)
ioctx.operate_write_op(op, "bug_trunc")
d = ioctx.read("bug_trunc", 2048, 0)
r3 = report("librados_trunc", [
    check(d, 0, 512, P55, "kept-by-trunc"),
    check(d, 512, 512, Z512, "gap"), check(d, 1024, 512, EE, "upper")])

# CONTROL 1: sep2 - two separate ops
cleanup(["sep2"])
ioctx.write(AA, "bug_sep2"); ioctx.write(BB, "bug_sep2")
d = ioctx.read("bug_sep2", 2048, 0)
r4 = report("control_sep2", [
    check(d, 0, 512, AA, "lower"), check(d, 1024, 512, BB, "upper")])

# CONTROL 2: prefill2 - page pre-filled
cleanup(["prefill2"])
ioctx.write_full(P55_4K, "bug_prefill2"); time.sleep(0.5)
op = rados.WriteOp(); op.write(AA, 0); op.write(BB, 1024)
ioctx.operate_write_op(op, "bug_prefill2")
d = ioctx.read("bug_prefill2", 8192, 0)
r5 = report("control_prefill2", [
    check(d, 0, 512, AA, "lower"), check(d, 512, 512, P55, "gap-prefilled"),
    check(d, 1024, 512, BB, "upper")])
cleanup(["create2", "create2b", "trunc", "sep2", "prefill2"])

# TRIGGER 4: librbd copy-up with gap
PP = b"\\x50"*512
mi = cluster.open_ioctx("{meta_pool}")
inst = rbd.RBD()

def rbd_attempt(num, woff, label):
    parent = f"bug_p{{num}}"; clone = f"bug_c{{num}}"
    for n in (parent, clone):
        try: inst.remove(mi, n)
        except rbd.ImageNotFound: pass
    inst.create(mi, parent, 4096, old_format=False,
                features=rbd.RBD_FEATURE_LAYERING, data_pool="{ec_pool}")
    img = rbd.Image(mi, parent)
    img.write(PP, 0); img.create_snap("s1"); img.protect_snap("s1"); img.close()
    inst.clone(mi, parent, "s1", mi, clone,
               features=rbd.RBD_FEATURE_LAYERING, data_pool="{ec_pool}")
    c = rbd.Image(mi, clone)
    c.write(BB, woff)
    lo = bytes(c.read(0, 512)); up = bytes(c.read(woff, 512))
    c.close()
    ok = (lo == PP and up == BB)
    print(f"{{'PASS' if ok else 'FAIL'}} {{label}}: "
          f"copyup={{'OK' if lo==PP else 'CORRUPT '+lo[:4].hex()}} "
          f"user={{'OK' if up==BB else 'CORRUPT'}}")
    try: inst.remove(mi, clone)
    except: pass
    try:
        img = rbd.Image(mi, parent)
        img.unprotect_snap("s1"); img.remove_snap("s1"); img.close()
        inst.remove(mi, parent)
    except: pass
    return 0 if ok else 1

r6 = rbd_attempt(0, 1024, "librbd_copyup_gap")
r7 = rbd_attempt(1, 512, "librbd_copyup_adjacent_control")
total_fail = r1+r2+r3+r4+r5+r6+r7
print(f"\\nTOTAL_FAIL={{total_fail}}")
cluster.shutdown()
sys.exit(1 if total_fail > 0 else 0)
"""
