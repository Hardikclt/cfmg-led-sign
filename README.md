# CFMG LED Sign

A Home Assistant OS app that sends images from a configured Discord channel to a compatible 320 × 160 LED sign. It uses the outbound Discord Gateway and connects to the sign controller over the local network. Optional MQTT adds status and supported controls to Home Assistant.

## Install and set up

1. Install the app on Home Assistant OS. [Home Assistant installation and automation guide](docs/home-assistant.md)
2. Set `sign_ip` to your controller's private IPv4 address. Select the protocol for your hardware and keep `writes_enabled: false` for initial discovery. For a supported HD-C08L, use `c08l_native` on TCP port 9527 and close HDPlayer before starting the app. Check the log for the controller model, device ID, firmware and resolution. [Controller compatibility and discovery](docs/controller.md)
3. Enter your own Discord `discord_token`, `discord_guild_id`, `discord_channel_id` and `discord_role_ids` in the app options. Enable `discord_watch_images` and Message Content Intent to accept channel attachments. [Discord setup](docs/discord.md)
4. Back up the current sign project before commissioning. Each upload replaces the active program set with a full-screen image. Enter the exact model, firmware and device ID from discovery, set `writes_enabled: true`, then restart the app. Send one test PNG and verify it on the physical display. [Home Assistant setup](docs/home-assistant.md)

Post one PNG, JPEG or WebP attachment to the configured channel. The bot posts a processed image once the controller acknowledges the media and program. Use `/sign help` to see the available commands. `/sign preview` shows the most recent acknowledged app upload. Check the physical sign for its current image after changing the display through HDPlayer.

## Behavior

| Option | Default | Behavior |
| --- | --- | --- |
| Controller address | Required | Enter your controller's private IPv4 address. `sdk2` defaults to TCP port 10001. `sdk1` and `c08l_native` use TCP port 9527. |
| Write access | Disabled | Requires the configured controller identity and reported 320 × 160 size |
| Resize | `fit` | Centers the image on black. Use `crop` to fill or `stretch` to resize without preserving proportions |
| Input limits | 8 MiB, 8,192 pixels per side, 20 megapixels | Still PNG, JPEG, and WebP. Output is RGB PNG. A compatible 320 × 160 PNG up to 1 MiB keeps its original bytes |
| Image history | 25 accepted images | The audit database also records accepted, failed, and uncertain operations |
| Brightness default | 100% | Used when an authorized user runs `/sign brightness` without a value |
| Controller timeout and retries | 5 seconds, 2 extra attempts | Retries apply to read-only connection setup. A write with a missing acknowledgement requires physical verification |
| Log level | `INFO` | App logs are available in Home Assistant |
| MQTT | Disabled | Set `mqtt_host` to enable discovery and local automation |

`/sign clear` displays black. `/sign restore` requires at least two accepted images in app history and resends the preceding one. Native C08L writes are limited to one still image per upload. Brightness and power controls are available on compatible SDK 2.0 controllers.

## Run locally

From the repository root with Python 3.13, create a virtual environment and install dependencies.

```sh
python -m venv .venv
# Activate .venv for your shell, then run:
python -m pip install -r requirements-dev.txt
python -m pytest
```

Run the standalone read-only discovery utility from `cfmg_sign_app` on a computer that can reach the sign. Replace the example IP with your controller's private IPv4 address.

```sh
python -m cfmg_sign.discovery --host 10.10.0.42 --protocol sdk1
```

For a standalone service, copy `options.example.json` to the ignored `options.json` in the repository root. Set `sign_ip` in your copy and enter the Discord and MQTT configuration you need. From `cfmg_sign_app` in the same virtual environment, run the following.

```sh
python -m cfmg_sign --options ../options.json --data-dir ../data
```

The Home Assistant app keeps processed images in `/data/images` and the audit trail in `/data/audit.sqlite3`. Include app data in Home Assistant backups. The sign service serializes changes from Discord and MQTT and recovers its local history at startup.

For setup or operational problems, see the [troubleshooting guide](docs/troubleshooting.md).
