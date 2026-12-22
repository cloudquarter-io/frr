#!/usr/bin/env python
# SPDX-License-Identifier: ISC

#
# Copyright (c) 2026 by
# Raul Saura <raul@cloudquarter.io>
#

"""
test_zebra_resilient_route_group.py

Check that a route to a prefix configured with `zebra nexthop-group resilient
prefix` keeps its flows on their nexthops when its nexthops change.

zebra installs a route on a kernel nexthop group it shares by content: a
route whose nexthops change is moved to another group, and the kernel then
picks a nexthop again for every flow of the route. With the command, the
route is installed on a resilient group of its own, which zebra replaces in
place: the kernel keeps every bucket a packet used in the idle time on the
nexthop it has. For an IPv4 route the kernel records a bucket as used only
when it picks by hash, which it does in a group of more than one entry, so
zebra lists every nexthop twice.

r1 holds static routes over r1-eth0. 10.9.9.9/32 is under the configured
prefix; 10.8.8.8/32 is not. 10.9.9.7/32, under the prefix too, is a route of
vrf-a over r1-eth1. The test reads the kernel: the group a route is on, the
group's entries, and which nexthop each bucket of the group has. Packets r1
sends to 10.9.9.9 from many source ports put buckets in use.

Topology:

    +----+  s1
    | r1 |------
    |    |  s2
    |    |------ (vrf-a)
    +----+
"""

import json
import os
import platform
import sys
from time import sleep

import pytest

CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))

# pylint: disable=C0413
from lib import topotest
from lib.common_config import kill_router_daemons, start_router_daemons, step
from lib.topogen import Topogen, get_topogen

pytestmark = [pytest.mark.staticd]

PREFIX = "10.9.9.0/24"
ROUTE = "10.9.9.9"
OTHER = "10.8.8.8"
VRF = "vrf-a"
VRF_ROUTE = "10.9.9.7"
PREFIX6 = "2001:db8:9::/64"
ROUTE6 = "2001:db8:9::9"
BUCKETS = 1024
IDLE_TIMER = 120
# The kernel reports the seconds since a packet used a bucket, counted from
# the bucket's last move for one no packet used yet. The test lets every
# bucket age QUIET seconds before it sends: a bucket younger than IN_USE
# seconds right after that is one a packet used.
QUIET = 6
IN_USE = 3
FLOWS = 400

SEND = """
import socket
for port in range({first}, {first} + {flows}):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("192.0.2.1", port))
    s.sendto(b"x", ("{dst}", 9))
    s.close()
"""


def build_topo(tgen):
    "Build function"

    tgen.add_router("r1")
    for name in ("s1", "s2"):
        switch = tgen.add_switch(name)
        switch.add_link(tgen.gears["r1"])


def setup_module(mod):
    "Sets up the pytest environment"

    tgen = Topogen(build_topo, mod.__name__)
    tgen.start_topology()

    krel = platform.release()
    if topotest.version_cmp(krel, "5.13") < 0:
        pytest.skip(
            'resilient nexthop groups require kernel >= 5.13, found "{}"'.format(krel)
        )

    r1 = tgen.gears["r1"]
    # Pick a nexthop by the ports too, as the hosts this is for do: the
    # packets below differ in their source port only.
    r1.cmd_raises("sysctl -w net.ipv4.fib_multipath_hash_policy=1")
    for command in [
        "ip link add {} type vrf table 1001".format(VRF),
        "ip link set dev {} up".format(VRF),
        "ip link set dev r1-eth1 master {}".format(VRF),
    ]:
        r1.cmd_raises(command)

    for rname, router in tgen.routers().items():
        router.load_frr_config(os.path.join(CWD, "{}/frr.conf".format(rname)))
    tgen.start_router()


def teardown_module(_mod):
    "Teardown the pytest environment"

    tgen = get_topogen()
    tgen.stop_topology()


def _ip_json(router, args):
    output = router.cmd("ip -j {} 2>/dev/null".format(args)).strip()
    try:
        return json.loads(output) if output else []
    except ValueError:
        return []


def _nexthop(router, nhid):
    "Return the kernel nexthop with that id, or None."

    found = _ip_json(router, "nexthop show id {}".format(nhid))
    return found[0] if found else None


def _route_group(router, dst, vrf=None):
    "Return the kernel nexthop the route to dst is on, or None."

    routes = _ip_json(
        router,
        "{}route show {}{}".format(
            "-6 " if ":" in dst else "", "vrf {} ".format(vrf) if vrf else "", dst
        ),
    )
    if not routes or "nhid" not in routes[0]:
        return None
    return _nexthop(router, routes[0]["nhid"])


def _entries(router, group):
    "Return the group's entries in order, each as (id, gateway)."

    entries = []
    for member in (group or {}).get("group", []):
        nexthop = _nexthop(router, member["id"]) or {}
        entries.append((member["id"], nexthop.get("gateway")))
    return entries


def _shape(router, dst, vrf=None):
    """
    Return how the route to dst stands in the kernel: the kind of its group,
    the group's buckets and timers, and the gateway of each entry.
    """

    group = _route_group(router, dst, vrf)
    if group is None:
        return None
    args = group.get("resilient_args", {})
    return (
        group.get("type"),
        args.get("buckets"),
        args.get("idle_timer"),
        args.get("unbalanced_timer"),
        [gateway for _, gateway in _entries(router, group)],
    )


def _ids(group):
    "The ids of a group and of its entries."

    return [group["id"]] + [member["id"] for member in group["group"]]


def _own(router, group):
    "The ids of a group and its entries that the kernel still holds."

    return [nhid for nhid in _ids(group) if _nexthop(router, nhid) is not None]


def _buckets(router, group_id):
    "Return {bucket index: (nexthop id, seconds since a packet used it)}."

    buckets = {}
    for entry in _ip_json(router, "nexthop bucket show id {}".format(group_id)):
        bucket = entry["bucket"]
        buckets[bucket["index"]] = (bucket["nhid"], bucket["idle_time"])
    return buckets


def _buckets_after_flows(router, group_id, first_port):
    """
    Send the flows, from FLOWS source ports starting at first_port, and return
    the group's buckets and those the flows used.
    """

    sleep(QUIET)
    router.cmd_raises(
        "python3 -c '{}'".format(SEND.format(first=first_port, flows=FLOWS, dst=ROUTE))
    )
    buckets = _buckets(router, group_id)
    in_use = {
        index: nhid for index, (nhid, idle) in buckets.items() if idle < IN_USE
    }
    return buckets, in_use


def _wait_for(router, check, expected, what):
    _, result = topotest.run_and_expect(check, expected, count=30, wait=1)
    assert result == expected, "{} {}: expected {}, got {}\n{}\n{}".format(
        router.name,
        what,
        expected,
        result,
        router.cmd(
            "ip route show; ip route show vrf {}; ip -6 route show; "
            "ip nexthop show".format(VRF)
        ),
        router.vtysh_cmd("show ip route vrf all"),
    )


def _configure(router, line):
    output = router.vtysh_cmd("configure terminal\n{}\n".format(line))
    assert "Unknown command" not in output and "%" not in output, (
        "{} refused `{}`: {}".format(router.name, line, output)
    )


def test_route_goes_on_a_resilient_group_of_its_own():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    step("The routes are installed, none on a resilient group")
    for dst in (ROUTE, OTHER, ROUTE6):
        _wait_for(r1, lambda dst=dst: _route_group(r1, dst) is not None, True, dst)
        assert _route_group(r1, dst).get("type") != "resilient"
    _wait_for(
        r1,
        lambda: sorted((_shape(r1, VRF_ROUTE, VRF) or [None] * 5)[4] or []),
        ["198.51.100.2", "198.51.100.3"],
        "the two nexthops of {} in {}".format(VRF_ROUTE, VRF),
    )

    step("Configure the prefix: the route under it moves onto a resilient group")
    _configure(r1, "zebra nexthop-group resilient prefix {}".format(PREFIX))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        ("resilient", BUCKETS, IDLE_TIMER, 0, ["192.0.2.2", "192.0.2.2"]),
        "group of {}".format(ROUTE),
    )

    step("Its one nexthop is two kernel nexthops, so the kernel picks by hash")
    ids = [nhid for nhid, _ in _entries(r1, _route_group(r1, ROUTE))]
    assert len(set(ids)) == 2, "the entries are {}".format(ids)

    step("The route of {} under the prefix is on a resilient group of its own".format(VRF))
    _wait_for(
        r1,
        lambda: _shape(r1, VRF_ROUTE, VRF),
        (
            "resilient",
            BUCKETS,
            IDLE_TIMER,
            0,
            ["198.51.100.2", "198.51.100.2", "198.51.100.3", "198.51.100.3"],
        ),
        "group of {} in {}".format(VRF_ROUTE, VRF),
    )
    assert _route_group(r1, VRF_ROUTE, VRF)["id"] != _route_group(r1, ROUTE)["id"]

    step("The route outside the prefix stays on a plain group")
    assert _route_group(r1, OTHER).get("type") != "resilient"

    step("An IPv6 prefix: the IPv6 route under it moves onto a resilient group")
    _configure(r1, "zebra nexthop-group resilient prefix {}".format(PREFIX6))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE6),
        (
            "resilient",
            BUCKETS,
            IDLE_TIMER,
            0,
            ["2001:db8::2", "2001:db8::2", "2001:db8::3", "2001:db8::3"],
        ),
        "group of {}".format(ROUTE6),
    )

    step("The configuration is shown")
    running = r1.vtysh_cmd("show running-config")
    for prefix in (PREFIX, PREFIX6):
        assert "zebra nexthop-group resilient prefix {}".format(prefix) in running


def test_joining_nexthop_takes_no_bucket_in_use():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    group = _route_group(r1, ROUTE)
    assert group is not None and group.get("type") == "resilient", group
    before_entries = _entries(r1, group)

    step("Packets from {} source ports put buckets of the group in use".format(FLOWS))
    before, in_use = _buckets_after_flows(r1, group["id"], 20000)
    assert len(before) == BUCKETS, "the group has {} buckets".format(len(before))
    assert FLOWS // 4 < len(in_use) <= FLOWS, (
        "{} of {} buckets are in use after {} flows: the kernel is not "
        "picking by hash".format(len(in_use), BUCKETS, FLOWS)
    )

    step("A second nexthop joins the route: same group, the first entries kept")
    _configure(r1, "ip route {}/32 192.0.2.3".format(ROUTE))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        (
            "resilient",
            BUCKETS,
            IDLE_TIMER,
            0,
            ["192.0.2.2", "192.0.2.2", "192.0.2.3", "192.0.2.3"],
        ),
        "group of {}".format(ROUTE),
    )
    after_group = _route_group(r1, ROUTE)
    assert after_group["id"] == group["id"], (
        "the route moved from group {} to group {}".format(
            group["id"], after_group["id"]
        )
    )
    after_entries = _entries(r1, after_group)
    assert after_entries[:2] == before_entries, (before_entries, after_entries)

    step("Every bucket that was in use is on the nexthop it had")
    after = _buckets(r1, group["id"])
    moved = {
        index: (nhid, after[index][0])
        for index, nhid in in_use.items()
        if after[index][0] != nhid
    }
    assert not moved, "{} buckets in use changed nexthop: {}".format(
        len(moved), sorted(moved.items())[:10]
    )

    step("The nexthop that joined got buckets nothing was using")
    joined = {nhid for nhid, _ in after_entries[2:]}
    given = [index for index, (nhid, _) in after.items() if nhid in joined]
    assert given, "no bucket went to the nexthop that joined"


def test_leaving_nexthop_gives_up_its_buckets_only():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    group = _route_group(r1, ROUTE)
    assert group is not None and group.get("type") == "resilient", group
    entries = _entries(r1, group)
    assert len(entries) == 4, entries
    staying = {nhid for nhid, gateway in entries if gateway == "192.0.2.3"}
    leaving = [nhid for nhid, gateway in entries if gateway == "192.0.2.2"]

    step("Packets from other source ports put buckets of the staying nexthop in use")
    before, in_use = _buckets_after_flows(r1, group["id"], 30000)
    kept = {index: nhid for index, nhid in in_use.items() if nhid in staying}
    assert kept, "no bucket of the staying nexthop is in use"
    # Its other buckets: a table the kernel made anew would have them start over.
    quiet = {
        index: idle
        for index, (nhid, idle) in before.items()
        if nhid in staying and idle >= IN_USE
    }
    assert quiet, "every bucket of the staying nexthop is in use"

    step("The first nexthop leaves the route: same group, without its entries")
    _configure(r1, "no ip route {}/32 192.0.2.2".format(ROUTE))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        ("resilient", BUCKETS, IDLE_TIMER, 0, ["192.0.2.3", "192.0.2.3"]),
        "group of {}".format(ROUTE),
    )
    assert _route_group(r1, ROUTE)["id"] == group["id"]

    step("The staying nexthop's buckets in use are where they were")
    after = _buckets(r1, group["id"])
    moved = [index for index, nhid in kept.items() if after[index][0] != nhid]
    assert not moved, "{} buckets of the staying nexthop moved".format(len(moved))

    step("Its other buckets were not touched: the group was changed, not made anew")
    reset = [
        index
        for index, idle in quiet.items()
        if after[index][0] not in staying or after[index][1] < idle
    ]
    assert not reset, "{} of {} buckets of the staying nexthop started over".format(
        len(reset), len(quiet)
    )

    step("The kernel nexthops of the one that left are deleted")
    _wait_for(
        r1,
        lambda: [nhid for nhid in leaving if _nexthop(r1, nhid) is not None],
        [],
        "kernel nexthops of the nexthop that left",
    )


def test_nexthop_outside_the_interface_subnet():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    group = _route_group(r1, ROUTE)
    assert group is not None and group.get("type") == "resilient", group

    step("A nexthop the interface reaches without a route to it joins the group")
    _configure(r1, "ip route {}/32 203.0.113.7 r1-eth0 onlink".format(ROUTE))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        (
            "resilient",
            BUCKETS,
            IDLE_TIMER,
            0,
            ["192.0.2.3", "192.0.2.3", "203.0.113.7", "203.0.113.7"],
        ),
        "group of {}".format(ROUTE),
    )
    assert _route_group(r1, ROUTE)["id"] == group["id"]

    step("It leaves again")
    _configure(r1, "no ip route {}/32 203.0.113.7 r1-eth0 onlink".format(ROUTE))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        ("resilient", BUCKETS, IDLE_TIMER, 0, ["192.0.2.3", "192.0.2.3"]),
        "group of {}".format(ROUTE),
    )


def test_interface_down_and_up():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    group = _route_group(r1, ROUTE)
    assert group is not None and group.get("type") == "resilient", group

    step("The interface goes down: the route, its group and its nexthops are gone")
    r1.cmd_raises("ip link set dev r1-eth0 down")
    _wait_for(
        r1,
        lambda: _ip_json(r1, "route show {}".format(ROUTE)),
        [],
        "route removed",
    )
    _wait_for(r1, lambda: _own(r1, group), [], "the group and its nexthops")

    step("It comes up: the route is on a resilient group again")
    r1.cmd_raises("ip link set dev r1-eth0 up")
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        ("resilient", BUCKETS, IDLE_TIMER, 0, ["192.0.2.3", "192.0.2.3"]),
        "group of {}".format(ROUTE),
    )
    _wait_for(
        r1,
        lambda: (_shape(r1, ROUTE6) or [None])[0],
        "resilient",
        "group of {}".format(ROUTE6),
    )


def test_zebra_killed_and_started_again():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    routes = ((ROUTE, None), (VRF_ROUTE, VRF), (ROUTE6, None))

    def _groups():
        "The resilient group of each route, or None while one has none."
        groups = [_route_group(r1, dst, vrf) for dst, vrf in routes]
        if any(g is None or g.get("type") != "resilient" for g in groups):
            return None
        return groups

    old = _groups()
    assert old is not None, "a route is not on a resilient group"
    old_ids = sorted(nhid for group in old for nhid in _ids(group))

    step("zebra is killed: what it made stays in the kernel")
    kill_router_daemons(tgen, "r1", ["zebra"], save_config=True)
    held = sorted(nhid for group in old for nhid in _own(r1, group))
    assert held == old_ids, (held, old_ids)

    step("zebra starts again: the routes are on resilient groups again")
    start_router_daemons(tgen, "r1", ["zebra"])
    running = r1.vtysh_cmd("show running-config")
    for prefix in (PREFIX, PREFIX6):
        line = "zebra nexthop-group resilient prefix {}".format(prefix)
        if line not in running:
            _configure(r1, line)
    # staticd sends its routes of the default VRF again, not those of another.
    for gateway in ("198.51.100.2", "198.51.100.3"):
        route = "ip route {}/32 {} vrf {}".format(VRF_ROUTE, gateway, VRF)
        _configure(r1, "no " + route)
        _configure(r1, route)
    _wait_for(r1, lambda: _groups() is not None, True, "routes on resilient groups")

    step("Of the kernel nexthops of the zebra before, those no route is on are gone")

    def _left():
        groups = _groups()
        if groups is None:
            return None
        now = {nhid for group in groups for nhid in _ids(group)}
        return [nhid for nhid in old_ids if nhid not in now and _nexthop(r1, nhid)]

    _wait_for(r1, _left, [], "kernel nexthops left by the zebra before")


def test_group_goes_with_the_configuration_and_with_the_route():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    r1 = tgen.gears["r1"]

    group = _route_group(r1, ROUTE)
    assert group is not None and group.get("type") == "resilient", group
    vrf_group = _route_group(r1, VRF_ROUTE, VRF)
    assert vrf_group is not None and vrf_group.get("type") == "resilient", vrf_group

    group6 = _route_group(r1, ROUTE6)
    assert group6 is not None and group6.get("type") == "resilient", group6

    step("Unconfigure the prefixes: the routes are back on plain groups")
    for prefix in (PREFIX, PREFIX6):
        _configure(r1, "no zebra nexthop-group resilient prefix {}".format(prefix))
    for dst, vrf, old in (
        (ROUTE, None, group),
        (VRF_ROUTE, VRF, vrf_group),
        (ROUTE6, None, group6),
    ):
        _wait_for(
            r1,
            lambda dst=dst, vrf=vrf: (
                _route_group(r1, dst, vrf) or {"type": "resilient"}
            ).get("type")
            != "resilient",
            True,
            "route to {} off its resilient group".format(dst),
        )
        _wait_for(r1, lambda old=old: _own(r1, old), [], "the group and its nexthops")

    step("Configure it again, then remove the route: its group goes with it")
    _configure(r1, "zebra nexthop-group resilient prefix {}".format(PREFIX))
    _wait_for(
        r1,
        lambda: _shape(r1, ROUTE),
        ("resilient", BUCKETS, IDLE_TIMER, 0, ["192.0.2.3", "192.0.2.3"]),
        "group of {}".format(ROUTE),
    )
    group = _route_group(r1, ROUTE)
    _configure(r1, "no ip route {}/32 192.0.2.3".format(ROUTE))
    _wait_for(
        r1,
        lambda: _ip_json(r1, "route show {}".format(ROUTE)),
        [],
        "route removed",
    )
    _wait_for(r1, lambda: _own(r1, group), [], "the group and its nexthops")


if __name__ == "__main__":
    args = ["-s"] + sys.argv[1:]
    sys.exit(pytest.main(args))
