# CFMG LED Sign

1. In **Configuration**, set `sign_ip` to your controller's private IPv4 address and select its protocol. Use `c08l_native` for a compatible HD-C08L or `sdk1` for read-only discovery on that hardware. Both use TCP port 9527 by default. Close HDPlayer and other clients before using that port. `sdk2` defaults to TCP port 10001.
2. Keep `writes_enabled` off and start the app. Look for `Controller discovery` in **Log** and record the reported model, firmware, device ID and dimensions in your private setup notes.
3. Enter your own `discord_token`, `discord_guild_id`, `discord_channel_id` and `discord_role_ids`. The token field starts blank. Enter Discord IDs as text. Keep the token in app configuration or a Home Assistant secret. For channel attachment uploads, enable `discord_watch_images` and grant the bot Message Content Intent in the Discord Developer Portal.
4. Back up the existing sign project before enabling writes. For compatible hardware, copy the discovered identity values to `expected_model`, `expected_firmware` and `expected_device_id`. Turn on `writes_enabled`, restart the app and verify a test image on the physical display. Each upload replaces the active program set with one full-screen image.
5. Turn on **Start on boot** and **Watchdog**. After saving configuration changes, restart the app.

For optional Home Assistant entities, use a private broker shared with the MQTT integration. Enter your own `mqtt_host`, `mqtt_username` and `mqtt_password`. Set `mqtt_discovery_prefix` to the integration's prefix, which defaults to `homeassistant`. Native C08L publishing supports still-image uploads. Compatible SDK 2.0 controllers can also expose brightness and power controls under **CFMG LED Sign**.
