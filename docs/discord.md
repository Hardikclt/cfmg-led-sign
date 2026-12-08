# Discord setup

## Create the bot

1. Open the Discord Developer Portal and select an authorized bot application or create one for **CFMG LED Sign**. The add-on registers `/sign` and preserves the application's other command names in that server. When sharing an application, reserve `/sign` for this add-on and make sure the other client ignores it. [Discord Developer Portal](https://discord.com/developers/applications) · [Guild command registration](https://docs.discord.com/developers/interactions/application-commands#create-guild-application-command)
2. On **Bot**, copy the bot token and save it directly in the Home Assistant app configuration under `discord_token`. Keep it out of Discord messages, issue reports, Git, and screenshots. For an existing shared application, coordinate any token reset with its other operators because they must update the token too.
3. Under **Installation**, enable **Guild Install** and select the `bot` and `applications.commands` install scopes. Leave the bot's general install permissions empty. Open the install link, choose your server, and authorize the bot. The person installing it needs **Manage Server** or equivalent access. [Discord app setup](https://docs.discord.com/developers/quick-start/getting-started)

Use the Gateway by leaving **Interactions Endpoint URL** empty in the Developer Portal. Home Assistant needs outbound access to Discord for the Gateway, REST API and attachment downloads. [Discord interaction delivery](https://docs.discord.com/developers/interactions/receiving-and-responding)

## Set up the sign-control channel

1. Create a text channel, for example `#sign-control`, and a role for authorized sign operators, for example `Sign Operator`.
2. In this channel's permissions, give the bot **View Channel**, **Send Messages**, **Attach Files** and **Read Message History**. The last permission lets it reply directly to an upload. [Discord message permissions](https://docs.discord.com/developers/resources/message#create-message)
3. Give authorized members access to view the channel, send messages, attach files and use application commands. Assign the operator role to each person who should be able to control the sign.
4. Enable **User Settings → Advanced → Developer Mode**. Right-click the server icon and the channel to copy their IDs into `discord_guild_id` and `discord_channel_id`. In **Server Settings → Roles**, copy each authorized role ID into `discord_role_ids`. Enter IDs as quoted decimal strings. [Discord IDs](https://support.discord.com/hc/en-us/articles/206346498-Where-can-I-find-my-User-Server-Message-ID)
5. Start the Home Assistant app and run `/sign preview` in the configured channel as a member with an authorized role. A reply confirms the live Discord connection without querying the controller. Run `/sign status` for a separate controller check. Both commands work with `writes_enabled` off.

## Use the sign

To enable image uploads from channel messages, turn on **Message Content Intent** under **Bot** in the Discord Developer Portal. Set `discord_watch_images: true` in the Home Assistant app and restart it. Slash commands are available with image watching off. [Discord Gateway intents](https://docs.discord.com/developers/events/gateway#message-content-intent)

Once the controller is commissioned, image watching is on and sign writes are enabled, post a single PNG, JPEG or WebP in the configured channel. The bot replies with the processed image and reports whether the controller acknowledged the upload. `/sign preview` shows the latest acknowledged image saved by the Home Assistant app.

| Command | Action |
| --- | --- |
| `/sign status` | Show controller connectivity and reported status. |
| `/sign preview` | Show the saved copy of the latest acknowledged upload. |
| `/sign history` | List recent acknowledged uploads. |
| `/sign acknowledge operation_id:<id>` | Record that you checked the physical sign and clear the write pause for that operation. |
| `/sign clear` | Display a black image. |
| `/sign restore` | Resend the preceding accepted image. Requires at least two accepted images in app history. |
| `/sign brightness` | Set brightness as a percentage. Leave the field blank to apply `default_brightness`. |
| `/sign text` | Create and display a text image, up to 240 characters. |
| `/sign off`, `/sign on` | Turn the display off or on. |
| `/sign help` | Show the image workflow and which commands are available for the controller. |

Command replies are visible to the invoking user. Ordinary attachment replies appear in the channel. The app checks the configured server, channel and an authorized role for every request.

If a sign change has an uncertain outcome, the app pauses writes from Discord and Home Assistant, including after a restart. Check the physical display in person and run `/sign status` for the operation ID. Then use `/sign acknowledge operation_id:<id>` in the sign-control channel. This records the inspection in the audit trail. Preview and history show the last controller-acknowledged image. Submit any desired change again after the pause is cleared.

## Troubleshooting

- **Commands are missing.** Confirm the bot is installed in the configured server with the `applications.commands` scope, the app is running, and the operator has **Use Application Commands** in the channel.
- **File uploads receive no reply.** Check the server and channel IDs, confirm your member has an explicitly authorized role, and confirm both `discord_watch_images` and **Message Content Intent** are enabled. Post the image as a file attachment.
- **The controller has a new image but there is no Discord confirmation.** Check the app logs and the bot's **Send Messages**, **Attach Files** and **Read Message History** permissions. Run `/sign preview` before resending the image.
- **Image or control commands are unavailable.** Run `/sign status` and check the app's controller backend and write settings. Brightness limits and power controls depend on the controller backend.
- **The token was exposed.** Reset the token under **Bot** in the Developer Portal, update `discord_token` in Home Assistant, and restart the app.
