# Troubleshooting

| Symptom | What to check |
| --- | --- |
| Discovery reports connection refused or times out | Confirm the controller is powered, the configured IP is current, and the Home Assistant host can route to the controller. Check your network's firewall rules for TCP 9527 in `c08l_native` or `sdk1` mode, or TCP 10001 in `sdk2` mode. Close HDPlayer before using port 9527. |
| The port responds, but discovery reports an unfamiliar result | Save the app log and check the card label or existing device inventory. Ask Huidu for the SDK and model-specific protocol guide. Keep writes disabled until the protocol and program semantics are understood. |
| Bot appears offline | Check app logs and outbound connectivity to Discord. Confirm the dedicated app's bot token and Message Content intent in the developer portal. |
| Slash commands are missing | Verify the correct guild ID, guild installation scopes, channel permissions and authorization role. Restart the app after changing IDs. |
| A posted image gets no reply | Check that the attachment is in the configured channel and that the poster has one of the configured roles. Verify `discord_watch_images`, Message Content Intent and permissions for message replies and file attachments. |
| The controller is reachable but cannot accept writes | Check `writes_enabled`, the exact identity fields, and the 320 × 160 dimensions. Keep writes disabled after a controller replacement or firmware upgrade until compatibility is checked again. |
| Failed or uncertain upload | Check the physical sign before retrying. A lost program acknowledgement can occur after the controller has applied the program. Preview and restore use the recorded local history. An upload can leave an unused media file on the card. |
| Images have the wrong framing | Use `fit` for original aspect ratio with black borders and `crop` for a centered fill. Check EXIF orientation if the source came from a phone. |
| MQTT entities or controls are missing | Verify the broker hostname, credentials, discovery prefix and Home Assistant MQTT integration. Controller capability and readback determine which controls are exposed. |
| Local history is unavailable | Check free space and permissions on the persistent data directory. Restore the app data from backup if files are missing. |

Keep the bot token and broker passwords in local app options. Share controller diagnostics privately if they include device identifiers.
