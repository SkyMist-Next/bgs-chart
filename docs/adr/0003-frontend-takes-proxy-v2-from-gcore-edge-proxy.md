# Frontend takes PROXY v2 from Gcore Edge Proxy

**Status** — Decided on 2026-12-02. Amends [ADR 0001](0001-public-bgs-traffic-bypasses-gateway-api.md).

Public BGS traffic moves behind Gcore Edge Proxy, a layer-4 TCP proxy outside the cluster. Gcore opens its own connection to the public Service, so without a proxy header every client of the frontend (1119) would appear to come from a Gcore edge server, and IP bans and login-ticket address checks would see Gcore's address. ADR 0001 rejected PROXY v2 for one reason only: it needed Envoy Gateway in front of the frontend, which the cluster does not run. Gcore now sends the header itself, so that reason no longer holds. With `publicService.proxyProtocol: v2` the frontend takes the client address from a PROXY v2 header, and the public Service stays as ADR 0001 describes it, a plain `LoadBalancer` with Cilium DSR. REST (443) takes no header, because web login checks the address stored in the login ticket.

The frontend is strict. Only a peer inside a trusted proxy network may connect at all, and it must open with a valid PROXY v2 header; any other peer, and a missing, malformed, LOCAL or UDP header, closes the connection. The trusted list comes from ConfigMap `skymist-trusted-proxy-networks`, which the SkyMist operator writes from Gcore's published edge networks in its `GcoreEdgeProxy` realm network mode. The frontend mounts it, not optionally, and rereads it every 30 seconds, because Gcore adds edge servers with only 30 to 60 minutes' notice. A static `publicService.trustedProxyCIDRs` list can be added; v2 with neither source fails rendering.

## Considered Options

- **Trust Gcore without a header and accept the edge address**: IP bans and login-ticket checks would match Gcore's addresses, banning every player behind one edge server at once.
- **A permissive mode that accepts direct clients as well**: anyone who finds the origin address could skip Gcore's filtering, and a direct client inside a trusted network could not be told apart from Gcore.
- **A static trusted list in the release values**: every new Gcore edge network would need a chart upgrade within Gcore's notice period.
- **Trusting the node networks to tolerate SNAT**: every direct connection would then come from a trusted address and could forge any client address. DSR stays.

## Consequences

- The BGS edge profile is created by hand in the Gcore portal: 1119 with PROXY v2, 443 with PROXY off. The operator manages only the realms' profile.
- DNS points at Gcore's protected address through `external-dns.alpha.kubernetes.io/target`, with no AAAA record, because Gcore Edge Proxy is IPv4 only.
- Once v2 is on, direct connections to 1119 are dropped; clients that still resolve the old address fail until their DNS cache expires.
- Frontend Pods do not start until the ConfigMap exists.
