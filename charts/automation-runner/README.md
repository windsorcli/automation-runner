# automation-runner chart

The chart runs each routine in its own pod. For each routine it makes:

- a Deployment `automation-<routine>` with one replica and the strategy `Recreate`
- a NetworkPolicy `automation-<routine>` that allows no ingress, and egress only to cluster DNS and the broker
- an `MQTTUser` `<routine>`, when the routine has an MQTT connection and `mqttUser.create` is `true`

The chart works with any MQTT broker. It can also get credentials from the MQTT add-on of [`windsorcli/core`](https://github.com/windsorcli/core).

## Requirements

- An MQTT broker that accepts MQTT v5 with a username and password, without TLS.
- A namespace for the release. The chart does not make it. The examples use `automations`.
- A ConfigMap `automations-python` in that namespace, with one file `<routine>.py` for each routine.
- DNS pods with the label `k8s-app: kube-dns` in `kube-system`.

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
| `mqttUser.create` | `false` | Make an `MQTTUser` for each routine that uses MQTT. |
| `mqtt.egress.to` | `[]` | NetworkPolicy peers of the broker. Required for MQTT unless `mqttUser.create` is `true`. |
| `mqtt.egress.port` | `1883` | Port that the broker listens on. |
| `images.python.repository` | `ghcr.io/windsorcli/automation-runner-python` | Image of the runtime. |
| `images.python.digest` | set by the release | The chart pulls the image by digest only. Set it when you install the chart from source. |
| `timeZone` | `UTC` | Time zone of cron triggers, as an IANA name. |
| `resources` | 10m CPU, 48Mi memory, 128Mi limit | Requests and limits of each routine pod. |

A filter MUST NOT start with `$`, and MUST NOT cover every topic, for example `#` or `+/#`.

## Topics and credentials

A routine can always publish below `<namespace>-<routine>/`, and it publishes its status to `<namespace>-<routine>/status`. The pod starts before its Secret exists and connects when the Secret appears. The chart holds no password.
