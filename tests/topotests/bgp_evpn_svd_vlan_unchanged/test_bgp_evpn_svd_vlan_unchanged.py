#!/usr/bin/env python
# SPDX-License-Identifier: ISC

#
# Copyright (c) 2026 by
# Raul Saura <raul@cloudquarter.io>
#

"""
test_bgp_evpn_svd_vlan_unchanged.py

Check that a change to the VLAN table of a single VXLAN device leaves alone
every VNI whose VLAN did not change.

The kernel reports the whole VLAN-VNI table of the device on every change to
it. zebra treated every VNI already in its table as one whose access VLAN had
changed: each L3VNI was taken down and brought up again (an L3VNI DEL and an
L3VNI ADD to bgpd, which withdraws and re-advertises the VRF's type-5 routes
and unimports and re-imports its EVPN routes), and each L2VNI was announced
again after its local MACs and neighbours were flushed.

zebra counts the VNI notifications it sends to bgpd, so the test reads those
counters: adding and removing a VLAN and a VNI on the device must move them
for that VNI only.

r1 is a VTEP with one VXLAN device (vxlan0, external, VNI filter) on a
VLAN-aware bridge: L3VNI 100 on VLAN 100 for vrf-a, and L2VNI 200 on VLAN 200.
Each VNI is mapped to the VLAN of the same number, and zebra must show it.

Topology:

    +----+  s1
    | r1 |------
    +----+
"""

import json
import os
import platform
import sys

import pytest

CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))

# pylint: disable=C0413
from lib import topotest
from lib.common_config import step
from lib.topogen import Topogen, get_topogen
from lib.topolog import logger

pytestmark = [pytest.mark.bgpd]

VRF = "vrf-a"
L3VNI = 100
L2VNI = 200
NEW_VNI = 300


def build_topo(tgen):
    "Build function"

    tgen.add_router("r1")
    switch = tgen.add_switch("s1")
    switch.add_link(tgen.gears["r1"])


def _map_vni(router, vni):
    "Map VLAN <vni> to VNI <vni> on vxlan0, one command per kernel notification."

    for command in [
        "bridge vlan add dev vxlan0 vid {}".format(vni),
        "bridge vni add dev vxlan0 vni {}".format(vni),
        "bridge vlan add dev vxlan0 vid {0} tunnel_info id {0}".format(vni),
    ]:
        logger.info("%s: %s", router.name, command)
        router.cmd_raises(command)


def _unmap_vni(router, vni):
    for command in [
        "bridge vlan del dev vxlan0 vid {}".format(vni),
        "bridge vni delete dev vxlan0 vni {}".format(vni),
    ]:
        logger.info("%s: %s", router.name, command)
        router.cmd_raises(command)


def setup_module(mod):
    "Sets up the pytest environment"

    tgen = Topogen(build_topo, mod.__name__)
    tgen.start_topology()

    krel = platform.release()
    if topotest.version_cmp(krel, "5.18") < 0:
        pytest.skip(
            'VXLAN VNI filtering requires kernel >= 5.18, found "{}"'.format(krel)
        )

    r1 = tgen.gears["r1"]
    for command in [
        "ip link add {} type vrf table 1001".format(VRF),
        "ip link set dev {} up".format(VRF),
        "ip link add name br0 type bridge stp_state 0 vlan_filtering 1 "
        "vlan_default_pvid 0",
        "ip link set dev br0 up",
        "ip link add name vxlan0 type vxlan dstport 4789 local 192.168.100.1 "
        "nolearning external vnifilter",
        "ip link set dev vxlan0 master br0",
        "ip link set dev vxlan0 type bridge_slave vlan_tunnel on "
        "neigh_suppress on learning off",
        "ip link set dev vxlan0 up",
    ]:
        logger.info("r1: %s", command)
        r1.cmd_raises(command)

    _map_vni(r1, L3VNI)
    _map_vni(r1, L2VNI)
    for command in [
        "bridge vlan add dev br0 vid {} self".format(L3VNI),
        "ip link add link br0 name br0.{0} type vlan id {0}".format(L3VNI),
        "ip link set dev br0.{} master {}".format(L3VNI, VRF),
        "ip link set dev br0.{} up".format(L3VNI),
    ]:
        logger.info("r1: %s", command)
        r1.cmd_raises(command)

    for rname, router in tgen.routers().items():
        router.load_frr_config(os.path.join(CWD, "{}/frr.conf".format(rname)))
    tgen.start_router()


def teardown_module(_mod):
    "Teardown the pytest environment"

    tgen = get_topogen()
    tgen.stop_topology()


def _l3vni_state(router):
    output = json.loads(router.vtysh_cmd("show evpn vni {} json".format(L3VNI)) or "{}")
    return output.get("state")


def _zebra_vnis(router):
    "Return the VNIs zebra holds with the VLAN it records for each."

    output = json.loads(router.vtysh_cmd("show evpn vni json") or "{}")
    return {int(vni): entry.get("vlan") for vni, entry in output.items()}


def _notifications(router):
    "Return what zebra sent to bgpd: (L3VNI add, L3VNI delete, VNI add, VNI delete)."

    output = json.loads(router.vtysh_cmd("show zebra client json") or "{}")
    counts = [0, 0, 0, 0]
    for client in output.get("bgp", []):
        evpn = client.get("evpn", {})
        counts[0] += evpn.get("l3vni", {}).get("add", 0)
        counts[1] += evpn.get("l3vni", {}).get("delete", 0)
        counts[2] += evpn.get("vni", {}).get("add", 0)
        counts[3] += evpn.get("vni", {}).get("delete", 0)
    return tuple(counts)


def _wait_for(router, check, expected, what):
    _, result = topotest.run_and_expect(check, expected, count=30, wait=1)
    assert result == expected, "{} {}: expected {}, got {}\n{}\n{}".format(
        router.name,
        what,
        expected,
        result,
        router.vtysh_cmd("show evpn vni"),
        router.vtysh_cmd("show zebra client"),
    )


def _settled_notifications(router):
    "Return the counters once two readings a second apart agree."

    seen = []

    def _same_twice():
        seen.append(_notifications(router))
        return len(seen) > 1 and seen[-1] == seen[-2]

    _wait_for(router, _same_twice, True, "settled VNI notifications")
    return seen[-1]


def test_vlan_table_change_leaves_other_vnis_alone():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    step("L3VNI {} is up and zebra holds L2VNI {}".format(L3VNI, L2VNI))
    _wait_for(r1, lambda: _l3vni_state(r1), "Up", "L3VNI state")
    _wait_for(r1, lambda: _zebra_vnis(r1), {L3VNI: L3VNI, L2VNI: L2VNI}, "VNIs")
    l3_add, l3_del, l2_add, l2_del = _settled_notifications(r1)
    assert l3_add > 0 and l2_add > 0, "bgpd was told of no VNI: {}".format(
        (l3_add, l3_del, l2_add, l2_del)
    )

    step("Map VLAN {0} to a new VNI {0}: only that VNI is announced".format(NEW_VNI))
    _map_vni(r1, NEW_VNI)
    _wait_for(r1, lambda: sorted(_zebra_vnis(r1)), [L3VNI, L2VNI, NEW_VNI], "VNIs")
    _wait_for(
        r1,
        lambda: _notifications(r1),
        (l3_add, l3_del, l2_add + 1, l2_del),
        "notifications (L3VNI add, L3VNI delete, VNI add, VNI delete)",
    )
    assert _l3vni_state(r1) == "Up"
    vlans = _zebra_vnis(r1)
    assert vlans == {L3VNI: L3VNI, L2VNI: L2VNI, NEW_VNI: NEW_VNI}, vlans

    step("Unmap it: only that VNI is deleted")
    _unmap_vni(r1, NEW_VNI)
    _wait_for(r1, lambda: _zebra_vnis(r1), {L3VNI: L3VNI, L2VNI: L2VNI}, "VNIs")
    _wait_for(
        r1,
        lambda: _notifications(r1),
        (l3_add, l3_del, l2_add + 1, l2_del + 1),
        "notifications (L3VNI add, L3VNI delete, VNI add, VNI delete)",
    )
    assert _l3vni_state(r1) == "Up"

    step("Unmap and map the L3VNI itself: it goes down and comes back")
    _unmap_vni(r1, L3VNI)
    _wait_for(r1, lambda: _l3vni_state(r1), "Down", "L3VNI state")
    _map_vni(r1, L3VNI)
    _wait_for(r1, lambda: _l3vni_state(r1), "Up", "L3VNI state")
    now = _notifications(r1)
    assert now[0] > l3_add and now[1] > l3_del, "L3VNI not announced again: {}".format(
        now
    )
    assert now[2:] == (l2_add + 1, l2_del + 1), "L2VNI announced again: {}".format(now)


def test_memory_leak():
    "Run the memory leak test and report results."

    tgen = get_topogen()
    if not tgen.is_memleak_enabled():
        pytest.skip("Memory leak test/report is disabled")

    tgen.report_memory_leaks()


if __name__ == "__main__":
    args = ["-s"] + sys.argv[1:]
    sys.exit(pytest.main(args))
