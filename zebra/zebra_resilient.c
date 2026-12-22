// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * Routes that keep their kernel nexthop group across nexthop changes.
 * Copyright (C) 2026 cloudquarter.io
 */
#include <zebra.h>

#include "lib/command.h"
#include "lib/linklist.h"
#include "lib/memory.h"
#include "lib/prefix.h"
#include "lib/srcdest_table.h"
#include "lib/typesafe.h"
#include "lib/zclient.h"

#include "zebra/rib.h"
#include "zebra/rt.h"
#include "zebra/zebra_nhg.h"
#include "zebra/zebra_router.h"
#include "zebra/zebra_resilient.h"

#include "zebra/zebra_resilient_clippy.c"

DEFINE_MTYPE_STATIC(ZEBRA, RESILIENT, "Resilient route group");
DEFINE_MTYPE_STATIC(ZEBRA, RESILIENT_LEGS, "Resilient route group nexthops");

PREDECL_DLIST(resilient_states);

/* The group a route node's installed route is on. */
struct zebra_resilient {
	struct resilient_states_item item;

	uint32_t gid;
	uint16_t count;
	struct zebra_resilient_leg *legs;
};

DECLARE_DLIST(resilient_states, struct zebra_resilient, item);

static struct resilient_states_head resilient_states;

/* The configured prefixes, in prefix order. */
static struct list *resilient_prefixes;

/*
 * The kernel ids of the groups and their nexthops come from the part of the
 * protocol-owned id space that zclient_get_nhg_start() gives ZEBRA_ROUTE_NHG:
 * zebra numbers its own nexthop groups below that space and no daemon is
 * given that part of it.
 */
static uint32_t resilient_id_next;
static bool resilient_id_wrapped;

/*
 * The kernel nexthops a zebra before this one left in that id space, read at
 * startup and deleted in the startup sweep. A route left on such a group is
 * not read into the RIB: the kernel removes it with its group.
 */
struct resilient_stale {
	uint32_t id;
	bool is_group;
};

static struct resilient_stale *resilient_stale;
static uint32_t resilient_stale_count;

static bool resilient_id_stale(uint32_t id)
{
	uint32_t i;

	for (i = 0; i < resilient_stale_count; i++)
		if (resilient_stale[i].id == id)
			return true;

	return false;
}

static bool resilient_id_used(uint32_t id)
{
	struct zebra_resilient *st;
	uint16_t i;
	int c;

	frr_each (resilient_states, &resilient_states, st) {
		if (st->gid == id)
			return true;
		for (i = 0; i < st->count; i++)
			for (c = 0; c < ZEBRA_RESILIENT_COPIES; c++)
				if (st->legs[i].id[c] == id)
					return true;
	}

	return false;
}

/* An id nothing holds, 0 when there is none. */
static uint32_t resilient_id_alloc(void)
{
	uint32_t base = zclient_get_nhg_start(ZEBRA_ROUTE_NHG);
	uint32_t tries, id;

	for (tries = 0; tries < ZEBRA_NHG_PROTO_SPACING; tries++) {
		id = base + resilient_id_next;
		if (++resilient_id_next == ZEBRA_NHG_PROTO_SPACING) {
			resilient_id_next = 0;
			resilient_id_wrapped = true;
		}

		/* A kernel nexthop some other program made can hold an id of this space. */
		if (zebra_nhg_lookup_id(id))
			continue;

		/*
		 * The ids are handed out in order, after the highest one
		 * found in the kernel at startup: one can be held only once
		 * they have started over.
		 */
		if (resilient_id_wrapped && (resilient_id_used(id) || resilient_id_stale(id)))
			continue;

		return id;
	}

	return 0;
}

static bool resilient_prefix_configured(const struct prefix *p)
{
	struct listnode *node;
	struct prefix *cfg;

	for (ALL_LIST_ELEMENTS_RO(resilient_prefixes, node, cfg))
		if (prefix_match(cfg, p))
			return true;

	return false;
}

/*
 * A nexthop is what the route resolved it to: of a recursive route, one whose
 * resolution changes has left and another has joined.
 */
static bool resilient_leg_same(const struct zebra_resilient_leg *a,
			       const struct zebra_resilient_leg *b)
{
	if (a->family != b->family || a->ifindex != b->ifindex || a->onlink != b->onlink)
		return false;

	if (a->family == AF_INET)
		return IPV4_ADDR_SAME(&a->gate.ipv4, &b->gate.ipv4);

	return IPV6_ADDR_SAME(&a->gate.ipv6, &b->gate.ipv6);
}

/*
 * The nexthops RE forwards over, as the kernel nexthops a group can list.
 * Returns their number and sets LEGS, or 0 when the route is not put on a
 * group (each return below is one such case).
 */
static uint16_t resilient_legs(const struct route_entry *re, uint8_t family,
			       struct zebra_resilient_leg **legs)
{
	struct zebra_resilient_leg *out = NULL, leg;
	const struct nexthop *nh;
	uint16_t n = 0, cap = 0, i;
	uint16_t weight = 0;

	for (ALL_NEXTHOPS(re->nhe->nhg, nh)) {
		if (CHECK_FLAG(nh->flags, NEXTHOP_FLAG_RECURSIVE))
			continue;
		if (!NEXTHOP_IS_ACTIVE(nh->flags))
			continue;

		memset(&leg, 0, sizeof(leg));

		switch (nh->type) {
		case NEXTHOP_TYPE_IPV4:
		case NEXTHOP_TYPE_IPV4_IFINDEX:
			leg.family = AF_INET;
			leg.gate.ipv4 = nh->gate.ipv4;
			break;
		case NEXTHOP_TYPE_IPV6:
		case NEXTHOP_TYPE_IPV6_IFINDEX:
			leg.family = AF_INET6;
			leg.gate.ipv6 = nh->gate.ipv6;
			break;
		case NEXTHOP_TYPE_IFINDEX:
		case NEXTHOP_TYPE_BLACKHOLE:
			goto unfit;
		}

		if (!nh->ifindex || nh->nh_label || nh->nh_srv6 ||
		    CHECK_FLAG(nh->flags, NEXTHOP_FLAG_HAS_BACKUP))
			goto unfit;

		if (family == AF_INET6 && leg.family != AF_INET6)
			goto unfit;

		if (n && nh->weight != weight)
			goto unfit;
		weight = nh->weight;

		leg.ifindex = nh->ifindex;
		leg.onlink = !!CHECK_FLAG(nh->flags, NEXTHOP_FLAG_ONLINK);

		for (i = 0; i < n; i++)
			if (resilient_leg_same(&out[i], &leg))
				break;
		if (i < n)
			continue;

		if (n == cap) {
			cap = cap ? cap * 2 : 4;
			out = XREALLOC(MTYPE_RESILIENT_LEGS, out, cap * sizeof(*out));
		}
		out[n++] = leg;
	}

	if (n * ZEBRA_RESILIENT_COPIES > ZEBRA_RESILIENT_BUCKETS)
		goto unfit;

	if (n == 0)
		XFREE(MTYPE_RESILIENT_LEGS, out);

	*legs = out;
	return n;

unfit:
	XFREE(MTYPE_RESILIENT_LEGS, out);
	*legs = NULL;
	return 0;
}

static bool resilient_route_wanted(struct route_node *rn, const struct route_entry *re)
{
	const struct rib_table_info *info = srcdest_rnode_table_info(rn);
	const struct prefix *p, *src_p;

	if (!listcount(resilient_prefixes))
		return false;

	/* A route the kernel is given its nexthops with, not a nexthop id */
	if (!kernel_route_uses_nexthop_id() || zebra_nhg_proto_nexthops_only())
		return false;

	if (info->safi != SAFI_UNICAST || RSYSTEM_ROUTE(re->type))
		return false;

	/* A group a daemon owns is replaced in place by that daemon. */
	if (PROTO_OWNED(re->nhe))
		return false;

	srcdest_rnode_prefixes(rn, &p, &src_p);
	if (src_p && src_p->prefixlen)
		return false;

	return resilient_prefix_configured(p);
}

/* Queue one kernel nexthop of an operation for deletion. */
static void resilient_op_del(struct zebra_resilient_op *out, uint32_t id)
{
	out->del_ids = XREALLOC(MTYPE_RESILIENT_LEGS, out->del_ids,
				(out->del_count + 1) * sizeof(uint32_t));
	out->del_ids[out->del_count++] = id;
}

/* The route leaves its group: the group goes first, then its nexthops. */
static void resilient_release(struct zebra_resilient **state, struct zebra_resilient_op *out)
{
	struct zebra_resilient *st = *state;
	uint16_t i;
	int c;

	resilient_op_del(out, st->gid);
	for (i = 0; i < st->count; i++)
		for (c = 0; c < ZEBRA_RESILIENT_COPIES; c++)
			resilient_op_del(out, st->legs[i].id[c]);

	zebra_resilient_dest_fini(state);
}

void zebra_resilient_route_op(struct route_node *rn, struct route_entry *re, enum dplane_op_e op,
			      struct zebra_resilient_op *out)
{
	rib_dest_t *dest = rib_dest_from_rnode(rn);
	struct zebra_resilient_leg *want = NULL, *legs;
	struct zebra_resilient *st;
	uint16_t n = 0, kept = 0, i, j;
	bool ids = true;
	int c;

	/* Only these reach the kernel as a route message, which the group's go with. */
	if (op != DPLANE_OP_ROUTE_INSTALL && op != DPLANE_OP_ROUTE_UPDATE &&
	    op != DPLANE_OP_ROUTE_DELETE)
		return;

	if (!dest || (!dest->resilient && !listcount(resilient_prefixes)))
		return;

	/*
	 * The group is the installed entry's. zebra also deletes entries that
	 * are not the installed one: the startup sweep does, of a route a
	 * zebra before this one installed.
	 */
	if (op == DPLANE_OP_ROUTE_DELETE && re != dest->selected_fib)
		return;

	if (op != DPLANE_OP_ROUTE_DELETE && resilient_route_wanted(rn, re))
		n = resilient_legs(re, rn->p.family, &want);

	st = dest->resilient;

	if (n && !st) {
		uint32_t gid = resilient_id_alloc();

		if (gid) {
			st = XCALLOC(MTYPE_RESILIENT, sizeof(*st));
			st->gid = gid;
			resilient_states_add_tail(&resilient_states, st);
			dest->resilient = st;
		} else
			n = 0;
	}

	if (n == 0) {
		XFREE(MTYPE_RESILIENT_LEGS, want);
		if (st)
			resilient_release(&dest->resilient, out);
		return;
	}

	/* A nexthop the group has keeps its kernel nexthops; a new one gets its own. */
	for (j = 0; j < n; j++) {
		for (i = 0; i < st->count; i++)
			if (resilient_leg_same(&st->legs[i], &want[j]))
				break;

		for (c = 0; c < ZEBRA_RESILIENT_COPIES; c++) {
			want[j].id[c] = (i < st->count) ? st->legs[i].id[c] : resilient_id_alloc();
			if (!want[j].id[c])
				ids = false;
		}
	}

	if (!ids) {
		XFREE(MTYPE_RESILIENT_LEGS, want);
		resilient_release(&dest->resilient, out);
		return;
	}

	/*
	 * The nexthops the route keeps stay where they are in the group; a new
	 * one is added after them.
	 */
	legs = XCALLOC(MTYPE_RESILIENT_LEGS, n * sizeof(*legs));

	for (i = 0; i < st->count; i++) {
		for (j = 0; j < n; j++)
			if (want[j].family && resilient_leg_same(&st->legs[i], &want[j]))
				break;

		if (j < n) {
			legs[kept++] = want[j];
			want[j].family = 0;
			continue;
		}

		for (c = 0; c < ZEBRA_RESILIENT_COPIES; c++)
			resilient_op_del(out, st->legs[i].id[c]);
	}

	for (j = 0; j < n; j++)
		if (want[j].family)
			legs[kept++] = want[j];

	XFREE(MTYPE_RESILIENT_LEGS, want);
	XFREE(MTYPE_RESILIENT_LEGS, st->legs);
	st->legs = legs;
	st->count = n;

	out->gid = st->gid;
	out->count = n;
	out->legs = XCALLOC(MTYPE_RESILIENT_LEGS, n * sizeof(*legs));
	memcpy(out->legs, legs, n * sizeof(*legs));
}

void zebra_resilient_op_fini(struct zebra_resilient_op *rop)
{
	XFREE(MTYPE_RESILIENT_LEGS, rop->legs);
	XFREE(MTYPE_RESILIENT_LEGS, rop->del_ids);
	rop->gid = 0;
	rop->count = 0;
	rop->del_count = 0;
}

void zebra_resilient_dest_fini(struct zebra_resilient **state)
{
	struct zebra_resilient *st = *state;

	if (!st)
		return;

	resilient_states_del(&resilient_states, st);
	XFREE(MTYPE_RESILIENT_LEGS, st->legs);
	XFREE(MTYPE_RESILIENT, st);
	*state = NULL;
}

/*
 * A prefix joined or left the configuration: send the kernel again every
 * installed route under it, so each one moves onto a group or off it.
 */
static void resilient_reinstall(const struct prefix *cfg)
{
	struct zebra_router_table *zrt;
	struct route_node *rn;
	struct route_entry *re;
	rib_dest_t *dest;

	RB_FOREACH (zrt, zebra_router_table_head, &zrouter.tables) {
		if (zrt->safi != SAFI_UNICAST || zrt->afi != family2afi(cfg->family))
			continue;

		for (rn = route_top(zrt->table); rn; rn = srcdest_route_next(rn)) {
			dest = rib_dest_from_rnode(rn);
			if (!dest || !dest->selected_fib || !prefix_match(cfg, &rn->p))
				continue;

			re = dest->selected_fib;
			if (RSYSTEM_ROUTE(re->type) || CHECK_FLAG(re->status, ROUTE_ENTRY_REMOVED))
				continue;

			/*
			 * An entry zebra took out of the kernel stays the
			 * node's until another is installed, and so does one
			 * whose nexthops just went: neither is sent again.
			 * One the kernel refused is.
			 */
			if (!CHECK_FLAG(re->status, ROUTE_ENTRY_INSTALLED | ROUTE_ENTRY_QUEUED |
							    ROUTE_ENTRY_FAILED) ||
			    !nexthop_group_active_nexthop_num(&re->nhe->nhg))
				continue;

			if (!!dest->resilient != resilient_route_wanted(rn, re))
				rib_install_kernel(rn, re, re);
		}
	}
}

static int resilient_prefix_cmp(const struct prefix *a, const struct prefix *b)
{
	return prefix_cmp(a, b);
}

static void resilient_prefix_free(struct prefix *p)
{
	prefix_free(&p);
}

DEFPY (zebra_nexthop_group_resilient,
       zebra_nexthop_group_resilient_cmd,
       "[no] zebra nexthop-group resilient prefix <A.B.C.D/M|X:X::X:X/M>$prefix",
       NO_STR
       ZEBRA_STR
       "Nexthop-Group\n"
       "Keep a flow on its nexthop when the nexthops of a route change\n"
       "The routes it applies to\n"
       "Every IPv4 route under this prefix\n"
       "Every IPv6 route under this prefix\n")
{
	struct listnode *node;
	struct prefix *cfg, p;

	prefix_copy(&p, prefix);
	apply_mask(&p);

	for (ALL_LIST_ELEMENTS_RO(resilient_prefixes, node, cfg))
		if (prefix_same(cfg, &p))
			break;

	if (no) {
		if (!node)
			return CMD_SUCCESS;
		listnode_delete(resilient_prefixes, cfg);
		resilient_prefix_free(cfg);
	} else {
		if (node)
			return CMD_SUCCESS;
		cfg = prefix_new();
		prefix_copy(cfg, &p);
		listnode_add_sort(resilient_prefixes, cfg);
	}

	resilient_reinstall(&p);

	return CMD_SUCCESS;
}

int zebra_resilient_config_write(struct vty *vty)
{
	struct listnode *node;
	struct prefix *cfg;

	for (ALL_LIST_ELEMENTS_RO(resilient_prefixes, node, cfg))
		vty_out(vty, "zebra nexthop-group resilient prefix %pFX\n", cfg);

	return 0;
}

bool zebra_resilient_id_space(uint32_t id)
{
	uint32_t base = zclient_get_nhg_start(ZEBRA_ROUTE_NHG);

	return id >= base && id - base < ZEBRA_NHG_PROTO_SPACING;
}

bool zebra_resilient_kernel_stale(uint32_t id)
{
	return zebra_resilient_id_space(id) && resilient_id_stale(id);
}

bool zebra_resilient_kernel_nexthop(uint32_t id, bool is_group, bool startup)
{
	uint32_t base = zclient_get_nhg_start(ZEBRA_ROUTE_NHG);

	if (!zebra_resilient_id_space(id))
		return false;

	if (startup) {
		if (id - base >= resilient_id_next) {
			resilient_id_next = id - base + 1;
			if (resilient_id_next == ZEBRA_NHG_PROTO_SPACING) {
				resilient_id_next = 0;
				resilient_id_wrapped = true;
			}
		}

		resilient_stale = XREALLOC(MTYPE_RESILIENT_LEGS, resilient_stale,
					   (resilient_stale_count + 1) * sizeof(*resilient_stale));
		resilient_stale[resilient_stale_count].id = id;
		resilient_stale[resilient_stale_count].is_group = is_group;
		resilient_stale_count++;
	}

	return true;
}

void zebra_resilient_sweep(void)
{
	struct nhg_hash_entry *nhe;
	uint32_t i;
	int groups;

	/* A group before its nexthops: the kernel takes a nexthop out of a group it is in. */
	for (groups = 1; groups >= 0; groups--) {
		for (i = 0; i < resilient_stale_count; i++) {
			if (resilient_stale[i].is_group != !!groups)
				continue;

			/* All the kernel needs of a nexthop to delete it is its id. */
			nhe = zebra_nhg_alloc();
			nhe->id = resilient_stale[i].id;
			nhe->vrf_id = VRF_DEFAULT;
			nhe->afi = AFI_IP;
			nhe->type = ZEBRA_ROUTE_NHG;
			dplane_nexthop_delete(nhe);
			zebra_nhg_free(nhe);
		}
	}

	XFREE(MTYPE_RESILIENT_LEGS, resilient_stale);
	resilient_stale_count = 0;
}

void zebra_resilient_terminate(void)
{
	list_delete(&resilient_prefixes);
	XFREE(MTYPE_RESILIENT_LEGS, resilient_stale);
	resilient_stale_count = 0;
}

void zebra_resilient_init(void)
{
	resilient_states_init(&resilient_states);

	resilient_prefixes = list_new();
	resilient_prefixes->cmp = (int (*)(void *, void *))resilient_prefix_cmp;
	resilient_prefixes->del = (void (*)(void *))resilient_prefix_free;

	install_element(CONFIG_NODE, &zebra_nexthop_group_resilient_cmd);
}
