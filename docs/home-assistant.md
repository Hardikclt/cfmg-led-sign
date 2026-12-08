# Install on Home Assistant OS

The app runs on `amd64` or `aarch64`. Keep the controller and Home Assistant on the same reachable private network. The app connects out to the sign, Discord and, if configured, the private MQTT broker.

## Install the app

Use one of the following installation methods.

- **From a local copy.** Copy the entire `cfmg_sign_app` directory into `/local_apps` on Home Assistant. If you use the Samba share app, open its `local_apps` share and copy the folder there. Older installations may show `addons` instead. In the app store's top-right menu select **Check for updates**, then install **CFMG LED Sign** from **Local apps**. [Local app installation reference](https://contributors.home-assistant.io/apps/first-app/#1-get-access-to-the-local-apps-folder)
- **From a Git repository that Supervisor can read.** In Home Assistant, go to **Settings → Apps → Install app**. Open the top-right menu, select **Repositories**, and add the Git URL. Select **CFMG LED Sign** in the **Cape Fear Makers Guild Apps** section and click **Install**. The Supervisor builds the container on the Home Assistant host. [Repository installation reference](https://contributors.home-assistant.io/apps/guides/repository/#add-a-repository-to-home-assistant)

If Home Assistant already has this app installed, update the existing installation to keep its persistent data and configuration together. Installing from a different location gives the app a different Supervisor ID. When maintaining this repository, increment the app version in `cfmg_sign_app/config.yaml` before distributing a new build. [Supervisor repository IDs](https://contributors.home-assistant.io/apps/guides/repository/#the-repository-id)

## Check controller compatibility from the Home Assistant host

1. Open the app's **Configuration** tab and enter your controller's private IPv4 address in `sign_ip`. Select `c08l_native` for a compatible HD-C08L or `sdk1` for read-only discovery on that hardware. Both use TCP port 9527. `sdk2` uses TCP port 10001. Leave `sign_port` unset to use the selected protocol's default, and leave `writes_enabled` off and the expected identity fields empty for initial discovery.
2. Save and start the app. Open **Log** and find the `Controller discovery` report. Save the model, firmware, device ID, protocol and resolution, plus any reported error. This runs on the Home Assistant host, so the computer running your browser can be on a different network.
3. Compare the report with the controller compatibility notes. The native backend is verified for `HD-C08L-V1.X` hardware reporting model `C08L`, firmware `7.11.5.0` and 320 × 160 dimensions. Port 9527 supports one client at a time. Close HDPlayer and other clients on that port before starting the app. Stop the app before reconnecting HDPlayer. [Controller compatibility notes](controller.md)
4. Configure the Discord credentials and permissions using the repository's Discord setup instructions. Keep the bot token in the app configuration or supply a Home Assistant `!secret`. Restrict access to app backups because they include the `/data` directory with options, upload history, audit records and processed images. [Home Assistant app secrets](https://contributors.home-assistant.io/apps/guides/options/#secrets)
5. Back up the existing project before the first upload. Each upload replaces the active program set with one image. For `c08l_native` or a compatible SDK 2.0 controller, enter the exact model, firmware and device ID reported by discovery in `expected_model`, `expected_firmware` and `expected_device_id`. Turn on `writes_enabled`, restart the app, and verify the test image on the physical display. Switch `writes_enabled` off and restart to return to discovery mode.
6. Enable **Start on boot** and **Watchdog** on the app's **Info** tab. The Discord and MQTT connections reconnect automatically. A sign outage can be diagnosed through the log and `/sign status` after Discord is configured.

## Connect to a private MQTT broker

Leave `mqtt_host` empty if you only need Discord. For Home Assistant entities, use a private MQTT v5 broker. The official Mosquitto broker app can run on the same Home Assistant host. Keep its host port mappings blank if all clients run inside Home Assistant. Add the MQTT integration, enable discovery, and create a separate broker login such as `sign_app` for this app. [Home Assistant MQTT setup](https://www.home-assistant.io/integrations/mqtt/#setting-up-a-broker) [Mosquitto broker setup](https://github.com/home-assistant/apps/blob/master/mosquitto/DOCS.md)

Enter these options in the app's **Configuration** tab, then restart it.

| Option | Example | Purpose |
| --- | --- | --- |
| `mqtt_host` | `core-mosquitto` | Internal broker hostname. |
| `mqtt_port` | `1883` | Internal listener port. |
| `mqtt_username` | `sign_app` | Dedicated broker login. |
| `mqtt_password` | Value from the broker | Keep it in app configuration or a Home Assistant secret. |
| `mqtt_tls` | `false` | For a broker on the internal app network. Set `true` for an authenticated TLS listener that uses the system trust store and a certificate matching `mqtt_host`. |
| `mqtt_discovery_prefix` | `homeassistant` | Must match the prefix in Home Assistant's MQTT integration. |
| `mqtt_status_interval` | `30` | Seconds between sign status updates while MQTT is connected. |

Keep publish access to `cfmg/led-sign/set/#` limited to trusted Home Assistant automation publishers. MQTT authenticates the client at the broker. The app records accepted automation actions as **Home Assistant (MQTT)**. The broker retains discovery and state, including the last upload author and timestamp. Limit read access to that state as appropriate. [Mosquitto access control lists](https://github.com/home-assistant/apps/blob/master/mosquitto/DOCS.md#access-control-lists-acls)

If your broker uses Mosquitto ACLs, add the following permissions for the sign app login. Preserve the broker's existing Home Assistant users and other clients' topic permissions. Substitute your discovery prefix if it differs.

```text
user sign_app
topic read cfmg/led-sign/set/#
topic write cfmg/led-sign/state
topic write cfmg/led-sign/availability
topic write cfmg/led-sign/controller_availability
topic write cfmg/led-sign/command_result
topic write homeassistant/binary_sensor/cfmg_led_sign/+/config
topic write homeassistant/sensor/cfmg_led_sign/+/config
topic write homeassistant/number/cfmg_led_sign/+/config
topic write homeassistant/switch/cfmg_led_sign/+/config
```

The **CFMG LED Sign** device shows controller connectivity, model, firmware, communication problems, last successful upload timestamp, last author, and brightness if the controller reports it. Native C08L writes are limited to still-image uploads. With eligible SDK 2.0 hardware, the app can also expose a brightness number and a power switch. The brightness range is 1–100 percent. Use the power switch to blank the panel. Control entities become unavailable while the controller is offline. Review the entity IDs in Home Assistant before using them in automations.

## Use the sign in Home Assistant automations

Call `number.set_value` and `switch.turn_on` or `switch.turn_off` from your automation when their entity is available. For example, these actions power the sign on and set brightness to 35 percent. Run them only after the corresponding operations have been approved and tested on the sign.

```yaml
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.cfmg_led_sign_power
  - action: number.set_value
    target:
      entity_id: number.cfmg_led_sign_brightness
    data:
      value: 35
```

For a locally generated image, create `/share/cfmg-led-sign` and have your existing automation or renderer save a PNG, JPEG or WebP there. Use a name like `event-preview.png`. Finish writing the file before submitting it, preferably by renaming a completed file to the final name. Use letters, digits, periods, hyphens and underscores in the basename. The app checks the file size and runs the same image validation and resizing as Discord uploads.

```yaml
actions:
  - action: mqtt.publish
    data:
      topic: cfmg/led-sign/set/image
      payload: event-preview.png
      qos: 0
      retain: false
```

Subscribe to `cfmg/led-sign/command_result` with the MQTT integration's **Listen to a topic** during testing. The result includes `ok` and `operation`, with `upload_id` on acknowledged uploads or `error` when a supported request fails. Submit commands while the app and sign are online. Retained commands are ignored so restarts cannot replay old writes. [Home Assistant MQTT actions](https://www.home-assistant.io/integrations/mqtt/#list-of-actions)

## Troubleshoot the app

| Symptom | Check |
| --- | --- |
| App missing after a local copy | Check that `config.yaml` and `Dockerfile` are directly under `/local_apps/cfmg_sign_app`, then select **Check for updates** in the app store. The Supervisor log can show configuration validation errors. |
| Discovery times out | Confirm the sign IP, protocol and port. Port `9527` requires exclusive access. Close HDPlayer or stop another discovery session before retrying. For discovery from another LAN computer, run the utility in the [controller notes](controller.md). |
| Controller answers but writes are unavailable | `sdk1` is read-only. For `c08l_native` or compatible `sdk2` hardware, match the exact identity with the discovery report, check the 320 × 160 dimensions, and confirm `writes_enabled` is on. |
| Missing or unavailable Home Assistant entities | Check that both apps use the same broker, the MQTT integration has discovery enabled, the discovery prefix matches, and the ACL permits discovery writes. Check the sign app's log for broker refusal. |
| Automation publishes an image and the sign stays unchanged | Check `command_result`, matching controller capabilities, the image basename and folder, and the broker's command topic permissions. |
| A broker outage interrupts an automation | Wait for the app and controller to be available before publishing again. MQTT control requests are intended for delivery while connected. |
