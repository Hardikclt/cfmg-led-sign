# Controller compatibility and discovery

## Supported modes

| Mode | TCP port | Capabilities |
| --- | --- | --- |
| `sdk1` | 9527 | Read-only discovery through the SDK 1.0 interface. Reports model, firmware, device ID and resolution. An optional query reads the current program name. |
| `c08l_native` | 9527 | SDK 1.0 discovery and native still-image publishing. Write support requires model `C08L`, hardware revision `HD-C08L-V1.X`, firmware `7.11.5.0`, the configured device ID and a 320 × 160 display. |
| `sdk2` | 10001 | Discovery and supported controls via the Full Color SDK. The controller must return a complete identity and compatible dimensions before writes can be enabled. Brightness and power controls depend on the controller. |

The C08L can accept a connection on the SDK 2.0 port while returning an incomplete identity. Use SDK 1.0 discovery for an HD-C08L, and select native mode when the exact hardware and firmware match the supported combination. [Huidu C08L specification](https://cdn1.huidu.cn/huidu.cn/WebFiles/Specification/Async/HD-C08L%20Specification%20V1.0.pdf) · [Huidu Full Color SDK](https://github.com/huidutech/sdk)

## Run discovery

Close HDPlayer and other SDK 1.0 clients before using TCP port 9527. From `cfmg_sign_app`, run discovery on a computer that can reach the controller. Replace the example IP with your controller's private IPv4 address. The discovery utility uses the Python standard library.

```sh
python -m cfmg_sign.discovery --host 10.10.0.42 --protocol sdk1 --timeout 5
```

Add `--current-program` to query the controller's current program name in a separate SDK 1.0 session. Use a physical check when you need to confirm the image in a program. A failed requested program query is reported separately and returns a nonzero exit status.

For SDK 2.0 discovery, select `--protocol sdk2`. The probe negotiates the SDK interface and requests device information, brightness and switch settings. If device information is unavailable, it also requests HTTP SDK status. A successful negotiation is shown as `online`. Check the individual response results and identity fields before enabling writes. The optional `--udp-identity` flag sends one targeted query for a vendor device ID. Use the TCP identity and resolution for write configuration. [Huidu UDP discovery example](https://github.com/huidutech/sdk/blob/master/fullcolor/demo/csharp/LocalClient/UDPServices.cs)

On Home Assistant OS, configure `sign_ip` and the protocol, leave `writes_enabled` off, and start the app. Read discovery results in the app log. Stop the app before reconnecting HDPlayer to port 9527. Keep the device ID in private setup notes. [Home Assistant setup](home-assistant.md)

## Publishing and recovery

Back up the HDPlayer project before enabling writes. Each app upload replaces the active program set with one full-screen still image. Native publishing requires acknowledgements for the files and program. The app rechecks the controller identity and queries the current program name after publishing. If a write loses its acknowledgement or readback is inconclusive, inspect the physical display before retrying. Use `/sign status` and `/sign acknowledge` to clear an uncertain-write pause after inspection. [Discord controls](discord.md)

Use HDPlayer and the saved project to restore a program created outside the app. The app's preview and restore commands use its own acknowledged upload history. Repeated native uploads can accumulate media and program files on the controller. The configurable history limit applies to local app images.
