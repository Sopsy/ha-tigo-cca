# Tigo CCA for Home Assistant

Monitor a Tigo Cloud Connect Advanced (CCA or CCA2), its TAP gateways and TS4 modules on your LAN. **All polling and installer buttons use the CCA's web interface.** Bluetooth is optional: it can suggest the CCA's IP address during setup or reboot it through a confirmed repair if HTTP goes offline.

## Installation

1. In Home Assistant (**Settings → Marketplace**), add this repository and install **Tigo CCA**, or copy `custom_components/tigo_cca` into your Home Assistant `config/custom_components` folder and restart Home Assistant. See `hacs.json` for the minimum supported version.
2. Under **Settings → Devices & services**, add **Tigo CCA** or accept the optional Bluetooth discovery.
3. Enter the **CCA web address**, for example `http://192.168.1.50`, without a path. Enter the CCA web username and password if required. The local web server must already be enabled and reachable from Home Assistant. The integration checks the CCA identity before saving. Bluetooth discovery does not enable the web server or configure Wi-Fi.
4. Select a diagnostics interval (1 minute or 1 hour). Enable **installer controls** only if you want the buttons and switches. An explicit change to **Disable cloud uploads** changes the CCA datacenter setting; ordinary setup and polling do not restart the mesh or change device accounts.

Basic authentication over plain HTTP is not encrypted. Use a trusted LAN or HTTPS with a trusted certificate. Credentials are stored in the HA config entry and redacted from diagnostics. Re-enter the password when changing the origin or username.

Startup checks the CCA over HTTP without waiting for the reports. After setup, polling fetches a report only when at least one enabled entity needs it, including shared dependencies such as the Power report for array totals and energy. Newly enabled entities start receiving data on subsequent polls.

New installations enable only the hub and module production/energy sensors and TAP module counts/power by default; technical and additional metrics remain available as diagnostic entities. Home Assistant preserves existing entity registry choices when an integration is upgraded.

The one-minute `DEVICE_INFO` request still keeps the web server open even if all entities are disabled, and the hourly inventory scan still discovers TAPs and TS4s. Each mobile API command refreshes the firmware's `/tmp/ApLastUse` marker, well inside its two-hour inactivity cutoff.

If HTTP stops responding and Home Assistant can see the same CCA through a connectable Bluetooth adapter or proxy, open **Settings → System → Repairs**. Check power and LAN connectivity first. Confirming the repair rechecks HTTP, verifies the serial over BLE and sends `REBOOT` only if still needed. Monitoring may be interrupted while the CCA restarts. A failed poll never reboots the CCA automatically, and telemetry does not switch to BLE.

## Readings and verification

| Source | What it supplies |
| --- | --- |
| Local commissioning API (`/cgi-bin/mobile_api`) | CCA identity, health, discovery inventory/counts, network, LED and supported cellular diagnostics. The last discovery snapshot timestamp describes the inventory, not the latest power reading. |
| **Reports → Power** (`/cgi-bin/meshdatapower?api=/cgi-bin/mobile_api`) | Per-TS4 input voltage (**Vin**), output voltage (**Vout**), input current, input power and supported temperature, PWM and mesh RSSI readings. Measurements are joined to the existing TS4 by MAC. Mesh RSSI is not the strength of the Bluetooth connection to HA. |
| Derived in HA | Module output power/current and losses, peer performance, TAP and array totals, and estimated energy. These are estimates, not production meter readings. |

To check live readings, open **Reports → Power** while the panels are producing and compare a module's MAC, **Vin** and input power with its HA device over two one-minute polls. You do **not** need to start discovery. The report's measurement age, not the time HA downloaded the page, determines freshness. Missing rows and measurements at least five minutes old do not keep contributing power. An unknown measurement age, failed report or long poll gap does not advance the energy estimate. Use a production meter in the Energy Dashboard if available.

TS4 and TAP devices expose cumulative **Output energy** and **Recovered energy** sensors. Output energy integrates each TS4's estimated `Pout`; recovered energy integrates the local reclaimed-power estimate. Counters use trapezoidal integration of fresh report samples and restore their totals after Home Assistant restarts. They are estimates, not utility-grade meters. TAP counters receive a module's energy only while its serving TAP is known and unchanged across the interval; changing TAP never moves historical energy between TAPs. The TS4 counter remains with the panel. TAP **Recovered power** is the current sum of its reporting members.

The read-only `/cgi-bin/meshnodes?api=/cgi-bin/mobile_api` page refreshes TS4 labels, barcode serials, gateway assignments and immediate mesh parents once per hour. A label such as `A1` is used in the TS4 device name; serial is available as a diagnostic sensor and in TS4 diagnostics. A panel's HA device/entity identity remains its MAC, so name and parent changes do not replace its history. Mesh short IDs are resolved only within the assigned gateway; when the page is unavailable or has malformed/stale data, existing metadata is kept and power polling continues. Existing discovery inventory remains a fallback for devices not yet present in the Nodes page.

## Installer features

The cloud upload switch and the **reboot**, **start discovery**, **test TAP gateways**, **sync cloud**, **turn modules on**, **enable data logging** and **network test** buttons use the corresponding local commissioning API commands. The **PV-OFF rapid shutdown** switch uses `/cgi-bin/lmudui`, and the **AC loss rapid shutdown** switch and **Hardware Vout limit** number entity read and apply settings through `/cgi-bin/powersets` (using the optional power settings password when configured). Changing AC loss or the Hardware Vout limit restarts the CCA mesh service and briefly interrupts data collection; a gateway test or reboot may also interrupt production monitoring. These actions are never used for periodic refresh.

**SSH access switch:** Under installer controls, an `ssh_access` switch is created. Stock CCA firmware does not document an HTTP SSH service toggle, so on a stock CCA the switch is **unavailable**, not falsely off.

If your installation already provides a trusted management service, you can opt into **Use operator-provided HTTPS SSH management endpoint**. This is an integration contract, **not a stock Tigo URL**: the configured authenticated HTTPS origin must serve the normal CCA API/report paths plus `GET /management/ssh` (read) and `PUT /management/ssh` with `{"enabled": true}` (start only). Both must reply with the actual service state as a JSON boolean in `enabled`. The switch turns on only after start is confirmed; Home Assistant never sends a stop request. To turn it off, stop SSH outside this integration; polling then changes the switch to off only after the endpoint reports that SSH is no longer running. A failed or invalid status read makes the switch unavailable rather than showing it off. No such service is installed or enabled by this integration.

## Development

Run the offline suite with `python -m unittest discover -s tests`. The tests exercise the HTTP transport, firmware-shaped responses, energy freshness, optional Bluetooth discovery and installer controls without a CCA in range. Protocol behaviour follows the CCA local commissioning API (`/cgi-bin/mobile_api`) and `meshdcd.dump.live.DataPower` / `meshdcd.dump.live.Nodes` report schemas.