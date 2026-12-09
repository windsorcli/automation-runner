# automation-runner chart

The chart runs each routine in its own pod. For each routine it makes:

- a Deployment `automation-<routine>` with one replica and the strategy `Recreate`
- a NetworkPolicy `automation-<routine>` that allows no ingress, and egress only to cluster DNS and the broker
- an `MQTTUser` `<routine>`, when the routine has an MQTT connection

## Release status

The chart has no release. It MUST NOT be released until `windsorcli/core` ships the rule for borrowed topic filters ([windsorcli/core#3864](https://github.com/windsorcli/core/pull/3864)).

## Requirements

- The MQTT add-on of `windsorcli/core`, which has the `MQTTUser` resource and the broker in the namespace `system-mqtt`.
- A namespace for the release. The chart does not make it. The examples use `automations`.
- A ConfigMap `automations-python` in that namespace, with one file `<routine>.py` for each routine.

## Values

```yaml
images:
  python:
    digest: sha256:<digest of the image>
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
| `images.python.digest` | required | The chart pulls the image by digest only. |
| `timeZone` | `UTC` | Time zone of cron triggers, as an IANA name. |
| `resources` | 10m CPU, 48Mi memory, 128Mi limit | Requests and limits of each routine pod. |

A filter MUST NOT start with `$`, and MUST NOT cover every topic, for example `#` or `+/#`.

## Topics and credentials

The username and the topic root of a routine are `<namespace>-<routine>`. The routine can always publish below its root, and it publishes its status to `<namespace>-<routine>/status`.

`core` writes the credential to the Secret `mqtt-user-<routine>`. The pod starts before the Secret exists and connects when `core` writes it. The chart holds no password.
