# automation-runner chart

The chart runs each routine in its own pod. For each routine it makes:

- a Deployment `automation-<routine>` with one replica and the strategy `Recreate`
- a NetworkPolicy `automation-<routine>` that allows no ingress, and egress only to cluster DNS and the broker
- an `MQTTUser` `<routine>`, when the routine has an MQTT connection

## Requirements

- The MQTT add-on of `windsorcli/core`, which has the `MQTTUser` resource and the broker in the namespace `system-mqtt`. The add-on MUST allow a user to read and write topics that another user exports. `core` v0.10.0 adds this and is not released yet, so the chart has no release.
- A namespace for the release, with the label `mqtt.windsorcli.dev/clients: "true"`. The chart does not make it. The examples use `automations`.
- A ConfigMap `automations-python` in that namespace, with one file `<routine>.py` for each routine.

## Values

```yaml
timeZone: America/Denver
routines:
  - name: pico-dimmer
    connections:
      mqtt:
        subscribe: ["lutron2mqtt/+/+/action"]
        publish: ["zigbee2mqtt/hall_light/set"]
```

| Key | Default | Description |
|---|---|---|
| `routines` | `[]` | At most 32 routines. |
| `routines[].name` | required | Unique. Lowercase letters, digits, and `-`, at most 32 characters. |
| `routines[].runtime` | `python` | `python` is the only runtime. |
| `routines[].connections.mqtt.subscribe` | `[]` | Topic filters that the routine reads. At most 64. |
| `routines[].connections.mqtt.publish` | `[]` | Topic filters that the routine writes. At most 63. |
| `routines[].connections.mqtt.rotation` | none | Change this string to get a new password. |
| `images.python.repository` | `ghcr.io/windsorcli/automation-runner-python` | Image of the runtime. |
| `images.python.digest` | set by the release | The chart pulls the image by digest only. Set it when you install the chart from source. |
| `timeZone` | `UTC` | Time zone of cron triggers, as an IANA name. |
| `resources` | 10m CPU, 48Mi memory, 128Mi limit | Requests and limits of each routine pod. |

A filter MUST NOT start with `$`, and MUST NOT cover every topic, for example `#` or `+/#`.

## Topics and credentials

The username and the topic root of a routine are `<namespace>-<routine>`. The routine can always publish below its root, and it publishes its status to `<namespace>-<routine>/status`.

Each username and topic root has one owner in the cluster. If an older `MQTTUser` holds one, `core` reports `Ready=False` on the newer `MQTTUser` and gives it no credential. For example, routine `b-c` in namespace `a` and routine `c` in namespace `a-b` both ask for `a-b-c`.

`core` writes the credential to the Secret `mqtt-user-<routine>`. The pod starts before the Secret exists and connects when `core` writes it. The chart holds no password.
