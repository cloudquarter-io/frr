// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * Routes that keep their kernel nexthop group across nexthop changes.
 * Copyright (C) 2026 cloudquarter.io
 */
#ifndef __ZEBRA_RESILIENT_H__
#define __ZEBRA_RESILIENT_H__

#include "lib/nexthop.h"
#include "lib/prefix.h"
#include "lib/vty.h"

#include "zebra/zebra_dplane.h"

#ifdef __cplusplus
extern "C" {
#endif

struct route_node;
struct route_entry;
struct zebra_resilient;

/*
 * A route to a configured prefix is installed on a kernel group of its own,
 * of the resilient kind, which is replaced in place when the route's nexthops
 * change: the kernel then moves only the buckets of a nexthop that left and
 * those no packet used for the idle time, so a flow keeps its nexthop while
 * that nexthop stays in the route.
 *
 * For an IPv4 route the kernel picks by hash only in a group of more than one
 * entry, and it is the pick that records a bucket as used. Every nexthop is
 * therefore listed ZEBRA_RESILIENT_COPIES times, each time as a kernel nexthop
 * of its own: a route of one nexthop keeps the record a second nexthop needs
 * when it joins.
 */
#define ZEBRA_RESILIENT_COPIES 2
#define ZEBRA_RESILIENT_BUCKETS 1024
/* Seconds without a packet after which a bucket may go to another nexthop. */
#define ZEBRA_RESILIENT_IDLE_TIMER 120

/* One nexthop of a route, and the kernel nexthops that stand for it. */
struct zebra_resilient_leg {
	uint8_t family;
	union g_addr gate;
	ifindex_t ifindex;
	bool onlink;
	uint32_t id[ZEBRA_RESILIENT_COPIES];
};

/* What one route operation carries to the kernel provider. */
struct zebra_resilient_op {
	/* The group the route is installed on (0: none) and its nexthops. */
	uint32_t gid;
	uint16_t count;
	struct zebra_resilient_leg *legs;

	/* The kernel nexthops to delete once the route is off them. */
	uint16_t del_count;
	uint32_t *del_ids;

	/* The kernel provider's: the next message of the operation. */
	uint16_t cursor;
};

/*
 * Settle what the route operation OP on RE at RN does about the node's
 * resilient group, and record it in OUT. Main pthread.
 */
extern void zebra_resilient_route_op(struct route_node *rn, struct route_entry *re,
				     enum dplane_op_e op, struct zebra_resilient_op *out);

/* Free what an operation carries. */
extern void zebra_resilient_op_fini(struct zebra_resilient_op *rop);

/* Free the state of a node whose dest is being freed. */
extern void zebra_resilient_dest_fini(struct zebra_resilient **state);

/*
 * The kernel reports a nexthop that zebra made. Returns true when it is one
 * of a route's resilient group, which zebra's nexthop group table does not
 * hold: this zebra's own, or (STARTUP) one a zebra before it left, kept for
 * the sweep.
 */
extern bool zebra_resilient_kernel_nexthop(uint32_t id, bool is_group, bool startup);

/*
 * Whether the id is one of those zebra gives these groups and their nexthops.
 * Reads no state: the dataplane pthread calls it too.
 */
extern bool zebra_resilient_id_space(uint32_t id);

/*
 * Whether the id is a kernel nexthop a zebra before this one left, not swept
 * yet. Main pthread only: it reads the list the sweep frees.
 */
extern bool zebra_resilient_kernel_stale(uint32_t id);

/* Delete the kernel nexthops a zebra before this one left. */
extern void zebra_resilient_sweep(void);

extern int zebra_resilient_config_write(struct vty *vty);
extern void zebra_resilient_init(void);
extern void zebra_resilient_terminate(void);

#ifdef __cplusplus
}
#endif

#endif /* __ZEBRA_RESILIENT_H__ */
