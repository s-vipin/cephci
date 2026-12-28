"""
IBMCEPH-21964/21965: Balanced read + EIO -> OSD crash (rep_repair_primary_object).

21964: balanced READ on a replicated pool hitting an EIO-injected non-primary
replica crashes the pre-fix OSD with FAILED ceph_assert(is_primary()).
21965: balanced SPARSE_READ on an EC pool hitting an EIO-injected shard
crashes via the do_sparse_read path.
FIXED (21.1.1-14+): OSD replies -EAGAIN, client retries via primary.
Refs: tracker.ceph.com/issues/76957, tracker.ceph.com/issues/79319,
PR #70909 (fix), umbrella backport PRs #73995/#73996.
"""

import json
import time

from ceph.ceph_admin import CephAdmin
from ceph.rados.core_workflows import RadosOrchestrator
from utility.log import Log

log = Log(__name__)

CC_READ = (
    "#include <rados/librados.hpp>\n#include <iostream>\n"
    "int main(int a,char**v){librados::Rados c;"
    'c.init2("client.admin","ceph",0);c.conf_read_file(nullptr);c.connect();\n'
    "librados::IoCtx io;c.ioctx_create(v[1],io);\n"
    "librados::ObjectReadOperation rop;librados::bufferlist bl;int rv=-999;\n"
    "rop.read(0,4096,&bl,&rv);\n"
    "librados::AioCompletion*a=librados::Rados::aio_create_completion();\n"
    "int r=io.aio_operate(v[2],a,&rop,librados::OPERATION_BALANCE_READS,&bl);\n"
    "if(r>=0){a->wait_for_complete();r=a->get_return_value();}\n"
    'std::cout<<"read rc="<<r<<" len="<<bl.length()<<std::endl;\n'
    "a->release();io.close();c.shutdown();return 0;}\n"
)

CC_SPARSE = (
    "#include <rados/librados.hpp>\n#include <iostream>\n#include <map>\n"
    "int main(int a,char**v){librados::Rados c;"
    'c.init2("client.admin","ceph",0);c.conf_read_file(nullptr);c.connect();\n'
    "librados::IoCtx io;c.ioctx_create(v[1],io);\n"
    "librados::ObjectReadOperation rop;std::map<uint64_t,uint64_t> ext;\n"
    "librados::bufferlist bl;int rv=-999;\n"
    "rop.sparse_read(0,2,&ext,&bl,&rv);\n"
    "librados::AioCompletion*a=librados::Rados::aio_create_completion();\n"
    "int r=io.aio_operate(v[2],a,&rop,librados::OPERATION_BALANCE_READS,&bl);\n"
    "if(r>=0){a->wait_for_complete();r=a->get_return_value();}\n"
    'std::cout<<"sparse rc="<<r<<" ext="<<ext.size()<<" len="'
    "<<bl.length()<<std::endl;\n"
    "a->release();io.close();c.shutdown();return 0;}\n"
)


def get_up_osds(cephadm):
    rc, out = cephadm.shell(args=["ceph", "osd", "stat", "--format=json"])
    return json.loads(out).get("num_up_osds", 0)


def compile_run(client, src, name, args):
    client.exec_command(cmd=f"cat > /tmp/{name}.cc << 'E'\n{src}\nE", check_ec=False)
    client.exec_command(
        cmd=f"g++ -std=c++17 -O2 -o /tmp/{name} /tmp/{name}.cc -lrados 2>&1",
        check_ec=False,
    )
    rc, out = client.exec_command(cmd=f"/tmp/{name} {args} 2>&1", check_ec=False)
    return out.read().decode() if hasattr(out, "read") else str(out)


def run(ceph_cluster, **kw):
    """Test balanced-read EIO crash (21964) and sparse-read EIO (21965)."""
    log.info(run.__doc__)
    config = kw.get("config", {})
    cephadm = CephAdmin(cluster=ceph_cluster, **config)
    rados_obj = RadosOrchestrator(node=cephadm)
    client = ceph_cluster.get_nodes(role="client")[0]
    repl_pool = config.get("repl_pool_name", "bug21964_repl")
    ec_pool = config.get("ec_pool_name", "bug21965_ec")
    ec_prof = config.get("ec_profile_name", "bug21965_prof")
    pools = []
    total_fail = 0
    try:
        rados_obj.change_configuration_on_cluster(
            "bluestore_debug_inject_read_err", "true"
        )
        up_start = get_up_osds(cephadm)
        log.info("OSDs up before: %s", up_start)
        log.info("--- 21964: replicated balanced read ---")
        if rados_obj.create_pool(pool_name=repl_pool, pg_num=8):
            pools.append(repl_pool)
            rados_obj.change_pool_properties(
                pool_name=repl_pool, **{"size": 3, "min_size": 2}
            )
            time.sleep(8)
            client.exec_command(
                cmd=f"dd if=/dev/urandom of=/tmp/s.bin bs=4k count=1 2>/dev/null; rados -p {repl_pool} put tobj /tmp/s.bin",
                check_ec=False,
            )
            time.sleep(3)
            rc, out = cephadm.shell(
                args=["ceph", "osd", "map", repl_pool, "tobj", "--format=json"]
            )
            acting = json.loads(out).get("acting", [])
            reps = acting[1:] if len(acting) > 1 else []
            log.info("acting=%s replicas=%s", acting, reps)
            if reps:
                for o in reps:
                    cephadm.shell(
                        args=[
                            "ceph",
                            "tell",
                            f"osd.{o}",
                            "injectdataerr",
                            repl_pool,
                            "tobj",
                        ]
                    )
                out = compile_run(client, CC_READ, "br", f"{repl_pool} tobj")
                log.info("balanced read: %s", out)
                time.sleep(8)
                up_now = get_up_osds(cephadm)
                if up_now < up_start:
                    log.error("21964 REPRODUCED: OSD crash %s->%s", up_start, up_now)
                    total_fail += 1
                    up_start = up_now
                else:
                    log.info("21964: no crash - fix working")
        log.info("--- 21965: EC sparse read ---")
        if rados_obj.create_erasure_pool(
            pool_name=ec_pool,
            profile_name=ec_prof,
            k=2,
            m=1,
            plugin="jerasure",
            technique="reed_sol_van",
            enable_fast_ec_features=True,
            pg_num=8,
            pgp_num=8,
        ):
            pools.append(ec_pool)
            rados_obj.change_pool_properties(
                pool_name=ec_pool, enable_ec_overwrites=True
            )
            time.sleep(8)
            client.exec_command(
                cmd=f"dd if=/dev/urandom of=/tmp/s64.bin bs=64k count=1 2>/dev/null; rados -p {ec_pool} put eobj /tmp/s64.bin",
                check_ec=False,
            )
            time.sleep(3)
            rc, out = cephadm.shell(
                args=["ceph", "osd", "map", ec_pool, "eobj", "--format=json"]
            )
            ec_acting = json.loads(out).get("acting", [])
            shard0 = ec_acting[0] if ec_acting else None
            log.info("EC acting=%s shard0=%s", ec_acting, shard0)
            if shard0 is not None:
                cephadm.shell(
                    args=[
                        "ceph",
                        "tell",
                        f"osd.{shard0}",
                        "injectdataerr",
                        ec_pool,
                        "eobj",
                        "0",
                    ]
                )
                out = compile_run(client, CC_SPARSE, "sr", f"{ec_pool} eobj")
                log.info("sparse read: %s", out)
                time.sleep(8)
                up_end = get_up_osds(cephadm)
                if up_end < up_start:
                    log.error("21965 REPRODUCED: OSD crash %s->%s", up_start, up_end)
                    total_fail += 1
                else:
                    log.info("21965: no crash - fix working")
        log.info("RESULTS: %s crash(es)", total_fail)
        return 1 if total_fail else 0
    except Exception as e:
        log.error("Exception: %s", str(e))
        return 1
    finally:
        try:
            rados_obj.change_configuration_on_cluster(
                "bluestore_debug_inject_read_err", "false"
            )
        except Exception:
            pass
        for p in pools:
            try:
                rados_obj.delete_pool(pool_name=p)
            except Exception:
                pass
        try:
            rados_obj.erasure_profile_delete(ec_prof)
        except Exception:
            pass
