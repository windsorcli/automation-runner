# automation-runner

A Python runtime and Helm chart that run small user routines. A routine
reacts to MQTT messages and publishes commands.

The current release is v0.1.0. It publishes the image
`ghcr.io/windsorcli/automation-runner-python:0.1.0` and the chart
`oci://ghcr.io/windsorcli/charts/automation-runner` at version `0.1.0`.

## Install the chart

A release publishes the chart to
`oci://ghcr.io/windsorcli/charts/automation-runner` and the image to
`ghcr.io/windsorcli/automation-runner-python`. The chart sets the digest of
the image from the same release. Read the
[chart requirements](charts/automation-runner/README.md#requirements), then
install a version, such as `0.1.0`:

```bash
helm install automations oci://ghcr.io/windsorcli/charts/automation-runner \
  --version 0.1.0 --namespace automations --values values.yaml
```

### Verify the signatures

The release workflow signs the chart and the image with
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/).
Set `VERSION` to the chart version, then verify both:

```bash
VERSION=<version>
for artifact in charts/automation-runner automation-runner-python; do
  cosign verify "ghcr.io/windsorcli/$artifact:$VERSION" \
    --certificate-identity "https://github.com/windsorcli/automation-runner/.github/workflows/release.yaml@refs/tags/v$VERSION" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com
done
```

The image also has an SPDX SBOM for each platform and a build provenance
attestation:

```bash
cosign verify-attestation "ghcr.io/windsorcli/automation-runner-python:$VERSION" --type spdxjson \
  --certificate-identity "https://github.com/windsorcli/automation-runner/.github/workflows/release.yaml@refs/tags/v$VERSION" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com > /dev/null
```

```bash
gh attestation verify "oci://ghcr.io/windsorcli/automation-runner-python:$VERSION" \
  --repo windsorcli/automation-runner
```

## Write a routine

A routine named `hall-lights` is the file `hall-lights.py`. It can import
other files from the same directory. See [Share code between routines](#share-code-between-routines).

```python
from automation_runner import cron, log, mqtt


@mqtt.on("lutron2mqtt/+/+/action")
async def dim(event: mqtt.Message) -> None:
    if event.payload.get("action") == "press":
        await mqtt.publish("zigbee2mqtt/hall_light/set", {"brightness_step": -40})


@cron("0 23 * * *")
async def lights_off(event) -> None:
    log.info("lights off")
    await mqtt.publish("zigbee2mqtt/hall_light/set", {"state": "OFF"})
```

Do not start network work at import.

### Share code between routines

A routine imports a helper file with `import helper` or `from helper import x`,
where `helper.py` is in the same ConfigMap. Put a file that more than one
routine uses in the ConfigMap and import it from each routine. Use
absolute imports only: the runtime does not run a routine as part of a
package, so a relative import fails. The ConfigMap has no subdirectories.

Each pod reads the whole ConfigMap, so a routine can read the code of the
other routines. Do not put a secret in a routine file.

State in a helper module is not shared. Each routine runs in its own process
and gets its own copy.

### Triggers

| Trigger | The handler gets |
|---|---|
| `@mqtt.on(filter)` | `topic`, `payload`, `raw` and `retained`. `payload` is parsed JSON, or a string if the message is not JSON. |
| `@home_assistant.on_event(event_type, **match)` | A `HomeAssistantEvent` with `event_type`, `data`, `origin` and `time_fired`. See [React to Home Assistant events](#react-to-home-assistant-events). |
| `@home_assistant.on_state(entity_id)` | A `StateChange` with `entity_id`, `old`, `new` and `replayed`. See [React to state changes](#react-to-state-changes). |
| `@every(seconds=...)` | `scheduled_at`. The minimum interval is 1 second. |
| `@cron(expression)` | `scheduled_at`. |
| `@sun.on(event, offset=None)` | A `SunEvent` with `scheduled_at` and `event`. See [Follow the sun](#follow-the-sun). |
| `@timer` | `scheduled_at`. The handler runs one time for each `start`. See [Timers and waits](#timers-and-waits). |

Each handler is an `async` function. The filter of `mqtt.on` must be
inside a filter that the routine declares in `subscribe`.

A cron expression has five fields in the time zone of `TZ`. It accepts
numbers, `*`, `,`, `-` and `/`. A time that does not exist on a
daylight-saving day does not run. A repeated time runs one time, unless
the hour field is `*`.

Handlers run one at a time, in the order of arrival. A handler that must
wait uses `sleep` or `wait_for`, so other handlers run while it waits. See
[Timers and waits](#timers-and-waits). An `asyncio` task that a handler
starts runs at the same time as other handlers, and the runtime does not
catch its errors. The entry file can also define `async def
setup()` and `async def teardown()`. If `setup` raises, the runtime calls it
again, after 1 second at first and then at most every 60 seconds.

A handler does not get the stored message that the broker sends for a
retained topic on subscribe. Use `@mqtt.on(filter, retained=True)` to get
it. Then `event.retained` is true for that message.

### Timers and waits

A timer calls its handler one time, after a delay. Declare each timer at
import with `@timer`. A routine has at most 64 timers. A declaration after
import raises `RuntimeError`.

```python
from automation_runner import mqtt, timer


@timer
async def lights_off(event) -> None:
    await mqtt.publish("zigbee2mqtt/hall_light/set", {"state": "OFF"})


@mqtt.on("zigbee2mqtt/hall_motion")
async def moved(event: mqtt.Message) -> None:
    if event.payload.get("occupancy") is True:
        await mqtt.publish("zigbee2mqtt/hall_light/set", {"state": "ON"})
        lights_off.start(600)
```

| Call | Effect |
|---|---|
| `t.start(delay)` | Starts the timer. When the timer is active, `start` starts it again with the new delay. |
| `t.cancel()` | Stops the timer. It does nothing when the timer does not run. |
| `t.active` | `True` from `start` until the handler starts or `cancel`. |
| `t.remaining` | A `timedelta` until the timer ends, or `None`. |

`delay` is a number of seconds or a `timedelta`. It is more than 0 and at
most 7 days. Call `start` and `cancel` from a handler or from `setup`. The
handler of a timer never runs after `cancel`, also when the timer ended
before the `cancel`.

A handler can wait, and other handlers run while it waits:

| Call | Effect |
|---|---|
| `await wait_for(condition, timeout=...)` | Returns `True` when `condition()` is true. Returns `False` after `timeout`. |
| `await sleep(delay)` | Waits for `delay`. |

```python
from automation_runner import log, mqtt, wait_for

state: dict[str, str] = {}


@mqtt.on("zigbee2mqtt/garage_contact")
async def contact(event: mqtt.Message) -> None:
    state["door"] = "open" if event.payload.get("contact") is False else "closed"


@mqtt.on("buttons/garage")
async def open_door(event: mqtt.Message) -> None:
    await mqtt.publish("garage/door/set", "OPEN")
    if not await wait_for(lambda: state.get("door") == "open", timeout=30):
        log.warning("the garage door did not open")
```

`condition` is a function with no arguments that returns a `bool`. It
MUST be fast and MUST NOT do I/O. An `async` function raises `TypeError`.
`wait_for` calls `condition` at once. Then the runtime calls it again after
each next message or timer, also one that no handler gets. When `condition`
raises, `wait_for` raises the same exception.

`timeout` and `delay` are a number of seconds or a `timedelta`. They are
more than 0 and at most 24 hours. At most 64 handlers can wait at one
time. One more wait raises `RuntimeError`. A wait in `setup` or `teardown`
raises `RuntimeError`.

The runtime runs the code of one handler at a time. A wait lets the
code of other handlers run. Other `await` calls, such as `mqtt.publish`, do
not. Thus a value can change during a wait, but not between two other
lines. Read your values again after a wait. When a wait ends, its handler
continues before the next message.

The runtime does not keep timers or waits. When the routine restarts, each
timer stops and each wait ends with `asyncio.CancelledError`, so `finally`
blocks run. To act after a restart, keep a deadline in `state` and start
the timer again in `setup`.

### Publish

`await mqtt.publish(topic, payload, retain=False)` sends at QoS 1. It
sends `str` and `bytes` as they are, and other values as JSON. It returns
`True` when the broker has the message.

It returns `False` and logs an error when:

- the topic is not in `publish` and not under `<namespace>-<routine>/`
- `retain` is true outside `<namespace>-<routine>/`
- the topic is under `<namespace>-<routine>/state/`, which only `state` writes
- the routine sends more than 10 messages each second, after a burst of 50

It raises `mqtt.PublishError` when the runtime cannot deliver the message:

- the runtime has no broker connection, and none comes within 10 seconds
- the connection is lost while the message is in flight
- the broker refuses the message

The runtime does not queue the message or send it again. A handler that
must not lose the command lets the error leave the handler. The runtime
then logs the error with its stack trace and sets the status to `error`.
A handler can instead catch `mqtt.PublishError` to try again later or to
send a different message.

### Keep state

A routine keeps small values across a reload and a pod restart with the
`state` module. It needs an `mqtt` connection and no volume.

```python
from automation_runner import state


async def remember(event):
    await state.set("before_movie", {"sofa_lamp": {"state": "ON"}})


async def restore(event):
    saved = state.get("before_movie")
    if saved is not None:
        await state.delete("before_movie")
```

| Call | Effect |
| --- | --- |
| `state.get(key, default=None)` | Returns a copy of the value, or `default` when the key does not exist. It does not use the network. |
| `await state.set(key, value)` | Stores `value` for `key`. |
| `await state.delete(key)` | Removes `key`. It does nothing when the key does not exist. |
| `state.keys()` | Returns a sorted list of the keys. |

The keys that start with `control.` belong to [controls](#controls). `get`,
`set` and `delete` raise `ValueError` for one, and `keys()` does not list it.

A value is a `dict`, `list`, `str`, `int`, `float`, `bool`, or `None`.
`None` is a value, so `state.get("k", 1)` returns `None` after
`state.set("k", None)`. A change to the copy from `get` has no effect
until the routine calls `set`.

A key matches `[A-Za-z0-9_.-]` and has 1 to 64 characters. `set` raises
`ValueError`, and sends nothing, for a key that does not match, for a value
that is not JSON (`NaN` and `Infinity` included), and for a value over a
limit:

- 16 KiB of encoded JSON for one value
- 256 keys
- 256 KiB for all values together

Each `set` and `delete` sends one retained message to
`<namespace>-<routine>/state/<key>` at QoS 1, and counts against the publish
rate limit. The call waits for the broker to acknowledge the message, and
then changes the copy in memory. When the rate limit refuses the message, or
the broker does not take it, the call raises `state.PublishError` and the
copy keeps its old value. A handler can catch the error and try again.
`mqtt.publish` refuses a topic under `<namespace>-<routine>/state/`.

Before `setup`, the runtime reads the retained messages under
`<namespace>-<routine>/state/`. The load ends 1 second after the last
message, and at most 10 seconds after the subscription. At 10 seconds it
logs a warning. The routine is not ready until the load ends, so a start
takes at least 1 second more. A message that is not valid JSON or is over a
limit is not loaded. The runtime logs the key and the error class, and the
message stays on the broker. A call to `state` at import raises
`RuntimeError`, and so does each call of a routine with no `mqtt` connection.

Limits of the store:

- The broker writes retained messages to its volume every 5 minutes and when
  it stops. A crash of the broker loses the changes of the last 5 minutes. A
  loss of the volume loses all state. Do not keep data that the routine
  cannot make again.
- Each key is a separate message, with no transaction over more than one
  key. A failure after some `set` calls keeps the keys that the broker took.
- Write one key from one handler or task at a time. With two writers at once,
  the copy in memory and the broker can differ until the next load.
- A rename of a routine starts with no state. When you remove a routine, its
  keys stay on the broker, and a new routine with the same name loads them.

Do not keep a secret, a token, or a password in state. The broker stores
retained messages without encryption, and each user who can read the broker
volume or run a command in the broker pod can read them. The runtime does not
write a value to a log at the default log level.

### Controls

A routine declares settings that a person changes at run time, with no code
change and no restart. A control is a number, a choice, or a switch. It needs
an `mqtt` connection. It works over plain MQTT, and does not need Home
Assistant.

```python
from automation_runner import controls, mqtt

level = controls.number("night_level", min=0, max=100, step=5, default=20, unit="%")
mode = controls.select("mode", options=["auto", "manual"], default="auto")


@controls.on_change(level)
async def apply(change):
    await mqtt.publish("zigbee2mqtt/hall_light/set", {"brightness": change.new})
```

| Call | Effect |
| --- | --- |
| `controls.number(name, min=, max=, step=1, default=, unit=None)` | Declares a number from `min` to `max` in whole steps from `min`. |
| `controls.select(name, options=, default=)` | Declares a choice of 1 to 64 different strings. |
| `controls.switch(name, default=)` | Declares a boolean. |
| `@controls.on_change(control)` | Calls the handler with a `ControlChange` that has `name`, `old` and `new`, after the value changes. |
| `control.value` | The current value. It is the default until the runtime loads the stored value. |

A name matches `[a-z0-9_]` and has 1 to 32 characters. A routine declares at
most 16 controls, and the declaration runs when the file is imported. A
declaration raises `RegistrationError` for a bad name, a duplicate name, a
default that is not valid, or the name `enabled`.

The runtime stores each value in `state` under the key `control.<name>`, so a
value survives a reload and a restart. A value that is no longer valid, for
example after you narrow the range, falls back to the default. The runtime
removes the stored value of a control that the routine no longer declares.

Each control has two topics:

| Topic | Use |
| --- | --- |
| `<namespace>-<routine>/control/<name>` | The runtime publishes the value here, retained, at QoS 1. |
| `<namespace>-<routine>/control/<name>/set` | A person or a system publishes a command here, not retained. |

A switch is the text `ON` or `OFF`. A number is the decimal text, for example
`35`. A select is the text of the option. A command that is not valid, longer
than 64 bytes, or retained is refused: the runtime logs a warning and
publishes the current value again. A command with the current value changes
nothing and calls no handler. A change is stored and published first, and then
the `on_change` handlers run in the order of declaration.

Every routine with an `mqtt` connection also has the switch `enabled`, with
the default `ON`. While it is `OFF`:

- the runtime drops every trigger event, including timers and
  `home_assistant` state changes, and cancels the delays and waits that
  are running
- the `status` message reports `disabled`
- the controls still accept commands, and their `on_change` handlers still run

Test it with any MQTT client:

```bash
mosquitto_pub -t automations-pico-dimmer/control/night_level/set -m 35
```

#### Discovery in Home Assistant

With the chart value `discovery.enabled: true`, the runtime publishes one
Home Assistant device discovery message to
`homeassistant/device/<namespace>-<routine>/config`. The device has one entity
for each control, the switch `enabled`, and a `Status` sensor. Home Assistant
2024.11 or later reads this message. A control entity is unavailable while the
routine is `offline`.

The discovery message is not retained, because a routine MUST retain a
topic only under its own root. The runtime sends it at each start and each time Home
Assistant publishes `online` to `homeassistant/status`. When a routine stops
declaring a control, the next message removes the entity.

With `mqttUser.create`, the chart adds the discovery topic to the `publish`
filters and `homeassistant/status` to the `subscribe` filters. The broker
setup MUST allow the user to use these topics.

### Address devices by name

The `devices` module finds tuya2mqtt, lutron2mqtt, and Zigbee2MQTT devices by
name, so a routine does not hard-code a device ID:

```python
from automation_runner import devices

pico = devices.ref("Loft Pico")
lamp = devices.ref("tuya2mqtt/Desk Lamp")


@devices.on(pico, "button_1", "action")
async def pressed(event):
    await lamp.publish("switch_1", True)
```

Each bridge sends a retained list of its devices on
`<bridge>/bridge/devices`. The runtime reads the list only when a
`subscribe` filter covers that topic, for example `lutron2mqtt/#`. For
each bridge that no filter covers, it logs one warning.

A name matches, without case, one of these:

- the `name_by_user` that the rooms file gives the device
- the device key `<bridge>/<name>`, for example `lutron2mqtt/Loft Pico`
- the name that the bridge gives the device

`devices.ref(name, area=None)` returns a ref. The ref resolves at each
use, so a device that you pair later needs no restart. An `area` matches
an area ID or an area name, and selects one device from two with the
same name. When the name matches no device or more than one,
`ref.resolve()` raises `devices.DeviceError`, and the message names the
devices.

| Call | Result |
|---|---|
| `ref.resolve()` | The `Device`, with `bridge`, `id`, `name`, `key`, `name_by_user`, `area_id`, `floor_id` and `labels`. |
| `ref.topic(key, suffix="set")` | `<bridge>/<id>/<key>/<suffix>`. For a Zigbee device: `zigbee2mqtt/<ieee_address>/<suffix>`. |
| `await ref.publish(key, payload)` | Sends `payload` to `ref.topic(key)` with `mqtt.publish`. For a Zigbee device, it sends `{key: payload}`. |
| `await ref.light(state=, brightness=, color_temp=, color=)` | Sets a light or switch from the `exposes` of the device; see [Lights](#lights). Returns `False` when a message was refused or dropped. |
| `devices.find(area=, floor=, label=, bridge=)` | Each device that matches all of the filters that you give. |
| `@devices.on(ref, key, suffix="state")` | Calls the handler for messages on the topic of the device. |

`devices.on` subscribes to `<bridge>/+/<key>/<suffix>`, and that filter
must be inside a `subscribe` filter. A ref with a device key uses only
the bridge of the key. When a message arrives and the ref does not
resolve, the runtime logs an error and skips the message. At start, the
runtime waits up to 30 seconds for the device lists, then logs an error
for each `devices.on` ref that does not resolve.

#### Zigbee2MQTT devices

The resolver reads `zigbee2mqtt/bridge/devices` when a `subscribe` filter
covers it, for example `zigbee2mqtt/#`. It skips the coordinator, disabled
devices, and entries with no `ieee_address` or `friendly_name`. The base
topic is always `zigbee2mqtt`. A routine reads the `definition.exposes` of
a device from `ref.resolve().exposes`.

The device ID is the `ieee_address`, and the bridge name is the
`friendly_name`. A Zigbee device has two device keys, `zigbee2mqtt/<friendly_name>`
and `zigbee2mqtt/<ieee_address>`, and a name matches either one. An entry
of the rooms file MAY use either key. Use the IEEE key: it does not change
when you rename the device. When the file has an entry for each key of one
device, the runtime uses the entry with the IEEE key and logs a warning. A
ref or entry with the old `friendly_name` stops matching after a rename.

```python
from automation_runner import devices

neon = devices.ref("zigbee2mqtt/0x00124b0023b88a5b")


@devices.on(neon, "state")
async def changed(event):
    if event.payload == "ON":
        await neon.publish("brightness", 254)
```

A command goes to `zigbee2mqtt/<ieee_address>/set` as the JSON object
`{key: payload}`, so a rename does not misroute it. `group.publish` sends one
message for each Zigbee member. To send several keys in one message, use
`mqtt.publish(ref.topic("state"), {...})`.

`devices.on` subscribes to `zigbee2mqtt/#`, or to `zigbee2mqtt/+` when only
that filter is in `subscribe`. The `+` filter does not match a `friendly_name`
with a `/`, so the runtime logs a warning when it uses `+`. A Zigbee device has one state topic,
`zigbee2mqtt/<friendly_name>`, with a JSON object. The runtime reads `key`
from the object and calls the handler with `payload` set to the value
and `raw` set to the whole message. The handler runs when the value
differs from the last value that the worker saw for that device and key.
The first value counts, and a reload clears the values. For the key
`action`, the handler runs for each message that has a non-empty `action`.
A suffix other than `state` on a ref or group with an explicit
`zigbee2mqtt` bridge raises `RegistrationError`. Other refs and groups skip
Zigbee devices for that suffix. `group.member(topic)` returns the member
whose state topic is `topic`.

#### Device groups

A group is every device of an area, a floor, or a label. The group
resolves at each use, so a device that you add to the rooms file needs
no restart. Making a group reads no network, and it works when Home
Assistant is not running.

```python
from automation_runner import cron, devices

kitchen = devices.select(area="Kitchen", label="light")


@cron("0 18 * * *")
async def evening(event):
    await kitchen.publish("brightness", 60)
```

| Call | Result |
|---|---|
| `devices.in_area(name)` | The devices in the area. |
| `devices.on_floor(name)` | The devices in the areas of the floor. |
| `devices.with_label(name)` | The devices with the label. A label of an area does not count, because an area has no labels. |
| `devices.select(area=, floor=, label=, bridge=)` | The devices that match each argument that you give. Give at least one. |
| `group.devices()` | The members as `list[Device]`, in the order of the resolver. |
| `await group.publish(key, payload)` | Sends `payload` to the `set` topic of `key` of each member, with `mqtt.publish`. |
| `await group.light(state=, brightness=, color_temp=, color=)` | Sets the light or switch of each member; see [Lights](#lights). Returns the members whose message was refused or dropped. |
| `group.member(topic)` | The member that the topic addresses, or `None`. |
| `@devices.on(group, key, suffix="state")` | Calls the handler for messages of each member. |

A name must be an ID or a name in the rooms file. Otherwise the call
raises `RegistrationError` at import, and `ValueError` after import, so
a spelling error does not give an empty group. An empty group is not an
error: `publish` sends nothing and logs a warning.

`group.publish` sends one message for each member, so the publish rules
and the rate limit apply to each message. A group with more than 50
members raises `ValueError` before it sends. Split a larger group, for
example by area. The call returns the list of members whose message a
publish rule refused or dropped. When the runtime cannot deliver a
message to the broker, it sends the messages to the other members and
then raises `PublishError`.

`devices.on` with a group subscribes as it does for a ref. It calls the
handler only when the device of the topic is a member, and drops the
messages of the other devices. The handler gets the `mqtt.Message`;
`group.member(event.topic)` returns the device.

#### Lights

`ref.light` and `group.light` set a light with one vocabulary for Tuya,
Lutron, and Zigbee2MQTT devices, so one call sets a room with all three.
Each call needs at least one argument.

```python
room = devices.in_area("Studio")


@cron("0 22 * * *")
async def dim(event):
    await room.light(brightness=20, color_temp=2700)
```

| Argument | Value |
|---|---|
| `state` | `"ON"` or `"OFF"`. |
| `brightness` | A percent from 0 to 100. 0 turns the light off. 1 to 100 turns it on at that level. |
| `color_temp` | Kelvin, from 1000 to 10000. |
| `color` | `"#RRGGBB"`. |

A value out of range, or `state="OFF"` with a brightness of 1 or more,
raises `ValueError` before the call sends a message. A brightness of 1 or
more never sends `state`, because the device turns on at that level.

The runtime reads the first `light` expose of the device, or the first
`switch` expose when there is no `light`, from `bridge/devices` of the
bridge. Each bridge must publish `exposes`: tuya2mqtt and lutron2mqtt in
each item, and Zigbee2MQTT in `definition.exposes`. The runtime maps each value to
the range of the device:

- `brightness` becomes `round(percent * value_max / 100)`, held to the range
  of the feature and to 1 or more. A device with no brightness feature gets
  the `value_on` of its state feature.
- `color_temp` on Zigbee2MQTT becomes mireds, `round(1e6 / K)`, held to the range
  of the feature. With `kelvin_min` and `kelvin_max` on the feature, the
  value is a linear map of the Kelvin value into `value_min` to `value_max`.
- `color` becomes CIE x/y for a `color_xy` feature.

A Zigbee2MQTT device gets one JSON object on `zigbee2mqtt/<ieee_address>/set`.
Tuya and Lutron devices get one message for each property, in the order
state, brightness, color_temp. The runtime skips a value that the device has no
feature for and logs it at debug level. A device with no `light` or
`switch` expose is skipped by a group at debug level, and raises
`ValueError` with the device key from a ref. `group.light` returns the
members whose message was refused or dropped, as `group.publish` does.

#### The rooms file

The runtime reads floors, areas, labels and device names from
`/etc/automation/rooms/rooms.yaml`. The chart mounts it from the
ConfigMap `home-rooms`. The runtime reads the file again when it
changes. When the file is not valid, the runtime logs an error and
keeps the last valid file.

```yaml
floors:
  - floor_id: upstairs
    name: Upstairs
areas:
  - area_id: loft
    name: Loft
    floor_id: upstairs
labels:
  - label_id: night_light
    name: Night light
devices:
  - device: lutron2mqtt/Loft Pico
    name_by_user: Upstairs Pico
    area_id: loft
    labels: [night_light]
  - device: lutron2mqtt/Hall Dimmer
    area_id: null
```

Each ID has only `a-z`, `0-9` and `_`. Each device key and each
`name_by_user` occurs one time. `area_id: null` removes the area that
the bridge gives the device. A device with no entry gets the area from
its bridge: the area with the same name, or else the bridge area name as
an ID, for example `main_hall` for `Main Hall`. The runtime skips entries
with `identifier` in place of `device`.

### Control Home Assistant

A routine that has a `home-assistant` connection reads entity states and calls services:

```python
from automation_runner import home_assistant


async def setup():
    light = home_assistant.state("light.hall")
    if light and light.state == "off":
        await home_assistant.call("light.turn_on", "light.hall", {"brightness": 128})
```

`home_assistant.state(entity_id)` returns the last state that the runtime received, or `None` when Home Assistant has no such entity. The result has `state`, `attributes`, `last_changed` and `last_updated`. It raises `home_assistant.HomeAssistantError` for an entity that is not in `entities`.

`await home_assistant.call(service, entity_id=None, data=None, response=False)` calls the service `<domain>.<service>`. `entity_id` is one entity ID or a list of them. It returns the service response when `response` is true.

It raises `home_assistant.CallRefused` when:

- the service is not in `services`
- an entity is not in `entities`
- `data` has `entity_id`, `area_id`, `device_id`, `floor_id` or `label_id`, so a target cannot bypass the rules
- the routine sends more than 10 calls each second, after a burst of 50

It raises `home_assistant.HomeAssistantError` when the runtime has no connection and none comes within 10 seconds, when the connection is lost during the call, when Home Assistant does not answer within 30 seconds, or when Home Assistant refuses the call.

The runtime logs a warning when the `url` in the Secret is `http://` and the host is not a private address, because the token then travels unencrypted. Use `https://` for such a host.

The routine is ready when the runtime has authenticated and received the first state message. The runtime reconnects with the same back-off as MQTT. It writes no token, state attribute or service response to the log at the default level.

The `test` command has no Home Assistant, so `state` and `call` raise `RuntimeError` there, and `on_state` raises `RegistrationError`.

#### React to state changes

`@home_assistant.on_state(entity_id)` calls the handler for each state change of an entity. It takes one entity ID or a list of them. An entity that is not in `entities` is an error when the entry file loads.

```python
from automation_runner import home_assistant


@home_assistant.on_state("binary_sensor.front_door")
async def door(event: home_assistant.StateChange) -> None:
    if event.new and event.new.state == "on":
        await home_assistant.call("light.turn_on", "light.hall")
```

`StateChange` has these fields:

| Field | Value |
|---|---|
| `entity_id` | The entity ID. |
| `old` | The `State` before the change, or `None` when the entity is new. |
| `new` | The `State` after the change, or `None` when the entity is removed. |
| `replayed` | `True` when the change comes from a reconnect. |

A `State` has `state`, `attributes`, `last_changed` and `last_updated`. A change of an attribute only also calls the handler, with the same `state` in `old` and `new`.

When the connection to Home Assistant stops, for example when Home Assistant restarts, the runtime does not get the changes of the gap. After it connects again, it calls the handlers one time with `replayed=True` for each entity whose `state` or `last_changed` differs from memory. `old` is the state in memory and `new` is the current state. A routine gets the last state of the gap, not each change in it. The first connect of a worker does not replay.

### React to Home Assistant events

A routine with a `home-assistant` connection gets state changes from `on_state`. A user that is not an admin cannot subscribe to other events, so the access driver in the Home Assistant pod relays the event types that the routine lists in `events` to MQTT. The routine needs a `mqtt` connection, and the chart adds the subscribe filter `homeassistant-events/<event_type>` for each type. The chart refuses `state_changed` and `call_service`.

`@home_assistant.on_event(event_type, **match)` calls the handler for each relayed event of one type. The type must be in `events`, or the entry file fails to load. Each keyword argument must equal the item of the event `data` with the same key. Otherwise the runtime does not call the handler.

```python
from automation_runner import devices, home_assistant

garage = devices.ref("Garage door")


@home_assistant.on_event("mobile_app_notification_action", action="CLOSE_GARAGE")
async def close_garage(event: home_assistant.HomeAssistantEvent) -> None:
    await garage.publish("control", "close")
```

The handler gets a `HomeAssistantEvent`:

| Field | Value |
| --- | --- |
| `event_type` | The event type. |
| `data` | The `data` of the event, as a `dict`. |
| `origin` | `LOCAL` or `REMOTE`. |
| `time_fired` | An aware `datetime`. |

A message that is not a JSON object with these fields goes to no handler, and the runtime logs its topic. A routine gets an event at most one time. The persistent MQTT session keeps the events of up to 60 seconds while the routine is down. Home Assistant events that happen while the relay or the routine is down for longer are lost. A routine that has `events` and no `services` or `entities` does not open a WebSocket to Home Assistant, so it runs when Home Assistant does not run.

The `test` command has no Home Assistant connection, so `on_event` raises `RegistrationError` there.

While Home Assistant starts, an entity can go to `unavailable` or `unknown` and then back. The handler gets these changes. A handler SHOULD ignore these two states.

### Call an HTTP API

A routine that has an `http` connection sends HTTPS requests to its declared
hosts. Get a client for each host when the routine is imported:

```python
from automation_runner import every, http

api = http.client("api.example.com")


@every(seconds=300)
async def poll(event):
    response = await api.get("/v1/items", params={"limit": 10})
    response.raise_for_status()
    items = response.json()
```

`http.client(host)` raises `RegistrationError` for a host that is not in
`connections.http`, and `RuntimeError` after the import. A client has the
methods `get`, `post`, `put`, `patch` and `delete`. Each takes a path that
starts with `/`, and the keyword arguments `params`, `json`, `content`,
`headers` and `timeout`. The client sends each request with HTTPS to the
declared host and port, and verifies the certificate with the CA bundle of the
image. It has no plain HTTP and no custom CA.

When the host has a `header`, the client reads the value from the Secret at
each request and adds the header. The code cannot read this header. A request
header with the same name, or a `Host` header, raises `ValueError`.

A routine with the `"*"` entry also gets the open client. Its methods take a
full URL. The module functions `http.get`, `http.post`, `http.put`,
`http.patch` and `http.delete` use it:

```python
from automation_runner import http

web = http.client("*")


async def notify():
    await web.post("https://hooks.example.org/home", content="Door open")
    status = await http.get("https://api.example.org/v1/status")
```

The URL MUST use `https` and port 443. Its host MUST NOT be an IP address,
and MUST NOT end in `.local`. Another URL raises `ValueError`. The open
client never adds a header from a Secret, also for a declared host.

A client follows at most 3 redirects. The client of a named host follows a
redirect only to the same host and port. The open client follows a redirect
only to a URL that obeys the rules above, and removes the `Authorization` and
`Cookie` headers when the host changes. Another redirect raises
`http.StatusError`. A 301, 302 or 303 redirect continues as a `GET` with no
body.

A response has `status`, `headers`, `content`, `text`, `json()` and
`raise_for_status()`. These limits apply to all requests of the routine
together:

| Limit | Value |
|---|---|
| Timeout | 10 seconds. `timeout` can set more than 0 and at most 30 seconds. The time includes each redirect. |
| Response size | 1 MiB. |
| Request body | 256 KiB. A larger body raises `ValueError`. |
| Rate | 1 request each second, after a burst of 10. |
| Requests in flight | 4. |

The client does not queue a request. Each error is a subclass of
`http.HTTPError`:

| Error | Cause |
|---|---|
| `http.Timeout` | The request took longer than its timeout. |
| `http.ConnectionFailed` | DNS, TCP or TLS failed. The egress policy drops a request to a host that is not declared, which also gives this error. |
| `http.ResponseTooLarge` | The response is larger than 1 MiB. |
| `http.RateLimited` | The routine is above the rate or the limit of requests in flight. |
| `http.StatusError` | `raise_for_status()` found a status of 400 or more, or a redirect broke the rules. It has `status`. |

Each `await` on a request is a wait, as in [Timers and waits](#timers-and-waits):
other handlers of the routine run while the request waits. When the routine
is disabled, the request stops and raises `RoutineDisabled`. In `setup` and
`teardown`, a request does not let other handlers run.

The runtime logs each request at the `INFO` level with the method, the host,
the status and the time. It does not log the path, the query string, a
header or a body. A redirect to another host keeps only the `Accept`,
`Accept-Language`, `Content-Type` and `User-Agent` headers of the request. An `http` connection does not change whether the routine is
ready.

The `test` command has no `http` connection, so `http.client` raises
`RegistrationError` there.

### Follow the sun

The `sun` module runs a handler at dawn, sunrise, noon, sunset, or dusk. The
runtime computes the times from the home location, with no Home Assistant and
no network. It reads the location from the files `latitude` and `longitude` in
`/etc/automation/location`, as the [weather](#get-the-weather) module does.

```python
from automation_runner import devices, sun

porch = devices.ref("Porch light")


@sun.on("sunset", offset="-30m")
async def porch_on(event: sun.SunEvent) -> None:
    await porch.publish("light_switch", "ON")


@sun.on("sunrise")
async def porch_off(event: sun.SunEvent) -> None:
    await porch.publish("light_switch", "OFF")
```

| Call | Result |
| --- | --- |
| `@sun.on(event, offset=None)` | Runs the handler each day at the event plus the offset. |
| `sun.next(event, offset=None)` | The next time, as an aware `datetime` in the zone of `TZ`. It is `None` when the event does not occur in the next 366 days. |
| `sun.is_up()` | `True` when the center of the sun is above the horizon of sunrise and sunset. |

| Event | Sun elevation |
| --- | --- |
| `dawn` | -6° before sunrise |
| `sunrise` | -0.833° rising |
| `noon` | the highest point |
| `sunset` | -0.833° setting |
| `dusk` | -6° after sunset |

An offset is a `datetime.timedelta`, or a string with an optional sign, a
number, and the unit `s`, `m`, or `h`, for example `"-30m"` or `"+1h"`. Its
absolute value is at most 6 hours. A wrong event or offset raises
`RegistrationError` at import. The handler gets a `SunEvent`; its
`scheduled_at` is the time of the sun event plus the offset, in the zone of
`TZ`.

The runtime puts a sun handler on the same timer path as `cron`. It does not
run a time that passes while the worker is not running. A reload computes the
times again. When a day has no sunrise or no sunset, the runtime uses the next
day that has one. When an event does not occur in the next 366 days, the runtime
logs an error at start and does not run the handler.

The routine fails at import with `RegistrationError` when `sun.on` finds no
valid location. `sun.next` and `sun.is_up` raise `RuntimeError` in that case.
A routine that does not use `sun` needs no location. Two decimals of latitude
and longitude are enough: a change of 0.01° moves the times by less than 5
seconds. The times can differ from those of Home Assistant by up to 1 minute.
The runtime does not use the elevation of the home or the horizon of the site.

### Get the weather

Add `weather: {}` under `connections` in the routine. The chart then allows
egress to `api.open-meteo.com` on port 443. List no host under `http` for it.
The module reads the home location from the files `latitude` and `longitude`
in `/etc/automation/location`.

```python
from automation_runner import log, weather


async def check() -> None:
    now = await weather.current()
    log.info("outside: %s C", now.temperature_c)
    for day in await weather.forecast(days=3):
        log.info("%s: %s C to %s C", day.date, day.temperature_min_c, day.temperature_max_c)
```

| Call | Result |
| --- | --- |
| `await weather.current()` | The current conditions. |
| `await weather.hourly(hours=24)` | A list of hourly forecasts. `hours` is 1 to 48. |
| `await weather.forecast(days=3)` | A list of daily forecasts. `days` is 1 to 7. |

Each field name has its unit as a suffix, for example `temperature_c`,
`wind_speed_ms` and `precipitation_mm`. Each result has `fetched_at`, `stale`
and `attribution`.

The runtime keeps each response for 15 minutes. When Open-Meteo fails, the
calls return the last response for up to 3 hours, with `stale` set to `True`,
and log one warning for each failure. After 3 hours, or with no response,
they raise `weather.Unavailable`. After a failure, the runtime sends no new
request for 5 minutes. The module shares the limits of the `http` module:
1 request each second, 4 requests at one time, 1 MiB for a response and 10
seconds for a request.

`import weather` raises `RegistrationError` when the routine has no `weather`
connection, or when the location files are missing or not valid. Each
`await` is a wait, as in [Timers and waits](#timers-and-waits). The runtime
logs no coordinates and no response.

The weather data comes from [Open-Meteo.com](https://open-meteo.com/) under
the [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) license. Show
the text in `weather.ATTRIBUTION` where you show the data. The free API is for
non-commercial use only. See the [Open-Meteo terms](https://open-meteo.com/en/terms).

### Test a routine on your machine

`python -m automation_runner test` runs a routine file with no broker and no
cluster. It runs `setup`, delivers each test event, runs `teardown`, and
prints each publish as a JSON line, the `state` writes included. The exit code is 1 if a handler raised.
Run it from a clone after `uv sync --frozen`:

```bash
PYTHONPATH=src uv run python -m automation_runner test hall-lights.py \
  --message lutron2mqtt/hall/dimmer/action '{"action": "press"}'
```

```json
{"topic": "zigbee2mqtt/hall_light/set", "payload": {"brightness_step": -40}, "retain": false}
```

`--fire <function>` fires the `every`, `cron`, `sun`, or `timer` handler with that
function name, for example `--fire lights_off`. Messages go first, then fires.
A timer that a handler starts does not run by itself. The run checks each
`wait_for` condition after each event. Before `teardown`, it cancels each
wait that did not end.
`--subscribe` and `--publish` repeat, and apply the filters of the
deployment: a publish outside `--publish` and the routine's own topics
prints with `"refused": true`. Without them, the run accepts any valid topic.

`--location <folder>` gives the folder with the files `latitude` and
`longitude` for `sun` calls.

`--rooms <file>` gives the rooms file for `devices` calls. A `--message`
on `<bridge>/bridge/devices` sets the device list of that bridge.

In a pytest test, call `automation_runner.testing.run_routine(path, events)`.
Its `rooms` argument is the rooms file, and `location` is the location folder.
It returns `Result.published` and `Result.errors`.

## What the runtime does

The MQTT client ID is `<namespace>-<routine>`, and the same name is the root of
the routine's own topics. The session is persistent and expires 60 seconds
after a disconnect. The runtime acknowledges a message after its handlers
return. The broker sends a QoS 1 message again if a restart interrupts it, so
a handler can get the same message a second time. A QoS 0 message that
arrives during a restart is lost. Many devices publish at QoS 0.

While the routine does not load, or `setup` fails, the runtime discards the
messages that arrive.

The runtime checks the code files of the routine every 10 seconds. These are
`<routine>.py` and each file that it imports, directly or through another
helper. The runtime finds the imports in the source, including an import
inside a function, so an edit to an unrelated file does not restart the
routine. A name that a routine builds at run time, for example with
`importlib.import_module`, is not found: import the file by name too. On a
change the runtime calls `teardown` and starts a new process. Data in memory
is lost, but not the data in `state`. An edit to a helper restarts each routine that imports it.

The worker touches a heartbeat file every second from its event loop. A
handler that blocks the event loop, for example with `time.sleep` or a
synchronous network call, stops the heartbeat. After 30 seconds without a
heartbeat the runtime logs an error, kills the process without calling
`teardown`, and starts a new one. A handler MUST NOT block the event loop for
30 seconds or more.

The runtime publishes a retained message to
`<namespace>-<routine>/status`:

```json
{"state": "running", "error": null, "last_error": null, "restart": null, "code_sha256": "…", "runtime": "python", "version": "…"}
```

`state` is `starting`, `running`, `error`, `disabled` or `offline`. `offline`
means that the process has no broker connection. `disabled` means that the
`enabled` switch of the routine is off and the state is not `error`. See [Controls](#controls). The state is `error` while the last run
of a handler failed. It returns to `running` (or `starting`, before the routine
is ready) when any handler run succeeds. `error` holds the class and the
handler name of the failure that causes the `error` state, and is `null` in
any other state. A failure outside a handler, such as a refused subscription,
keeps the `error` state until the process restarts.

`last_error` holds the class, the handler name, and the UTC `time` of the most
recent failure. It stays after the routine recovers, so a monitor can tell a
past error from a current one. It is `null` after a restart, because the new
process has not seen an error. `restart` is `unresponsive` when the process
replaces one that stopped responding, and `null` otherwise.

Logs are JSON lines on stdout. A stack trace does not include the
exception message, because it can hold message data. Set
`AUTOMATION_LOG_LEVEL=DEBUG` to include it.

## Run the image

| Variable | Value |
|---|---|
| `AUTOMATION_ROUTINE` | The routine name. Required. |
| `AUTOMATION_NAMESPACE` | The pod's namespace. The default is `automations`. |
| `AUTOMATION_MQTT` | `{"subscribe": [...], "publish": [...]}`. Leave it unset for a routine without MQTT. |
| `AUTOMATION_MQTT_TLS` | `true` to connect with TLS. The runtime verifies the certificate and the hostname of the broker. The default is `false`. |
| `AUTOMATION_MQTT_CA_FILE` | A file with the CAs to trust. Needs TLS. The default is the public CAs of the image. |
| `AUTOMATION_MQTT_PORT` | Replaces the port in the `port` file. |
| `AUTOMATION_HOME_ASSISTANT` | `{"services": [...], "entities": [...], "events": [...]}`. At most 64 services, 256 entities and 16 event types. Leave it unset for a routine without Home Assistant. |
| `AUTOMATION_HOME_ASSISTANT_SECRET_DIR` | Replaces `/etc/automation/home-assistant`. |
| `TZ` | The time zone for `cron` and `sun`. The default is UTC. |
| `AUTOMATION_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. The default is `INFO`. |

| Mount | Content |
|---|---|
| `/etc/automation/code` | The code files. |
| `/etc/automation/mqtt` | The files `host`, `port`, `username` and `password`. The runtime reads them before each connect. |
| `/etc/automation/home-assistant` | The files `type` (`home-assistant`), `url` and `token`. The runtime reads them before each connect. |
| `/tmp` | A writable directory. |

`python3 -m automation_runner ready` exits with 0 when the routine is
imported, `setup` returned, and the broker connection is up. Use it as the
readiness probe.

## Development

Install [uv](https://docs.astral.sh/uv/). Then run these commands:

```bash
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

The broker tests need the `mosquitto` program. Without it, set
`AUTOMATION_TEST_BROKER_IMAGE` to a Mosquitto image to run them in Docker.
If neither is available, pytest skips them. On Ubuntu, AppArmor stops the
packaged `/usr/sbin/mosquitto` from reading the test config. Put a copy of
the program earlier in `PATH`.

Build the image with the runtime base from `base/apko.lock.json`. The
Dockerfile has no default for the `runtime` stage, so a plain `docker build`
fails. This command needs apko:

```bash
docker buildx build -t automation-runner-python \
  --build-context "runtime=$(scripts/build-base.sh "$(mktemp -d)")" .
```

To test the release workflow, run it by hand with
`gh workflow run release.yaml --ref <branch>`. A manual run builds, scans and
packages, and publishes nothing.

## License

[MPL-2.0](LICENSE)
