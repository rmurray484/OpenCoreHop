# OpenCoreHop

**A MeshCore node for a Raspberry Pi-class computer, with a web console.** A small LoRa board on USB (a MeshCore KISS
modem) is the radio. OpenCoreHop runs on the computer beside it and is, on that one radio, a repeater, as many room servers
and companions as you need, and an MQTT observer. Each of them behaves on the air as a real MeshCore device would.

OpenCoreHop started from [openHop Repeater](https://github.com/openhop-dev/openhop_repeater) (MIT) and still uses its radio
engine, `openhop_core`. It has become a tool of its own: it is developed and tested separately, and it no longer behaves as
openHop does in the ways described on this page.

*Un node MeshCore pour Raspberry Pi, avec une console web : un répéteur, des salons, des compagnons et un observateur MQTT sur
une seule radio. Parti d'openHop Repeater, OpenCoreHop est devenu un outil à part. Il est né dans la région YYY
(Bas-Saint-Laurent et Gaspésie, Québec) pour un répéteur de terrain alimenté par batterie. La console est en français, en
anglais et en allemand. Les signalements de bogues sont bienvenus, en français ou en anglais.*

![The OpenCoreHop dashboard](docs/opencorehop-dashboard.jpg)

*The screenshots on this page come from a test bench: every name, key and figure in them is invented.*

## Why this tool

MeshCore has a **KISS modem** firmware: a small LoRa board on USB becomes the radio of a Linux machine. The identity of the
node is then in the program, not in the board: a board that fails is replaced, and the node is still the same node. openHop
is the one real tool we found that can drive such a modem, with a repeater, companions, rooms and an MQTT observer on a
single radio. That is why we started from it, and it is the setup OpenCoreHop is tested on every day.

We went our own way for a node that lives in the field: it must start and keep working without Internet, say only what it
measured, behave as the MeshCore devices around it expect, and be safe to leave on a hill with passwords that people
type over the radio.

## What it does

**Devices that behave like real ones**

- The repeater, each room server and each companion the node hosts answer as MeshCore firmware does: the same replies
  to console commands, the same requests answered or left unanswered, the same refusals. They are compared, command by
  command, with a real board running the official firmware, and what the node relays is compared with the firmware's
  own source (see *How it is tested*).
- Each hosted device is a device of its own. A room has its own console, which reads and changes that room only, its own
  passwords, its own access list and its own setting for guests. A room lets guests in only when you say so.
- A MeshCore repeater or room server plugged into a USB port can be imported: it runs here from then on with the same
  identity, so nobody has to add it again.

**Who gets in, and a record of it**

- A limit on login attempts by radio, for the repeater and for each room, counted apart. A key that gives 5 wrong passwords
  in 10 minutes is ignored for 15; when wrong passwords come from many keys, the device examines one password every
  20 seconds. Asking in without a password never counts, and a key that already holds admin rights is never locked out.
- An access log per device: who logged in, who was refused and why, who was blocked, and every console command the device
  was sent, by radio or from the web console, with who sent it and how it arrived.
- From the console: each device's access list, lifting a block, banning a key on one device or on the whole node. A
  key banned on the node is served by no device hosted here, and its adverts are not relayed.
- A new password must fit in the 15 bytes a MeshCore login carries (an accented letter counts for two). The console
  says so under the field before anything is sent, so a password never looks stronger than it is by radio.
- A node still on the published default admin password refuses admin logins by radio. The console is served over HTTPS out
  of the box, and the configuration file, which holds keys and passwords, is closed to other accounts.

**A console that says what happened**

- The dashboard counts what the radio heard, apart from what the node sends itself: packets received, relayed, sent by the
  node, and refused by one of its rules. A packet that was for the node, or had no hop left, is not a loss.
- True values where something was measured, and nothing passed off as a measurement where it was not: what the node
  sends itself carries no signal level, and a 0 dBm noise floor reading is treated as no reading.
- A transmit power the radio chip would refuse is refused, not stored and shown as if it were applied.
- In English, German and French, chosen on the login page and kept per browser. A small "?" beside a figure or a
  column explains what it counts.
- "Keep me signed in on this device", for a console left open on a computer that sleeps at night (30 days by default,
  ended by a password change).

**Made for a field kit**

- A KISS Modem page shows the board in service and flashes it with a build shipped in the program: no Internet needed.
- The node starts and runs without Internet: it waits for the clock, keeps MQTT packets while a broker is unreachable,
  serves the map tiles you put on it, and its console loads nothing from the Internet (fonts, map markers and the API
  documentation ship with it).
- Program and operating system updates from the console. The whole node (configuration, identities, rooms, companions,
  messages, history) is exported from the console to one encrypted file, and restored from it on the command line.
- Writes to the SD card are batched to spare it.

![The KISS Modem page](docs/opencorehop-kiss-modem.jpg)

**Messages and map**

- A Communications page reads and sends MeshCore messages from the console, as one of the node's companions: channels,
  direct messages and room posts.
- Map tiles served by the node itself, for a map that works with no Internet, and a radar of the direct neighbours.

![Communications: MeshCore messages from the console](docs/opencorehop-communications.jpg)

## How it is tested

- A real board with the official MeshCore firmware (Heltec V3; repeater, room server and companion 1.18.0) is asked the
  same commands as the devices OpenCoreHop hosts. Each difference is either removed or kept on purpose: a hosted room
  shares the node's radio and cannot change it, and in a room a blank guest password means "no guests", not "open to
  all". For MeshCore 1.19.0, the replies of a real 1.19.0 repeater are replayed against the repeater's console.
- Relaying is compared with the source of firmware 1.19.0: frames are fed, byte for byte, through the real dispatcher,
  router and engine, and what goes on the air is compared with what `Mesh::onRecvPacket` does with the same frame.
- The test suite, about 6,200 tests, runs with no failure before a version is published. Tests also run on the
  Raspberry Pi the node lives on: the whole suite for a larger change to the program, the tests that concern it for a
  small one or for a change to the console only.
- Each published version is installed from scratch, then upgraded, in a throw-away container.
- What changes on screen is looked at in a browser before it is published.
- The tree passes the checks openHop runs on its own code (ruff, bandit, the OpenAPI contract).

## Where this is going

One tool that does three things, each of which can be turned on or off:

1. **Manage** the node: repeater, rooms, companions, who gets in (here today).
2. **Map**: nodes, neighbours and contacts on an offline-capable map (begun).
3. **Communicate**: MeshCore messages, channels and rooms from the same screen (begun).

Next on our list: accounts for the web console, with roles and the devices each one may touch.

## Status

Early, and moving fast: several versions a week. One node is in daily service, ours (Raspberry Pi 3 Model B with a Heltec V4
as KISS modem). Other hardware is expected to behave as it does with openHop, but we have not tested it. The version number
(`1.1.5.devNNN`) counts our changes since openHop 1.1.4; it does not mean "a test build of openHop 1.1.5".

## What is different from openHop, in detail

- The repeater's console answers as a real MeshCore repeater does (firmware 1.18.0): the texts and number formats of its replies, what it refuses and how, commands taken on the serial console only. A hosted room's console answers as a real room server does (`room.post`, `get repeat`, the advert commands), and a hosted companion as a real companion (unknown custom variables refused, a logout that transmits nothing).
- A hosted room's console reads and changes that room's own settings. It reads the radio it shares with the node without being able to change it, and answers `Error: not available on a hosted room` to what belongs to the node.
- A room answers the requests a real room server knows (status, telemetry, access list) and no other. The node never lists itself among its own neighbours.
- A new room lets no guest in until you say so: in a room, a blank guest password means "no guests" (firmware and openHop open such a room to anyone, read and write; `settings.open_without_guest_password`, off by default, does the same here). The repeater follows firmware: a guest logs in with the guest password, or with none when that password is blank or `allow_read_only` is on, and reads status, telemetry and neighbours without being able to change anything.
- A limit on login attempts by radio and an access log, per hosted device (see *What it does*); settings under `repeater.security.login_guard`.
- The dashboard counts what the radio heard, apart from what the node sends itself; the Packet Types chart counts every packet type; RF Health lists as causes of loss the reasons the count names.
- Periodic adverts keep their cadence across restarts (a daemon restarted more often than the advert interval never advertised).
- The service waits for the system clock at start, 30 s at most, so a repeater with no Internet still starts.
- MQTT packets are kept while a broker is unreachable and sent on reconnect.
- True values for the repeater's own transmissions and for zero-hop packets; a 0 dBm noise floor reading is treated as no reading.
- The adverts the node sends to its direct neighbours, for itself and for the rooms and companions it hosts, are reported to the brokers as sent (`"direction": "tx"`). Nobody else can report them: without this, a node that hosts the repeater, the rooms and the companions left all of them looking silent on any map fed by MQTT. Nothing else it sends is reported as sent: what comes back through a neighbour is reported as heard, with its real signal level.
- One convention for every link that does not go through a radio: −60 dBm and +10 dB, meaning "heard well, no radio measured it". A packet that comes up the bridge port carries it, and so does an advert sent by an identity hosted in the node. A signal level measured by a radio is never replaced by it.
- Asked over the mesh, the repeater and the rooms a node hosts answer with the real figures of the board they live on: the modem's supply voltage in status and telemetry, and its processor's temperature in telemetry, as a device running MeshCore's firmware answers with its own. The figures come from the last round the modem answered; a request never waits on the serial port.
- A room hosted by the node answers a status request in a room's layout, ending with the posts it stored and the pushes it sent (counts only), not in the repeater's.
- A companion hosted by the node answers a contact that asks for its telemetry, when its owner allows it (denied, allowed to all, or to flagged contacts, as in MeshCore's companion firmware), with the same board figures. It used to stay silent whatever its settings.
- A transmit power the radio would refuse is not stored, shown or sent. `radio.tx_power` is the power of the radio chip, before any amplifier: an SX126x takes -9 to 22 dBm, and so does a KISS modem unless `kiss.max_tx_power` says otherwise. `set tx 28` used to answer "OK" while the chip went on as before.
- Help asked over the mesh comes back in one packet; a command-line reply too long for a packet is cut to fit instead of being lost.
- A control packet that was heard and used (a neighbour's answer to the hourly link check) is no longer shown as "Dropped": never relayed is not dropped. In the packet list, a packet that names no sender says which kind it is ("DISCOVERY", "CHANNEL") instead of "????".
- The status panel names what is up to date: the program on one line, the operating system and its waiting upgrades on another.
- CPU usage on the System Stats page is the real system load, not the cost of the page's own request.
- Packets delivered to a local identity are no longer counted as drops; routine events are no longer logged as faults.
- Offline map tiles and a neighbour radar in the web console.
- The built-in updater reads this repository, so an update never replaces OpenCoreHop with another build.
- Operating system updates from the web console (System & Updates page, first card): check, install, reboot when needed. The menu shows how many upgrades wait, read from the package lists already on disk (no network, no root). Optional.
- The bell of the console tells, beside the program, the operating system and the plug-ins: whether a newer build of the modem's firmware is shipped with the program for the board in service, and whether MeshCore has published a release newer than the one that firmware follows. The release is asked of GitHub's public API at most twice a day, kept across restarts, and counted once on the bell until it has been opened. Optional.
- Export the whole node (Configuration, Backup): one encrypted file with the configuration, the identities, the rooms and companions, the messages, the packet history and the metrics, downloaded or saved in a folder of the machine (a mounted network share, for instance; the seven most recent are kept). Encrypted with a passphrase typed each time and never stored (scrypt, AES-256-GCM): without it the file tells nothing. The node can also export by itself every night: it keeps a padlock made from your passphrase (a public key), which closes an export and can never open one, so the passphrase is stored nowhere and a stolen node, exports included, gives nothing away. A share that is down is simply skipped that night. "Check that an export opens" reopens a saved export with the passphrase and lists what it holds, without restoring anything. Restore from the command line, service stopped: `python -m repeater.node_export restore FILE`; the files that were there are set aside first. This is what turns a dead memory card, or a move to another machine, into a short rebuild.
- Import a MeshCore node (System menu): plug a MeshCore repeater or room server into a USB port, read it, unplug it, and it runs here from then on with the same identity, so nobody has to add it again. The private key is read on the node's serial console (the only place MeshCore gives it), stays in the program and never reaches the browser; a node is only taken over once it is unplugged, so the same identity never transmits from two radios. A room's admin password has to be typed again (MeshCore never tells it); its members log in again; its old posts are not moved.
- A repeater whose identity moved onto OpenCoreHop keeps the paths others learnt before: a direct packet whose last relay is this repeater reaches the companion or the room hosted on the node at the first attempt, whether it was heard on a radio or sent by another companion of the same node.
- HTTPS out of the box, with nothing else to install: the node makes its own small authority and its own certificate, as a router does, serves the console on port 8443 and sends plain HTTP there (requests from the machine itself are left alone, so local tools keep working). The certificate covers the node's names and addresses and renews by itself. A browser warns the first time, since it does not know the node; importing the node's authority certificate (System & Updates page) on a device removes the warning there. Your own certificate can be used instead (`http.https.certificate` and `private_key`); `http.https.enabled: false` turns it off, `redirect: false` keeps both.
- Over HTTPS, a browser's live connection is used by one thread of the node at a time, and a single thread writes to browsers, from a queue: the thread that stores and publishes each packet never waits for a browser. Until 7 December 2026 the thread that reads the browser, the statistics, the heartbeat and the storing of packets all used the connection directly, as the code did before HTTPS was added; on an encrypted connection that could break the stream, disconnect a healthy browser and, under load, end the node with a segmentation fault. Each message from the browser is now handled when it arrives (over HTTPS it used to wait for the next one), and a browser that stops in the middle of a message is given ten seconds, not a minute. A machine whose host name is longer than 34 characters now gets its certificate too.
- The node no longer counts its own repeater, rooms and companions among the nodes it tracks.
- NTP servers from the web console (System & Updates page): leave empty for the system's own public servers, or name your own (a router or a server on your network keeps the clock right without Internet). Works with chrony and systemd-timesyncd. Optional (`OPENCOREHOP_TIME_SETTINGS=0`).
- The installer can run unattended (`manage.sh install --yes`). Unattended, it never edits the boot configuration and never reboots the machine: SPI is left as it is, since a USB or serial modem does not need it.
- Nothing is loaded from the Internet by the web console: fonts, map markers, the GPS globe and the API documentation page ship with it.
- A node still using the published default admin password (`admin123`) refuses admin logins over the radio until you set your own.
- The default MQTT region is `XXX` (not set) instead of the special `Test` region.
- A companion is handed each message once (a read during the database write could deliver it twice), and stored messages are read before newer ones.
- Packets that originate on the node (a companion's message, a room post, its own advert) wait a short fixed delay instead of the relay's random delay.
- `config.yaml` holds private keys and passwords: it is written without access for other accounts (the installer, an upgrade and every save close it), and with `repeater.identity_file` set the key stays in that file instead of being copied into `config.yaml`.
- A room keeps its members: an idle or unreachable member is paused, not dropped, so it does not have to log in again to get new posts.
- A Communications page reads and sends MeshCore messages from the console, as one of the node's companions: channels, direct messages and room posts, with unread counts on the menu, on each companion and on each conversation. What has been read is kept by the node, so every screen of the console agrees (MeshCore has no notion of "read", so this is not shared with a MeshCore app). New messages show as they arrive (the page listens to the node's event stream and keeps polling as a safety net; open streams are capped, `http.sse_max_clients`, default 4). A direct message you send shows its delivery under it: waiting, delivered with the time the confirmation took, or not confirmed. Chat is turned on and off per companion on the Companions page ("Chat in the console"), and the page leaves the menu when no companion has it.
- A KISS Modem page (System menu) shows the board in service, its firmware and build, and the other boards plugged in, and flashes the modem in service with a build shipped in the program: no Internet access needed, the whole board is saved first, and nothing is written without a confirmation. A read or a write that fails at full speed is done again slower, so a serial link that does not hold 460800 baud is no reason to give up the backup. The installer adds the flashing tool (`esptool`); `OPENCOREHOP_FLASH_TOOL=0` leaves it out.
- The KISS modem firmware OpenCoreHop is tested with is in [`firmware/kiss`](firmware/kiss): MeshCore's KISS modem with a small patch, and how to build and flash it.
- Periodic statistics (network usage, noise floor) are written to the database in batches instead of every few seconds, to spare SD cards; `storage.write_batch_seconds` sets the pace, 0 restores a write per sample.
- Upgrades build on disk, not in `/tmp` (a RAM disk on a small Pi).
- MeshCore 1.19 parity, taken from openHop's work (read-only password and logins, `advert.loc`, `dutycycle`, a room server's own status reply and keep-alive, telemetry subscriptions, `clear stats`), with OpenCoreHop's own behaviour kept on top of it.
- Relayed to all: only what MeshCore firmware relays to all. A flood packet is passed on once its payload holds the fixed fields of its type (REQ, RESPONSE, TXT_MSG, PATH: 5 bytes; GRP_TXT, GRP_DATA, ACK: 4; ANON_REQ: 36; ADVERT: 100), and a type firmware never floods is not passed on (the reserved types 12 to 14, TRACE and CONTROL sent as a flood, RAW_CUSTOM). openHop's engine relays any flood packet with a non-empty payload, so the debris of damaged frames travels on. Direct packets are untouched.
- The first copy of a packet wins: a copy relayed back by a neighbour is no longer handled a second time by the rooms and companions hosted here (a room's post reached the companion beside it twice, and the companion's route to the room came to depend on that neighbour).
- Discovery: a node set not to repeat does not answer discovery requests, and a node that repeats answers at most 4 in 120 s, as MeshCore's repeater does. Nobody in range can make the node transmit as often as they ask.
- Passwords are what a MeshCore device can hold. A new or changed password longer than 15 UTF-8 bytes is refused everywhere (console, setup wizard, rooms, the node's command line by radio or from the terminal), with openHop's rule and sentence. A longer password already in the configuration is kept and logs in by radio with its first 15 bytes, as on a firmware device; the journal names it at startup, never its value.
- The web terminal sets and reads the repeater's guest password, read-only password and `allow.read.only`.
- A key can be banned on the whole node (Sessions, Access Log, or `/api/access_ban` with `identity_name: "*"`): no device hosted here examines its logins, hands its messages to an app or answers its requests, and the packets that name it by its whole key (adverts, anonymous requests) are neither handled nor relayed. What cannot be done is not pretended: a packet that names its sender by one byte cannot be told apart from those of 255 other keys, and is relayed as before.
- "Keep me signed in on this device" on the login page, unticked by default: the browser's token is renewed after it expired, for `security.remember_days` (30 by default, 0 takes the box away), from that browser only. A password change ends it.
- The console in French beside English and German, with openHop's localisation taken up: every page, the terminal's output and about 290 of the sentences the program itself says. A "?" explains a figure or a column, by mouse and by keyboard.
- An app connected to a companion hosted on the node reads the modem board's supply voltage and temperature, as a contact asking over the mesh does. The last reading is used, for 15 minutes at most; with no reading, nothing is made up.
- Communications says why a room stays silent (a room sends its posts only to the members it heard since the node started, as firmware does) and what to do about it.
- Policy rules: groups nest (`{"all": [{"any": [...]}]}`); written that way, a drop rule used to drop every packet.
- The MCP listener that came with openHop's 1.19 work is off by default and its SDK is not installed unless asked for (`OPENHOP_INSTALL_MCP=1`). An upgrade never brings it to a node that does not have it.
- A plug-in installed from a wheel waits for the node (20 s on a Raspberry Pi 3) and restarts the running plug-in on its new release; stopping the service no longer reports a false crash.
- A browser that drops its connection no longer leaves a "Bad file descriptor" traceback in the journal on Python 3.13.
- No donation links. We do not ask for coffee.

## Install

What you need:

- a Raspberry Pi or another Debian-based Linux machine (ours is a Raspberry Pi 3 Model B);
- a LoRa board on USB flashed as a MeshCore KISS modem. Builds for the Heltec V3 and the Heltec V4.3 ship with the
  program, and [`firmware/kiss`](firmware/kiss) says how to build and flash one. The radio HATs openHop supports are
  expected to work as they do with openHop; we have not tested them.

On that machine:

```bash
git clone https://github.com/rmurray484/OpenCoreHop.git
cd OpenCoreHop
sudo ./manage.sh install
```

For an unattended installation (from a script or a plain SSH command), add `--yes`: every question is answered yes and the
messages are printed instead of shown in dialogs.

Then open the console in a browser on the same network: `http://<address of the machine>:8000`. It sends you to
HTTPS on port 8443; the browser warns once, because the node makes its own certificate. A setup wizard asks for the
node's name, the radio hardware, the radio settings and an admin password (15 bytes at most), and the node starts.
Later versions are installed from the console (System & Updates).

`manage.sh` installs and upgrades from this repository. The service, the folders and the Python package keep their openHop
names (`openhop-repeater`, `/etc/openhop_repeater`, `openhop_repeater`), so an existing openHop installation can be upgraded
in place and its configuration is kept. The Docker files and the buildroot script are still the openHop ones and have not
been adapted.

What the installer fetches, and from where:

| What | From | To leave it out |
|---|---|---|
| OpenCoreHop itself | this repository | |
| The radio engine (`openhop_core`), at a pinned commit | the openHop project on GitHub | |
| Other Python packages | PyPI | |
| Pre-built wheels of four of those packages, to spare ARM boards a long build | a server run by the openHop authors (`wheel.pymc.dev`) | `OPENCOREHOP_PREBUILT_WHEELS=0` |
| The modem flashing tool (`esptool`) | PyPI | `OPENCOREHOP_FLASH_TOOL=0` |
| Operating system updates from the console | your distribution's own package sources | `OPENCOREHOP_OS_UPDATES=0` |
| Whether MeshCore has published a new release, for the console's bell (at most twice a day; nothing about the node is sent) | GitHub's public API | `news: meshcore_releases: false` in the configuration |

Set a variable on the command line, for example `sudo OPENCOREHOP_PREBUILT_WHEELS=0 ./manage.sh install`. The choice is
remembered for later upgrades, including the ones started from the console. The plug-in catalogue is the openHop one;
`plugins: enabled: false` in the configuration turns plug-ins off.

## Bugs and ideas

Please open an issue: <https://github.com/rmurray484/OpenCoreHop/issues>. Say what hardware you run, what you expected and
what happened. Fixes that are useful to everyone are also offered to the openHop project.

## Credits and licence

OpenCoreHop exists because of the work of the openHop / pyMC authors and of the MeshCore project. It is distributed under
the same MIT licence (see `LICENSE`). OpenCoreHop is not an official MeshCore or openHop product.

---

The rest of this page is the original openHop Repeater README, kept for reference. Its links point to the openHop project.

# openHop Repeater

Lightweight Python MeshCore repeater daemon built on `openhop_core`.

Formerly `pyMC_Repeater` built on `pyMC_core`.

openHop Repeater is designed to run continuously on low-power Linux hardware such
as Raspberry Pi-class devices, Proxmox LXC containers, and network-attached
radio modems. It forwards LoRa packets, exposes a web dashboard, and provides
configuration tools for radio setup, policy management, monitoring, and
integrations.

## Contents

- [Overview](https://docs.openhop.dev/projects/openhop-repeater/what-is-openhop-repeater/)
- [Screenshots and dashboard](https://docs.openhop.dev/projects/openhop-repeater/web-dashboard/)
- [Supported Hardware](https://docs.openhop.dev/projects/openhop-repeater/hardware-setup/)
- [Installation](https://docs.openhop.dev/projects/openhop-repeater/installation/)
- [Configuration](https://docs.openhop.dev/projects/openhop-repeater/config-file/)
- [Policy Engine](https://docs.openhop.dev/projects/openhop-repeater/web-dashboard/)
- [Upgrading](https://docs.openhop.dev/projects/openhop-repeater/installation/#upgrading-an-older-pymc-installation)
- [Proxmox LXC Installation](https://docs.openhop.dev/projects/openhop-repeater/installation/#proxmox-lxc-with-ch341)
- [Uninstallation](https://docs.openhop.dev/projects/openhop-repeater/uninstallation/)
- [Docker Compose](https://docs.openhop.dev/projects/openhop-repeater/docker/)
- [Roadmap](#roadmap)
- [Contributing](https://docs.openhop.dev/projects/openhop-repeater/development/)
- [Support](#support)
- [Disclaimer](#disclaimer)
- [License](#license)

## Overview

The repeater daemon runs as a background service and forwards LoRa packets using
the `openhop_core` dispatcher and routing stack. The project favors a simple,
hackable architecture:

- CherryPy provides a lightweight HTTP server for the web UI and API.
- The web interface supports setup, monitoring, logs, configuration, and updates.
- Packet routing, policy checks, storage, sensors, GPS, MQTT, and optional
  pyMC_Glass integration are kept in modular components.
- Hardware support covers direct SPI radios, CH341 USB-to-SPI adapters,
  openHop TCP/USB modem firmware, and KISS serial modems.

Real-world deployment feedback is especially welcome. Dense networks, unusual
hardware, and production-style installations are the best way to find the rough
edges and make the repeater better for everyone.

## Screenshots

### Dashboard

![Dashboard](docs/dashboard.png)

Real-time packet statistics, neighbor discovery, and system status.

### Statistics

![Statistics](docs/stats.png)

Historical statistics and performance metrics.

## Network and MQTT usage

The matching RepeaterUI feature adds **Network and MQTT usage** to the existing
**System Stats** page. Select a rolling 1-hour, 6-hour, 24-hour (default), 2-day or
1-week window and one network interface
to see upload/download totals. MQTT lists locally accepted published payload
bytes and messages per broker, plus the combined total. Display units scale as
**B, KB, MB, GB** (decimal bytes, not bits).

History is collected automatically while Repeater runs and stored as minute
buckets in the existing `repeater.db`, retaining eight days. The current minute
is excluded; allow up to two minutes after first startup for complete-minute
history to appear. No Prometheus installation is required. The authenticated
read-only API is `GET /api/network_usage?hours=24` (`hours`: integer 1–168).
All windows are rolling durations, not calendar periods; omitting the duration
defaults to 24 hours. The legacy `days` query (integer 1–7) remains supported but
is deprecated; supplying both `hours` and `days` returns HTTP 400. Responses
include integer `hours` and compatibility `days = hours / 24` (fractional for
subday windows). Bounds remain minute-aligned and half-open, excluding the
current minute. Existing history is reused without a reset or schema migration.

- Interface usage covers the visible network namespace: a Docker/LXC install
  measures container-visible traffic, not the entire physical host. Select the
  uplink explicitly; adding bridge, VPN and physical interface totals can double
  count the same traffic.
- The API's nullable `default_interface` recommends the current default-route
  interface only when it is a returned history source and its NIC is currently
  up and non-loopback. Clients may use it for initial selection only, never to
  override a manual choice. It is not chosen by traffic volume or NIC name.
  Discovery reads Linux namespace `/proc/net/route` and `/proc/net/ipv6_route`
  with a 256 KiB cap per file. It requires up, non-reject routes, selects the
  minimum metric separately per family, and returns null for tied interfaces,
  differing IPv4/IPv6 winners, source-specific defaults, active split-default
  `/1` routes, malformed/unreadable/oversized tables, or unsupported platforms.
  This is a best-effort main-table hint, not a complete policy-routing lookup:
  source rules, additional routing tables and destination-specific VPN routing
  can choose another interface. Check the uplink manually for those setups;
  route and NIC state can also change immediately after discovery.
- `/api/mqtt_status` also exposes Treehouse-00's compatible per-broker `sent`
  object (`messages`, `payload_bytes`) for API clients that need current-session
  counts. These reset when the connection object is recreated or the service
  restarts, survive ordinary reconnects, and exclude Glass's separate client.
  Both values are read atomically as one copied snapshot. They use the same
  successful local-publish handoff as persistent history, not a second publish
  or an extra addition to the rolling totals. Use `/api/network_usage` for the
  selected rolling window, retained history and Glass totals.
- MQTT figures count UTF-8 payload bytes accepted by the local MQTT client,
  including status updates, separately for each broker copy. They do not confirm
  broker receipt or include protocol/TLS/TCP overhead and retransmissions. Glass
  MQTT telemetry is listed separately when enabled. Renaming a broker starts a
  new usage source; retained history remains visible.
- Partial windows are marked. Repeater downtime is not backfilled; counter
  resets/reappearing interfaces establish a fresh baseline. Abrupt process loss
  can lose unflushed samples, and prolonged database failure discards bounded
  pending data rather than retaining an unlimited queue.

These figures help estimate a mobile-data allowance; the carrier/router meter
remains the billing cross-check. Existing packet history cannot reconstruct
usage before this feature began collecting it.

## Supported Hardware

openHop Repeater supports these radio backends:

- **SX1262 over Linux SPI**: set `radio_type: sx1262`
- **SX1262 over CH341 USB-to-SPI**: set `radio_type: sx1262_ch341`
- **openHop Modem over Wi-Fi/Ethernet**: set `radio_type: modem_tcp`
- **openHop Modem over USB-CDC**: set `radio_type: modem_usb`
- **KISS serial modem**: set `radio_type: kiss`
- **No radio hardware**: set `radio_type: null` for setup, testing, or API-only work

> [!CAUTION]
> **Compatibility**
>
> This project targets single-radio SX1262-class transceivers and supported
> modem integrations. It does not support UART-only HATs or SX1302/SX1303
> concentrator boards.

| Interface | Status |
|-----------|--------|
| Native SX1262 SPI radio | Supported |
| CH341 USB-to-SPI bridge | Supported |
| openHop TCP modem | Supported |
| openHop USB-CDC modem | Supported |
| KISS serial modem | Supported |
| UART-only HATs | Not supported |
| SX1302/SX1303 concentrator boards | Not supported |

The following devices have out-of-the-box presets or known support:

| Device Name | Platform | TX Power | Connection | Radio Module | Link |
|-------------|----------|----------|:----------:|:------------:|------|
| HackerGadgets uConsole | uConsole / Raspberry Pi CM | Up to 22 dBm | SPI | SX1262-class | [View](https://www.clockworkpi.com/home-uconsole) |
| Zindello Industries UltraPeater | Luckfox | Up to 30 dBm | SPI | E22, E22P | [View](https://zindello.com.au/ultrapeater/) |
| MeshSmith PiMesh-1W | Raspberry Pi | Up to 30 dBm | SPI | E22P | [View](https://meshsmith.net/products/pimesh-1w) |
| MeshSmith EtherMesh-1W | Network | Up to 30 dBm | TCP | E22P | [View](https://meshsmith.net/products/ethermesh-1w) |
| Frequency Labs meshadv-mini | Raspberry Pi | Up to 30 dBm | SPI | E22 | [View](https://www.etsy.com/shop/FrequencyLabs) |
| Frequency Labs meshadv | Raspberry Pi | Up to 30 dBm | SPI | E22 | [View](https://www.etsy.com/shop/FrequencyLabs) |

Always confirm pin mappings, antenna setup, regional frequency rules, and TX
power limits before transmitting.

## Installation

### Install Git

```bash
sudo apt update
sudo apt install git -y
```

### Clone The Repository

```bash
git clone https://github.com/openhop-dev/openhop_repeater.git
cd openhop_repeater
```

### Quick Install

```bash
sudo bash ./manage.sh install
```

The installer will:

- Create a dedicated `repeater` service user with hardware access
- Install application files to `/opt/openhop_repeater`
- Create the configuration directory at `/etc/openhop_repeater`
- Create the log directory at `/var/log/openhop_repeater`
- Launch the interactive radio and hardware setup wizard
- Install and enable the `openhop-repeater` systemd service

After installation:

```bash
# View live logs
sudo journalctl -u openhop-repeater -f
```

Open the web dashboard at:

```text
http://<repeater-ip>:8000
```

### Development Install

```bash
pip install -e .
```

For development tools:

```bash
pip install -e ".[dev]"
```

## Configuration

The main configuration file is created during installation:

```text
/etc/openhop_repeater/config.yaml
```

### Setup Wizard

The web-based setup flow guides you through repeater identity, hardware
selection, radio presets, and login setup.

New installs hash local login passwords with Argon2id. Existing installs explicitly opt in;
see [password storage and recovery](docs/password-storage.md) for the 15-byte wire limit,
optional separate credentials file, and upgrade/rollback guidance.

#### Start Setup

![Onboarding Step 1](docs/onboarding1.png)

#### Repeater Name

![Onboarding Step 2](docs/onboarding2.png)

#### Hardware Type

![Onboarding Step 3](docs/onboarding3.png)

#### Choose A Preset

![Onboarding Step 5](docs/onboarding5.png)

#### TX Power

TX power defaults to 14 dBm and can be changed later.

![TX Power Notice](docs/onboarding-tx-disclaimer.png)

#### Set A Password

![Onboarding Step 6](docs/onboarding6.png)

#### Update TX settings

![Radio Configuration](docs/config.png)

#### Run CAD Calibration

![CAD Calibration](docs/CAD-Tool.png)

### Reconfigure Radio And Hardware

To reconfigure radio and hardware settings after installation:

```bash
sudo bash setup-radio-config.sh /etc/openhop_repeater
```

You can also launch the management menu:

```bash
sudo ./manage.sh
sudo systemctl restart openhop-repeater
```

### Optional pyMC_Glass Integration

openHop Repeater supports an optional `glass` configuration section for
pyMC_Glass control-plane integration. When enabled, the repeater sends periodic
`/inform` payloads to pyMC_Glass, receives queued commands, and reports command
results on the next inform cycle.

Minimal example:

```yaml
glass:
  enabled: true
  base_url: "http://localhost:8080"
  inform_interval_seconds: 30
```

## Policy Engine

Use the policy engine to create packet management rules from the
web interface.

![Policy](docs/config-policy.png)

### Example: Drop Channel packets over two hops
![Policy Example](docs/policy-example1.png)

## Upgrading

### Web Interface

The web interface can upgrade an installation or switch branches.

> [!NOTE]
> Docker installs cannot be upgraded or branch-switched from the web interface.
> Update the container image instead.

Existing native installations must run the updated `sudo bash ./manage.sh upgrade`
once as an administrator to replace the privileged OTA helper after the security
update. Updating only the Python package or using the old web updater does not
refresh that helper. This also applies the native allocator default and enables
future web upgrades to maintain it. See
[native upgrade prerequisites](docs/plugins.md#native-upgrade-prerequisite).

![Upgrade](docs/webui-upgrade.png)

### CLI

```bash
cd openhop_repeater
sudo bash ./manage.sh upgrade
```

The upgrade script will:

- Pull the latest code from the main branch
- Update application files
- Upgrade Python dependencies if needed
- Restart the service automatically
- Preserve the existing configuration

### Native memory default

Native systemd installations set `MALLOC_ARENA_MAX=2` before Python starts to
reduce glibc heap fragmentation. Fresh installs, command-line upgrades and web
upgrades using the refreshed privileged helper receive this default. Existing
administrator allocator settings are preserved by the web-upgrade migration.
Docker, Buildroot and manually launched processes keep their existing behavior.

Fewer arenas can increase allocator contention on some workloads. To restore
glibc's automatic arena limit, run `sudo systemctl edit openhop-repeater` and add:

```ini
[Service]
Environment=MALLOC_ARENA_MAX=0
```

Then run `sudo systemctl restart openhop-repeater`. Later native upgrades preserve
this service override. See the [glibc allocator documentation](https://sourceware.org/glibc/manual/latest/html_node/Memory-Allocation-Tunables.html).

## Proxmox LXC Installation

openHop Repeater can run inside a Proxmox LXC container using a CH341 USB-to-SPI
adapter or an openHop Modem over TCP or USB. This is useful for headless,
always-on deployments without dedicating a full Raspberry Pi.

### Requirements

Software:

- Proxmox VE 8.x or 9.x host; 9.x is recommended for new deployments
- A matching Debian 13 standard LXC template available through `pveam`
- Internet access from the container during installation and updates

Hardware, choose one:

- CH341 USB-to-SPI adapter with VID `1a86` and PID `5512`, connected to the
  Proxmox host and wired to an SX1262-based LoRa module such as an Ebyte
  E22-900M30S. Select the optional host-side CH341 udev rule for this setup.
- openHop Modem over TCP, such as MeshSmith EtherMesh-1W, reachable from the
  container network. This does not need the CH341 udev rule or a USB device.
- openHop Modem over USB, connected to the Proxmox host. The installer enables
  general USB passthrough by default; the CH341 udev rule is not needed.

### One-Line Install

Run this command on the Proxmox host, not inside a container:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/openhop-dev/openhop_repeater/main/scripts/proxmox-install.sh)"
```

Replace `main` in the URL with another branch name if needed.

The installer will prompt for container settings (container ID, hostname, RAM,
disk, bridge, etc.), whether to install the host-side CH341 udev rule, and
whether to download the optional openHop Console WebUI. It will then:

1. Download a Debian 13 LXC template matching the Proxmox host architecture.
2. Create a privileged container with USB passthrough.
3. Install the host-side CH341 udev rule only when selected. This is not needed
   for openHop Modem TCP or USB connections and defaults to No.
4. Start the container, wait for network access, then run a full Debian package
   update and upgrade.
5. Clone the repository and pre-seed CH341 GPIO pin mappings.
6. Install an `update` command for Debian and openHop Repeater updates.
7. Run `manage.sh install` inside the container.
8. Optionally install openHop Console WebUI assets after Repeater installation.
   The public Console distribution repository is cloned as a depth-one,
   single-branch checkout without tags at `/root/pymc_console`, minimizing disk
   usage while keeping it upgradeable in the same way as Repeater. Console is
   not selected as the default frontend, allowing the Repeater setup wizard to
   be completed first.
9. Display the dashboard URL.

### Default Container Settings

| Setting | Default |
|---------|---------|
| Container ID | Next available |
| Hostname | `openhop-repeater` |
| RAM | 1024 MB |
| Disk | 4 GB |
| CPU cores | 2 |
| Bridge | `vmbr0` |
| VLAN ID | None |
| Storage | `local-lvm` |
| Password | `openHop1!` |
| Host-side CH341 udev rule | No |
| openHop Console WebUI | No |

### After Installation

```bash
# Enter the container
pct enter <CTID>

# View service logs
journalctl -u openhop-repeater -f

# Manage the repeater
cd /opt/openhop_repeater
bash manage.sh
```

Run `update` inside the LXC to update Debian packages, fast-forward the branch
selected during installation, and run `manage.sh upgrade`. The command first
lists every action and requires a `y/N` confirmation. When Console is installed,
it also updates `/root/pymc_console` and refreshes the Console assets:

```bash
update
```

If openHop Console WebUI was installed, complete the Repeater setup wizard
before selecting `openHop Console` from Web Settings.

Open the dashboard at:

```text
http://<container-ip>:8000
```

### CH341 GPIO Pin Mapping

The Proxmox installer pre-configures CH341 GPIO pins for an E22 module. These
are not Raspberry Pi BCM pin numbers:

| Function | CH341 GPIO | Pi BCM Default |
|----------|-----------:|---------------:|
| CS | 0 | 21 |
| RXEN | 1 | -1 |
| Reset | 2 | 18 |
| Busy | 4 | 20 |
| IRQ | 6 | 16 |

The installer also enables `use_dio3_tcxo` and `use_dio2_rf` for E22 modules.

### Troubleshooting

- **USB device not found**: confirm the CH341 is plugged into the Proxmox host
  and appears in `lsusb -d 1a86:5512`.
- **Permission denied on USB**: the installer creates
  `/etc/udev/rules.d/99-ch341.rules`. Run `udevadm trigger` on the host if
  needed.
- **Container cannot see USB**: verify USB passthrough lines exist in
  `/etc/pve/lxc/<CTID>.conf`:

  ```text
  lxc.cgroup2.devices.allow: c 189:* rwm
  lxc.mount.entry: /dev/bus/usb dev/bus/usb none bind,optional,create=dir 0 0
  ```

- **NoBackendError for libusb**: the installer installs `libusb-1.0-0`
  automatically. If needed, run `apt-get install libusb-1.0-0` inside the
  container.

## Uninstallation

Read the [Uninstallation guide](https://docs.openhop.dev/projects/openhop-repeater/uninstallation/)
and make a durable backup before continuing. The native uninstaller performs a
complete removal after one confirmation: it deletes the current and legacy
installation, configuration, logs, data, and the `repeater` service user.

```bash
sudo bash ./manage.sh uninstall
```

The script attempts a best-effort configuration-only backup under `/tmp`, but that
is not a durable or complete backup and may be removed automatically. It does not
prompt separately for individual paths. Docker Compose removal and persistent
volume cleanup are separate operations covered by the guide.

## Docker Compose

You can run openHop Repeater in Docker using the published image.

Copy `.env.example` to `.env` before starting:

```bash
cp .env.example .env
```

Set `DIALOUT_GID`, `GPIO_GID`, and `SPI_GID` from `getent group dialout`,
`getent group gpio`, and `getent group spi` if your host values are different.

Default storage should use Docker named volumes. This avoids Portainer creating
root-owned `./config` and `./data` bind mount folders on first start. If you
want host bind mounts, use absolute host paths and pre-create/chown them to
`15888:15888`.

Do not mount `./config.yaml:/etc/openhop_repeater/config.yaml`; Docker can create
that source as a directory, which breaks startup.

### Setup

1. Copy `.env.example` to `.env`.
2. Review `.env` and update `OPENHOP_REPEATER_IMAGE`, `DIALOUT_GID`,
   `GPIO_GID`, or `SPI_GID` if needed.
3. Configure `docker-compose.yml` for your hardware. Remove every device mapping
   that is absent or unnecessary: the shipped file enables SPI, GPIO, and USB
   bus examples. Network-radio installations do not need those mappings.
4. Add a serial-modem mapping only after preparing its host device path.
5. Pull and start the container.

```bash
docker compose up -d
```

The Docker image includes the default RepeaterUI but no longer downloads or bundles
openHop Console. Install optional Console functionality through the plugin catalogue.

Before upgrading an older image with `/opt/pymc_console/web/html` selected as its
frontend, switch back to the default RepeaterUI. The old bundled directory is absent
from new images. Existing plugin data remains in the persistent data volume.

### Image updates and persistent plugins

For a published image, select the intended image tag in `.env`, then run:

```bash
docker compose pull
docker compose up -d
```

For a local source build, after updating the intended branch:

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

Pulling Git changes or restarting a container alone does not rebuild its image.
The Dockerfile packages the frontend assets present in the build context; it does
not fetch or build the default RepeaterUI. Native installs likewise package the
compiled UI in this repository, not the standalone UI repository's current branch.
Frontend source changes belong in
[RepeaterUI](https://github.com/openhop-dev/openHop_RepeaterUI). Before distributing
a matching backend, refresh and verify the complete compiled UI in a backend
packaging PR. See [Bundling the default RepeaterUI](docs/frontend-packaging.md) for
the build, provenance and real-wheel verification steps. Do not hand-edit generated
JavaScript. Optional Console installation is managed through the plugin catalogue,
independently of image builds.

Back up both config and data volumes before upgrading. Do **not** use
`docker compose down -v` if you want to retain configuration and plugins.
The default data volume contains plugin releases, retained wheels, venvs,
settings, logs, and manager state. A custom `plugins.root` outside that volume
needs its own persistent writable mount.

Plugin venvs can rebuild after a Python minor-version change. Keep retained wheels;
plugins with external dependencies may need network access and compatible packages
to rebuild. Older installations without retained wheels need plugin reinstallation.
Changing CPU architecture or absolute storage paths is not covered by minor-version
rebuild detection.

The image runs Repeater and its plugin manager as an unprivileged user under a
supervisor and `tini`. To run without the manager, set `plugins.enabled: false` in
configuration, or explicitly add this to the Compose service:

```yaml
environment:
  OPENHOP_PLUGIN_MANAGER: "0"
```

Putting that variable only in `.env` does not pass it through the shipped Compose
file. Repeater remains available without the manager; plugin operations are then
unavailable. Plugins are trusted applications, not sandboxed code.

On startup, existing user configuration overrides defaults from the current image's
bundled example; an older example in the config volume is preserved but is not the
upgrade merge source. Keep config writable by the image user. The temporary merged
config fallback is not persistent; use an absolute `storage.storage_dir` inside the
mounted data directory.

The volume variables accept the default named volumes or absolute bind paths. If
you choose another named volume, also declare it under top-level `volumes:`; use
`external: true` when intentionally attaching an existing volume.

### Example `docker-compose.yml`

```yaml
services:
  openhop-repeater:
    image: ${OPENHOP_REPEATER_IMAGE:-${PYMC_REPEATER_IMAGE:-openhop/openhop-repeater:main}}
    container_name: openhop-repeater
    restart: unless-stopped
    ports:
      - 8000:8000

    devices:
      # SPI devices. Your paths may differ. Remove if not using SPI hardware.
      - /dev/spidev0.0
      - /dev/gpiochip0

      # USB devices. Uncomment/change only if needed.
      # - /dev/bus/usb/002:/dev/bus/usb/002

      # USB serial modem. See "USB serial modems" below before using a
      # /dev/serial/by-id/ path here.
      # - /dev/openhop-modem:/dev/openhop-modem

    cap_add:
      - SYS_RAWIO

    group_add:
      - "${DIALOUT_GID:-20}"
      - "${GPIO_GID:-986}"
      - "${SPI_GID:-989}"
      - plugdev

    volumes:
      - ${OPENHOP_CONFIG_VOLUME:-${PYMC_CONFIG_VOLUME:-openhop-repeater-config}}:/etc/openhop_repeater
      - ${OPENHOP_DATA_VOLUME:-${PYMC_DATA_VOLUME:-openhop-repeater-data}}:/var/lib/openhop_repeater

volumes:
  openhop-repeater-config:
  openhop-repeater-data:
```

### USB serial modems

A `/dev/serial/by-id/` path is the stable way to name a USB modem, but it cannot
always be handed to a container. ESP32-S3 boards that use the chip's native
USB-Serial-JTAG peripheral report their factory MAC address as the USB serial
number, colons included, so udev produces a name like:

```
/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_60:55:F9:C0:27:18-if00
```

Docker parses `devices:` entries as `host:container[:permissions]` and has no way
to escape a colon inside the path, so that name is rejected. `/dev/serial/by-path/`
does not help either, since those contain PCI addresses with colons of their own.

Two further things to know: `/dev/serial/by-id` is built by udev on the host, and
udev does not run inside the container, so the directory is not visible in there
unless you bind-mount it. And a bare `/dev/ttyACM0` is not stable across re-plugs
or reboots.

Install the udev rule shipped with openHop Core, which creates a colon-free
symlink that survives re-plugs:

```bash
sudo cp 99-openhop-modem.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=tty --action=change
```

Then map the symlink and point the config at the same path:

```yaml
devices:
  - /dev/openhop-modem:/dev/openhop-modem
```

```yaml
kiss:
  port: "/dev/openhop-modem"
```

The rule matches USB ID `303a:1001`, which every ESP32-S3 board using native USB
shares. With more than one attached, pin the rule to a single board's serial
number — the rules file has a commented example and the `udevadm` command to read
it.

## Roadmap

- [ ] **Public map integration**: submit repeater location and details to a
  public map for discovery.
- [ ] **Remote administration over LoRa**: manage repeater configuration from
  the mesh.
- [ ] **Trace request handling**: respond to trace and diagnostic requests from
  the mesh network.

## Contributing

Contributions are welcome.

1. Fork the repository and clone your fork.
2. Create a feature branch from `dev`:

   ```bash
   git checkout -b feature/your-feature-name dev
   ```

3. Make your changes and test with real hardware when possible.
4. Commit with a clear message:

   ```bash
   git commit -m "feat: describe your change"
   ```

5. Push to your fork and open a pull request against `dev`.

Include a clear description, hardware tested, and any related issues.

### Development Setup

```bash
# Install in development mode with dev tools (ruff, pytest, mypy, etc)
pip install -e ".[dev]"

# Install pre-commit hooks
pip install pre-commit
pre-commit install

# Run checks manually
pre-commit run --all-files
```

Hardware support for LoRa radio drivers is included in the base installation
through `openhop_core[hardware]` on Linux. On other platforms (e.g. macOS),
`openhop_core` is installed without the hardware extra, since `spidev` and
similar packages only build against the Linux SPI kernel headers.

Pre-commit hooks will automatically:
- Lint and auto-fix Python issues with Ruff
- Validate formatting with Ruff formatter
- Fix trailing whitespace and other file issues

## Support

- [openHop Core](https://github.com/openhop-dev/openhop_core)
- [MeshCore Discord](https://meshcore.gg)

## Disclaimer

This software has been tested on actual hardware, but it is provided "as is"
without warranty of any kind, express or implied. No guarantee is made about
performance, compatibility, or suitability for any particular purpose.

By using this software, you acknowledge and agree that:

- You use it entirely at your own risk.
- The author is not responsible for hardware damage, data loss, or system
  failures.
- You are responsible for complying with local radio regulations and licensing
  requirements.
- No support or warranty is guaranteed, though community assistance may be
  available.

This software is intended for educational and experimental use. Always test in a
controlled environment before production deployment.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for
details.
