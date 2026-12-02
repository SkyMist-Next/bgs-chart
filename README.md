# BGS chart

Helm 3+ / Kubernetes 1.31+, a LoadBalancer implementation that preserves client
source addresses, MariaDB operator 26.10.1+, and RabbitMQ Cluster Operator
must be installed first. Operators are shared infrastructure, not dependencies
of this release. Production certificate issuance requires cert-manager.

Build the current sibling `bgs/` image, which includes `scripts/deploy.js` and
migrations. Old netcho/bnetserver images cannot run this chart. Supply immutable
image tags. Redis HA 4.39.0 is locked and vendored.

## Local development

For the existing Minikube `bgs-test` environment, use the sibling project's
Skaffold configuration from `../bgs`:

```sh
nvm use
skaffold run --kube-context minikube
npm run test:local
skaffold dev --kube-context minikube --cleanup=false
```

This selects `values-local.yaml` and
`webAuthUrl=https://bgs.local:8443/bnetserver/login/`. The BGS helpers port-forward
the frontend and REST Deployments on localhost ports 1119/8443 and retain an opt-in test account.
See [BGS local development](../bgs/README.md#local-kubernetes-with-skaffold) for
credentials, certificate trust, prerequisites, and cleanup behavior.

Use an explicit Minikube context. Install operators watching the test namespace.
Export the `development` certificate using the [infrastructure instructions](../infra/README.md#bgs-certificate-authority), then import its credentials (SAN `bgs.local`) and public CA:

```sh
cd ../bgs
npm run local:tls -- --cert /secure/dev-fullchain.pem --key /secure/dev-key.pem --ca /secure/dev-ca.pem
```

The namespace must already exist. See the BGS TLS provisioning documentation for
file requirements, direct Node configuration, and certificate renewal.

The local profile runs one MariaDB, RabbitMQ, and Redis/Sentinel node. It still
uses Sentinel discovery and migrations, with automatic schema sync disabled.
The public LoadBalancer Service may stay pending without a local LoadBalancer
implementation; the helpers' port-forwards do not need it. Otherwise route bgs.local
to its address. Certificates are not generated or committed by this chart.

## Production

Use `values-production.yaml` and supply `image.repository`, `image.tag`,
`publicService.hostname`. Production enables `certificate.enabled` and requires the
`bgs-ca` Issuer in the release namespace (see [CA setup](../infra/README.md#bgs-certificate-authority)).
The infrastructure example references skymist-db in namespace skymist; install
the BGS release there. Verify the primary Service name
before installation. Each release must use a distinct database.name when sharing
a MariaDB. The chart does not alter or own the existing MariaDB instance.

Production uses two replicas of each BGS service, three RabbitMQ nodes and three
Redis/Sentinel nodes. Redis requires distinct nodes by default. Adjust resources,
storage classes and capacity before installation. One public LoadBalancer Service
`<BGS fullname>` passes frontend TLS on 1119 and REST TLS on 443 (to HTTPS port 8080)
straight to the Pods, which terminate TLS. Internal health listens on 8081.
Environment-specific settings go in `publicService.loadBalancerClass`, `.labels` and
`.annotations`; the chart always adds the external-dns hostname annotation.
Behind Gcore Edge Proxy, also set `publicService.proxyProtocol: v2` and
`publicService.trustedProxyConfigMap.name: skymist-trusted-proxy-networks`, and
point DNS at the protected address; see [Behind Gcore Edge Proxy](#behind-gcore-edge-proxy).

Optional `webAuthUrl` overrides the advertised HTTPS login base URL, including a
forwarded port; it must end in `/bnetserver/login/`. When empty, the chart uses
`https://<publicService.hostname>/bnetserver/login/` as before.

## Social worker

Chart 2.3.0 adds `services.social: {}` and runs it as `node social.js` in its own
Deployment. It combines the friends, presence, notification, user-manager,
report and legacy-chat handlers. The worker inherits the normal schema gate,
`/ready` and `/alive` probes on 8081, resource limits, scheduling, and replica
settings (one local, two production). Override `services.social.replicas` or
`services.social.resources` as needed; a worker with multiple replicas has a PDB.
Frontend and REST remain the only public endpoints; no social Service or route
is created, and the worker receives no TLS or authenticator private-key volume.

The worker uses the existing BGS broker credentials for its ordinary client RPC
connection and a second connection to the `skymist-realms` vhost. The authenticated
realm path binds `skymist.realm.social.v1.requests` to the existing
`skymist.realm.rpc.v1` exchange with routing key `social`. The operator must grant
the BGS worker configure/write/read permission for the new queue, preserving its
existing realm exchange and reply permissions. Existing realm credentials can
already publish to that exchange. This chart does not own or widen operator
broker ACLs; update that provisioning before runtime acceptance.

Use an image containing `social.js` with this chart version. Rolling back the
chart and image together removes the worker Deployment; preserve additive SQL
state, broker data and credentials. Social broker recovery, queue ownership and
readiness remain runtime checks beyond Helm rendering.

## Private image registries

To pull the BGS image from a private registry, reference existing registry Secrets
in the release namespace:

```yaml
imagePullSecrets:
  - name: registry-secret
```

These references apply to all five BGS Deployments (including their init
containers) and the bootstrap/migration Jobs. The default `[]` omits the Pod
field. The chart does not create registry Secrets. Redis, RabbitMQ, and MariaDB
image settings are configured separately.

## Discovery contracts

The runtime MariaDB User has `skymist.io/database-role=bgs-runtime`; the migration
User has `bgs-migrator`. Narrow discovery with namespace and
`app.kubernetes.io/instance=<release>`. Read spec.name, spec.host and spec.mariaDbRef
from the selected User for future Grants; never guess from the object name.
Neither these labels nor creation of the chart's Grant transfers User ownership
to skymist-operator.

Discover the ConfigMap with `skymist.io/connection-type=bgs-redis` and the release
label. Its REDIS_SENTINELS, REDIS_MASTER_NAME and REDIS_DB describe the shared
store. REDIS_PASSWORD_SECRET_NAME/KEY and
REDIS_SENTINEL_PASSWORD_SECRET_NAME/KEY reference credentials in the same
namespace. Passwords are never stored in the ConfigMap.

Worldserver Pods carry `skymist.io/redis-client=<release>`. NetworkPolicy permits
those same-namespace Pods to reach every Redis/Sentinel node on 6379/26379,
including promoted primaries. The connection ConfigMap references BGS's shared
administrative credentials; worldservers receive their separate Realm identities
from the operator.

The opt-in `realm-access.values.yaml` overlay points both Redis and Sentinel at
operator-managed ACL files. Configure the matching operator values using
`../operator-chart/examples/realm-redis.yaml`. The operator creates the ACL
ConfigMap after the existing bootstrap authentication Secret is available, so
coordinate both installations before waiting for Redis readiness. No ACL state is
stored solely on the current primary. Directory mounts preserve Kubernetes
projection updates, and separate ACL files keep Redis/Sentinel configuration
rewrites from duplicating user directives. The overlay leaves upstream chart
sources and the default BGS Redis configuration intact. Native worldserver
integration is still tracked in `../operator/LEGION-INTEGRATION.md`.

## Bootstrap, migrations and recovery

Ordinary Jobs work with Helm --wait and GitOps without post-install hooks.
Bootstrap creates credentials once; it never replaces existing Secrets. Secrets
have no owner reference and survive release deletion. The bootstrap account can
create Secrets in its namespace (Kubernetes cannot restrict create by name) but
can read only this release's credential names. Application Pods have no API token.

Migrations use the runtime image's JavaScript migrations and Sequelize; no CLI
installation or model synchronization is needed. A database-specific Lease
serializes jobs in the namespace. Renewal failure terminates execution. A journal
marks a migration before DDL; interrupted DDL blocks retries until inspected.
SequelizeMeta is the completion gate for new application Pods. Migration jobs
have no automatic retries, a 15-minute deadline, and retained logs. Use immutable
image tags so a new image creates a new migration Job.

For failed migrations, inspect Job logs and BgsMigrationJournal using migration
credentials. MariaDB DDL is not transactional. Repair/reconcile the failed
migration before clearing its journal entry and explicitly recreating the failed
Job. Never clear history blindly or run down migrations during Helm rollback.
Bootstrap/migration Job names include the Helm release revision as well as the
values hash. Each Helm upgrade runs fresh idempotent Jobs, including upgrades
where Skaffold substitutes image references after Helm rendering.
Only backward-compatible schema changes are safe during rolling application
upgrades. Existing SQL Database/User/Grant resources use cleanupPolicy Skip;
Redis/RabbitMQ PVCs and generated Secrets require explicit cleanup after uninstall.
Changing database identity requires deliberate credential/data migration; the
bootstrap refuses mismatched existing credentials.

Argo CD must apply all ordinary resources without adding waves that wait for BGS
Deployments before their bootstrap/migration Jobs. Do not auto-prune retained
credentials or PVCs. Rollback only to images compatible with the current schema.

## Validation

```sh
python3 tests/render.py
helm lint . -f values-local.yaml --set image.repository=bgs,image.tag=local
```

Integration acceptance includes fresh/repeated migrations, account data retention,
concurrent migration exclusion, competing worker consumers, Redis failover,
worldserver-shaped consumer access, public endpoint TLS and graceful shutdown. Native
client acceptance is a separate check. Worker quorum queues prevent broadcast to
every replica, but do not promise exactly-once delivery across broker failures.

With `certificate.enabled=true`, the chart creates one Certificate for
`publicService.hostname` in both the subject CN and DNS SAN, issued by `certificate.issuerRef` (default `bgs-ca`, kind
`Issuer`, group `cert-manager.io`). cert-manager creates and renews its Secret.
`certificate.secretName` defaults to `<BGS fullname>-tls`; both REST and frontend Pods use it. Conflicting `publicService.*Secret` overrides fail rendering.

With `certificate.enabled=false` (base/local default), supply existing Secrets
through `publicService.frontendSecret` and `publicService.restSecret`; separate names remain
supported. The chart does not create a TLS Secret in this mode. Each must contain
a matching `tls.crt` full chain and unencrypted
PEM `tls.key`. Local tooling additionally requires public `ca.crt`. Frontend and REST mounts
use a full Secret volume with mode 0440 and fsGroup 1000, allowing Node to reload
updates without a restart. Keep Secret updates mutable and verify renewed certificates at both public endpoints. No CA signing keys belong in these Secrets.

### Source addresses and IP bans

`security.ipBansEnabled` defaults to `true`; account bans and suspensions remain active. The frontend must observe the client source IP; web login checks that address from its server-issued ticket. The public Service uses `externalTrafficPolicy: Cluster` so every node announcing its address serves both ports (see [ADR 0001](docs/adr/0001-public-bgs-traffic-bypasses-gateway-api.md)); its load balancer must therefore forward without SNAT. With Cilium, set `publicService.annotations` to `service.cilium.io/forwarding-mode: dsr` (requires `bpf-lb-mode-annotation` and native routing). Chart 3.0.0 removed the Gateway API resources and renamed `gateway.*` to `publicService.*`; stale `gateway` values fail rendering. Its PROXY v2 mode needed Envoy Gateway; chart 3.1.0 brings PROXY v2 back for a TCP proxy outside the cluster (see [ADR 0003](docs/adr/0003-frontend-takes-proxy-v2-from-gcore-edge-proxy.md)). Set `security.ipBansEnabled=false` to disable enforcement without deleting bans.

#### Behind Gcore Edge Proxy

Gcore Edge Proxy opens its own TCP connections to the public Service, so every client would appear to come from a Gcore edge server. The frontend then takes the client address from a PROXY v2 header that Gcore sends before the TLS handshake. With `publicService.proxyProtocol: v2` the frontend accepts connections on 1119 only from trusted proxy networks and closes any that do not start with a valid header. REST needs no header: web login checks the address stored in the login ticket.

1. Create the BGS edge profile by hand in the Gcore portal; the SkyMist operator manages only the realms' profile. Use the Generic TCP Server profile with the public Service's IPv4 address as the origin, and map TCP 1119 with PROXY protocol v2 and TCP 443 with PROXY protocol off (TLS passes through to REST). Note the protected address Gcore assigns.
2. Make sure ConfigMap `skymist-trusted-proxy-networks` exists in the release namespace. The SkyMist operator writes it, with Gcore's published edge networks under key `trusted-networks`, when its realm network mode is `GcoreEdgeProxy`. The mount is not optional, so frontend Pods stay in `ContainerCreating` until it exists.
3. Lower the TTL of the `publicService.hostname` record, then upgrade with:

   ```yaml
   publicService:
     proxyProtocol: v2
     trustedProxyConfigMap:
       name: skymist-trusted-proxy-networks
     annotations:
       # Keep the existing annotations (DSR, Maglev, ...).
       external-dns.alpha.kubernetes.io/target: <protected address>
   ```

   From then on the frontend drops direct connections, so clients that still resolve the old address fail until their DNS cache expires. The frontend rereads the list every 30 seconds and keeps the last good one when the file is missing, empty or invalid. `publicService.trustedProxyCIDRs` adds networks that are fixed at startup; v2 needs at least one of the two sources, or rendering fails.
4. Publish no AAAA record for the hostname. Gcore Edge Proxy is IPv4 only, and IPv6 clients would reach the Service directly and be dropped.
5. Keep DSR. The frontend trusts a connection only when its TCP peer is a Gcore edge server, so it must see that peer's real address. Never add node or Pod networks to the trusted list to make up for SNAT: every direct connection would then come from a trusted address and could forge any client address.

REST terminates HTTPS in BGS to preserve legacy client header casing. The existing REST leaf Secret is mounted read-only and reloaded every 30 seconds. Health probes remain HTTP on 8081. IP bans work with TLS passthrough because REST uses the frontend address stored in each login ticket, rather than its HTTPS peer. Upgrading from HTTP backends briefly interrupts login; roll back the full Helm release to restore both transport ends together.
## Sequelize query traces

Set `logging.sql.enabled: true` to capture query traces in a rotating file in
each BGS Pod. Use an application image that supports `BGS_SQL_LOG_FILE`.
For a selected Pod, read its current file with:

```sh
kubectl -n <namespace> exec <pod> -c bgs -- cat /var/log/bgs/sql/sequelize.log
```

The same directory holds up to three archives with suffixes `.1` through `.3`.
Copy any diagnostics you need before replacing the Pod. The Pod-local volume
is discarded at replacement, including when switching the setting back to
`false`. Query traces may include inline values.
