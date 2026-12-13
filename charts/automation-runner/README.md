# automation-runner chart

The chart runs each routine in its own pod. For each routine it makes:

- a Deployment `automation-<routine>` with one replica and the strategy `Recreate`
- a NetworkPolicy `automation-<routine>` that allows no ingress, and egress only to cluster DNS and the connections of the routine
- a `CiliumNetworkPolicy` `automation-<routine>`, when the routine has an `http` or a `weather` connection and `http.egress.policy` is `cilium`
- an `MQTTUser` `<routine>`, when the routine has an MQTT connection and `mqttUser.create` is `true`
- a `HomeAssistantUser` `<routine>`, when the routine has a `home-assistant` connection and `homeAssistantUser.create` is `true`

The chart works with any MQTT broker. It can also get credentials from the MQTT add-on of [`windsorcli/core`](https://github.com/windsorcli/core).

## Requirements

- An MQTT broker that accepts MQTT v5 with a username and password, with or without TLS.
- A namespace for the release. The chart does not make it. The examples use `automations`.
- A ConfigMap `automations-python` in that namespace, with one file `<routine>.py` for each routine.
- DNS pods with the label `k8s-app: kube-dns` in `kube-system`.
- Cilium, for a routine with an `http` or a `weather` connection, unless `http.egress.policy` is `public`.

## Use your own broker

Set `mqtt.egress` to the broker, and give each routine a Secret:

```yaml
mqtt:
  egress:
    to:
      - ipBlock:
          cidr: 192.0.2.10/32
    port: 1883
routines:
  - name: pico-dimmer
    connections:
      mqtt:
        subscribe: ["lutron2mqtt/+/+/action"]
        publish: ["zigbee2mqtt/hall_light/set"]
        secretName: broker-login
```

`mqtt.egress.to` takes [NetworkPolicy peers](https://kubernetes.io/docs/concepts/services-networking/network-policies/). For a broker in the cluster, select its pods with `namespaceSelector` and `podSelector`, and set `port` to the port that the pods listen on. An `ipBlock` with the address of a Service does not match on many network plugins. A NetworkPolicy cannot match a hostname, so a broker with a changing address needs a wide `cidr`.

The Secret has the keys `host`, `port`, `username`, and `password`:

```bash
kubectl create secret generic broker-login --namespace automations \
  --from-literal=host=<broker host> --from-literal=port=1883 \
  --from-literal=username=<username> --from-file=password=<file with the password>
```

The file with the password MUST NOT end with a newline. Several routines MAY use one Secret, because each routine connects with its own client ID, `<namespace>-<routine>`.

The chart does not set access rules on your broker. The rules MUST let the user of each routine publish below `<namespace>-<routine>/`, where the routine publishes its status.

## Use the `core` broker

Set `mqttUser.create` to `true`:

```yaml
mqttUser:
  create: true
routines:
  - name: pico-dimmer
    connections:
      mqtt:
        subscribe: ["lutron2mqtt/+/+/action"]
        publish: ["zigbee2mqtt/hall_light/set"]
```

The chart then makes the `MQTTUser` resources from the topic lists of the routines. If `mqtt.egress.to` is empty, egress goes to the broker in the namespace `system-mqtt`.

This mode also requires:

- The MQTT add-on of `core`. The add-on MUST allow a user to read and write topics that another user exports. `core` v0.10.0 adds this and is not released yet.
- The label `mqtt.windsorcli.dev/clients: "true"` on the namespace of the release.

The username and the topic root of a routine are `<namespace>-<routine>`. Each username and topic root has one owner in the cluster. If an older `MQTTUser` holds one, `core` reports `Ready=False` on the newer `MQTTUser` and gives it no credential. For example, routine `b-c` in namespace `a` and routine `c` in namespace `a-b` both ask for `a-b-c`.

`core` writes the credential to the Secret `mqtt-user-<routine>`.

## Use TLS

Set `mqtt.tls.enabled` to `true`. The setting applies to every routine of the release. Each pod then verifies the certificate and the hostname of the broker, and no setting turns that check off. The chart does not support client certificates.

With your own broker, set `port` in the Secret to the TLS port, and give the CA when it is not a public one:

```yaml
mqtt:
  tls:
    enabled: true
    ca:
      configMap: broker-ca
```

```bash
kubectl create configmap broker-ca --namespace automations --from-file=ca.crt=<file with the CA>
```

The routines then trust only the CAs in that file. Without `mqtt.tls.ca.configMap`, they trust the public CAs of the image. The certificate of the broker MUST be valid for the `host` in the Secret.

With the `core` broker, `mqtt.tls.enabled` is sufficient:

- The routines connect to `mqtt.egress.port`, `8883` by default, and not to the port in the Secret.
- The routines trust the ConfigMap `cluster-ca`. `core` writes it into a namespace with the label `use-custom-ca: "true"`, so set that label on the namespace of the release.

The pod starts before the CA ConfigMap exists and connects when the ConfigMap appears. It reads the CA before each connect, so a new CA needs no restart.

## Connect a routine to Home Assistant

Add a `home-assistant` connection to a routine. List the services that it can call and the entities that it can read or target:

```yaml
homeAssistantUser:
  create: true
routines:
  - name: porch-light
    connections:
      home-assistant:
        services: ["light.turn_on", "light.turn_off"]
        entities: ["light.porch"]
```

With `homeAssistantUser.create`, the chart makes a `HomeAssistantUser` for each routine. Its access is `control` when `services` has items, and `read` otherwise. Core writes the Secret `home-assistant-user-<routine>` with the keys `type`, `url` and `token`, and the pod mounts it at `/etc/automation/home-assistant`. Without `create`, set `secretName` to a Secret that has the same keys.

Egress goes to the pods with the label `app.kubernetes.io/name: home-assistant` in the namespace `home-assistant`, on port `8123`. Set `homeAssistant.egress.to` to other NetworkPolicy peers, and `homeAssistant.egress.port` to another port. Without `create`, `homeAssistant.egress.to` is required.

## Connect a routine to an external host

Add an `http` connection to a routine. List each external host that the routine can call:

```yaml
routines:
  - name: blinds
    connections:
      http:
        - host: api.example.com
          port: 8443
          header:
            name: Authorization
            secretName: example-api
  - name: notify
    connections:
      http:
        - host: "*"
```

A `host` is a DNS name. It MUST NOT be an IP address, MUST NOT have a wildcard, and MUST NOT end in `.local` or `.cluster.local`. A routine has at most 8 entries, and each `host` occurs one time.

The entry `host: "*"` lets the routine call each public host on port 443. It MUST NOT have a `port` or a `header`. It MAY be in the same list as named hosts.

A `header` names a Secret in the namespace of the release. The chart does not make it: make it before the routine sends its first request. The pod mounts the key `secretKey` at `/etc/automation/http/<host>/header`, and the runtime sends its value as the header `name` to that host only. The pod starts when the Secret does not exist, and a request to that host then fails. The runtime reads the file at each request, so a new value needs no restart.

`http.egress.policy` sets how the chart limits the egress:

- `cilium`, the default, makes a `CiliumNetworkPolicy` for each routine with an `http` connection. It sends DNS through the DNS proxy of Cilium and allows each named host by name on its port. For `"*"`, it allows each public address on port 443. The chart removes the DNS rule from the NetworkPolicy of that routine. The chart fails when the cluster has no `cilium.io/v2` `CiliumNetworkPolicy` API.
- `public` is for a cluster with no Cilium. The NetworkPolicy of the routine allows each public address on each port of the routine. Only the runtime then limits the named hosts.

The public addresses exclude `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `100.64.0.0/10`, `fc00::/7` and `fe80::/10`. A rule by name has limits: the owner of a host can point its name at any address, and a CDN host can share its address with other hosts.

## Add the weather connection

Add `weather: {}` to the connections of a routine:

```yaml
routines:
  - name: blinds
    connections:
      weather: {}
location:
  latitude: "47.61"
  longitude: "-122.33"
```

The chart allows egress to `api.open-meteo.com` on port 443, under the
`http.egress.policy` rules in "Connect a routine to an external host". The routine does not list
the host under `http`. The chart adds no duplicate rule when the routine also
lists the host on port 443.

The pod mounts the home location at `/etc/automation/location`, with the files
`latitude` and `longitude`. Set `location.latitude` and `location.longitude`
together to make the Secret `automations-location`, or set `location.secretName`
to a Secret that you made with the keys `latitude` and `longitude`. The chart
fails when you set both ways, or only one of the two numbers. The mount is
optional: a routine with no location fails at `import weather`, and at `sun.on`.

The weather data is from [Open-Meteo.com](https://open-meteo.com/) under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The free API is for
non-commercial use only. See the [Open-Meteo terms](https://open-meteo.com/en/terms).

## Give routines the rooms file

The pod mounts the ConfigMap `home-rooms` in the namespace of the release at `/etc/automation/rooms`, and the runtime reads `rooms.yaml` from it. The mount is a folder, so the pod sees each change of the ConfigMap with no restart. The ConfigMap is optional: without it, routines find devices by the names that the bridges give.

## Set resources for a routine

A routine item can set `resources`. The chart starts from the value of `resources` and replaces each field that the routine sets, so the other routines keep the default. A routine that sets only `limits.memory` keeps the default CPU and memory requests:

```yaml
routines:
  - name: pico-dimmer
  - name: nightly
    resources:
      requests:
        memory: 128Mi
      limits:
        memory: 512Mi
```

Every pod then has CPU and memory requests and a memory limit, which the Kyverno policy `resource-limits-requests` requires. A routine can add a CPU limit, but it cannot remove a field of the default. The schema accepts only `cpu` and `memory` as quantities such as `250m`, `1`, or `256Mi`. Write a memory quantity as a string, because Helm can render a large number in exponent form.

The chart does not compare the values. If a routine sets `requests.memory` above the default limit of `128Mi` and sets no `limits.memory`, Kubernetes rejects the pod. Set both values.

## Values

| Key | Default | Description |
|---|---|---|
| `routines` | `[]` | At most 32 routines. |
| `routines[].name` | required | Unique. Lowercase letters, digits, and `-`, at most 32 characters. |
| `routines[].runtime` | `python` | `python` is the only runtime. |
| `routines[].connections.mqtt.subscribe` | `[]` | Topic filters that the routine reads. At most 64. |
| `routines[].connections.mqtt.publish` | `[]` | Topic filters that the routine writes. At most 63. |
| `routines[].connections.mqtt.rotation` | none | Change this string to get a new password. Needs `mqttUser.create`. |
| `routines[].connections.mqtt.secretName` | `mqtt-user-<routine>` | Secret with the credential. Not allowed with `mqttUser.create`. |
| `discovery.enabled` | `false` | Each routine with MQTT publishes one Home Assistant device message. Needs `mqttUser.create` and a `core` MQTT add-on that lets the user publish to `homeassistant/device/<namespace>-<routine>/config` and read `homeassistant/status`. |
| `mqttUser.create` | `false` | Make an `MQTTUser` for each routine that uses MQTT. |
| `mqtt.egress.to` | `[]` | NetworkPolicy peers of the broker. Required for MQTT unless `mqttUser.create` is `true`. |
| `mqtt.egress.port` | `8883` with TLS, `1883` without | Port that the broker listens on. |
| `mqtt.tls.enabled` | `false` | Connect with TLS and verify the broker. |
| `mqtt.tls.ca.configMap` | none, `cluster-ca` with `mqttUser.create` | ConfigMap with the CA of the broker. Needs `mqtt.tls.enabled`. |
| `mqtt.tls.ca.key` | `ca.crt` | Key of the CA in the ConfigMap. |
| `routines[].connections.home-assistant.services` | `[]` | Services as `<domain>.<service>` that the routine can call. At most 64. |
| `routines[].connections.home-assistant.entities` | `[]` | Entity IDs that the routine can read and target. At most 256. |
| `routines[].connections.home-assistant.events` | `[]` | Event types, such as `tag_scanned`, that the routine can trigger on. At most 16. Not `state_changed` or `call_service`. Needs a `mqtt` connection. The chart adds `homeassistant-events/<event_type>` to the subscribe filters and copies the types to the claim. |
| `routines[].connections.home-assistant.rotation` | none | Change this string to get a new token. Needs `homeAssistantUser.create`. |
| `routines[].connections.home-assistant.secretName` | `home-assistant-user-<routine>` | Secret with the credential. Not allowed with `homeAssistantUser.create`. |
| `homeAssistantUser.create` | `false` | Make a `HomeAssistantUser` for each routine that uses Home Assistant. |
| `homeAssistant.egress.to` | `[]` | NetworkPolicy peers of Home Assistant. Required unless `homeAssistantUser.create` is `true`. |
| `homeAssistant.egress.port` | `8123` | Port that Home Assistant listens on. |
| `routines[].connections.http[].host` | required | DNS name of an external host, or `"*"` for each public host on port 443. At most 8 entries. |
| `routines[].connections.http[].port` | `443` | Port of the host. Not allowed with `"*"`. |
| `routines[].connections.http[].header.name` | required with `header` | Name of the request header. Not allowed with `"*"`. |
| `routines[].connections.http[].header.secretName` | required with `header` | Secret with the header value. |
| `routines[].connections.http[].header.secretKey` | `value` | Key of the value in the Secret. |
| `routines[].connections.weather` | none | Set to `{}` to allow egress to `api.open-meteo.com` on port 443 and to turn on the `weather` module. |
| `location.secretName` | `""` | Secret with the keys `latitude` and `longitude`. Not allowed with the two numbers. |
| `location.latitude` | `""` | Latitude of the home in decimal degrees. Set it with `location.longitude`. |
| `location.longitude` | `""` | Longitude of the home in decimal degrees. Set it with `location.latitude`. |
| `http.egress.policy` | `cilium` | `cilium` limits egress by host name. `public` allows each public address on the ports of the routine. |
| `images.python.repository` | `ghcr.io/windsorcli/automation-runner-python` | Image of the runtime. |
| `images.python.digest` | set by the release | The chart pulls the image by digest only. Set it when you install the chart from source. |
| `timeZone` | `UTC` | Time zone of cron triggers, as an IANA name. |
| `routines[].resources` | none | Requests and limits of this routine. Each field that it sets replaces the field in `resources`. See [Set resources for a routine](#set-resources-for-a-routine). |
| `resources` | 10m CPU, 48Mi memory, 128Mi limit | Requests and limits of each routine pod. |

A filter MUST NOT start with `$`, and MUST NOT cover every topic, for example `#` or `+/#`.

## Topics and credentials

A routine can always publish below `<namespace>-<routine>/`, and it publishes its status to `<namespace>-<routine>/status`. The pod starts before its Secret exists and connects when the Secret appears. The chart holds no password.
