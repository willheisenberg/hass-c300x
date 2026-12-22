# BTicino Classe 300X for Home Assistant

Home Assistant integration for the BTicino Classe 300X (C300X) video door entry system, installable through [HACS](https://hacs.xyz).

The integration has two ways of reaching the gateway:

- **Local**:
  - OpenWebNet on port 20000: ring and door events, opening locks.
  - SIP over TLS on port 5061: camera, speaker, opening locks.
  - SRTP for audio and video.

  Viewing a door station, talking to it and opening locks work without the internet.
- **Cloud SIP** (the Door Entry app's SIP account): the doorbell call itself. The gateway forwards a ring only to the cloud, like it does for the app on your phone. It is used to see the visitor while it rings and to answer the call. The bus still reports rings when the cloud is down.

When the gateway cannot be reached directly (it dropped off the Wi-Fi of the router, or the network in between is down) while it is still online, opening locks and calling a door station (live view, *Refresh image*, speaker) go through the cloud SIP proxy instead. Home Assistant also starts in that case. Ring and door events need the bus: they come back once the gateway is reachable again. If the gateway itself is offline, neither way works.

During setup, the BTicino cloud provides the gateway's OpenWebNet password and SIP credentials, and signs a SIP certificate.

## Features

| Entity | Description |
|---|---|
| `event` Doorbell | `ring`: someone rings. Attributes `address` (door station) and `name` (see *Names*). With several door stations the bus names the station up to seconds after the ring: if it is not known within 2 s, `ring` comes without an address and `station` follows with it |
| `event` Door | A lock was opened, from the app, an indoor unit or Home Assistant. Attributes `address`, `name` and `source` (`4` = the app, `4xxx` = an indoor unit) |
| `binary_sensor` Ringing | On while a door station rings |
| `binary_sensor` Call in progress | Diagnostic: Home Assistant is in a call with a door station |
| `binary_sensor` Cloud connection | Diagnostic: registered to the cloud SIP server (needed to answer) |
| `button` Answer / Hang up | Pick up the ringing call, end it (or decline it while it rings). Unavailable when there is nothing to answer or end; attribute `station` = the door station concerned |
| `button` Open door / Open lock *n* | One per configured lock |
| `button` Stair light | Only if an address is configured (untested) |
| `button` Refresh image | Calls the main door station for a few seconds to update its image |
| `camera` (one per door station) | Live view with sound and, from Home Assistant 2026.12, a microphone button; last image otherwise |
| `media_player` Speaker | Plays a file, a stream or a TTS message on the door station speaker |

### Door stations and addresses

Every door station, lock and actuator has a bus address.

- **Door stations.** Ring once at each door station and look at the `address` attribute of the Doorbell event. That address goes into the *Door stations* option. Each door station gets its own camera.
- **Locks.** Open each door from the app and read the address on the Door event.
- **Other actuators.** A lock address can be any bus actuator. On some installations, calling the elevator is one.

#### Example: a building with a front door, two gates and an elevator

Found as above on a real installation (German names, so German entity IDs):

| Bus address | What it is | Option |
|---|---|---|
| 210 | Front door station (main), its lock opens the front door | *Door stations*, *Locks* |
| 21 | Gate 1 station, its lock opens the gate's pedestrian door | *Door stations*, *Locks only after a ring* |
| 22 | Gate 2 station, same | *Door stations*, *Locks only after a ring* |
| 212 | Elevator station, its "lock" calls the elevator | *Door stations*, *Locks* |
| 230 | Gate 1, whole gate | *Locks* |
| 231 | Gate 2, whole gate | *Locks* |

Options:

```text
Door stations:             210, 21, 22, 212
Locks:                     210, 230, 231, 212
Locks only after a ring:   21, 22
Names:                     21=Tor 1, 22=Tor 2, 210=Haustür, 212=Fahrstuhl
```

The pedestrian doors 21 and 22 only open while their gate station rings or talks, so they are not
in *Locks* but in *Locks only after a ring*. The lock of the main station (210) is the *Open door* button.
One card per station, each with its own buttons:

```yaml
- type: custom:doorentry-camera-card
  entity: camera.classe_300x_haustur
  title: Haustür
  buttons:
    - entity: button.classe_300x_tur_offnen
      name: Öffnen
      icon: mdi:door
    - button.classe_300x_abnehmen
    - button.classe_300x_auflegen
- type: custom:doorentry-camera-card
  entity: camera.classe_300x_tor_1
  title: Tor 1
  buttons:
    - entity: button.classe_300x_turoffner_21
      name: Tür
      icon: mdi:door-sliding
    - entity: button.classe_300x_turoffner_230
      name: Ganzes Tor
      icon: mdi:gate
    - button.classe_300x_abnehmen
    - button.classe_300x_auflegen
- type: custom:doorentry-camera-card
  entity: camera.classe_300x_tor_2
  title: Tor 2
  buttons:
    - entity: button.classe_300x_turoffner_22
      name: Tür
      icon: mdi:door-sliding
    - entity: button.classe_300x_turoffner_231
      name: Ganzes Tor
      icon: mdi:gate
    - button.classe_300x_abnehmen
    - button.classe_300x_auflegen
- type: custom:doorentry-camera-card
  entity: camera.classe_300x_fahrstuhl
  title: Fahrstuhl
  buttons:
    - entity: button.classe_300x_turoffner_212
      name: Fahrstuhl holen
      icon: mdi:elevator-passenger
    - button.classe_300x_abnehmen
    - button.classe_300x_auflegen
```

### When someone rings

While a door station rings, its camera shows the visitor without answering: the indoor units and the phones keep ringing. **Answer** takes the call. The others stop ringing, and the speaker and the live view now talk to the visitor. **Hang up** ends the call.

Some locks only open during a call with their door station, for example the pedestrian door of a gate station. Its address is the station's own. List these locks under *Locks only after a ring*. Their buttons are unavailable while that station does not ring or talk.

A cloud ring that the bus does not confirm is ignored while the bus connection is up: no event, no answer, no video. The cloud INVITE alone is not authenticated.

### Live view, listening and talking

Opening a camera calls its door station: the station's screen and camera light turn on. Home Assistant's go2rtc plays the video and the station sound in the browser over WebRTC. The integration serves them on `127.0.0.1` only, behind a random path. The station microphone is very quiet, so its sound is amplified (+24 dB).

To talk from the live view, on Home Assistant 2026.12 or newer:

1. Turn on *Settings → System → Labs → Two-way audio*.
2. Open Home Assistant over **HTTPS**: browsers only give the microphone to secure pages. `http://localhost` also works.
3. Open a camera and press the microphone button. What you say is played on the door station speaker. It uses the *Speaker gain* option.

The door station is half-duplex: while you talk, its microphone is muted. Release the microphone button to hear the answer. While a station rings, answer first; before that, nothing is sent to the visitor.

Without the labs feature, or on older versions, the live view has sound but no microphone button.

Still images (dashboard cards) show the last image of each door station, kept over restarts. It is renewed after every ring and live view, and every hour from 7:00 to 22:00 (options *Image refresh*, *from*, *until*). Every refresh is a short call: the station screen lights up for a few seconds. Right after installation, or after adding a station, the missing images are fetched within a minute. The *Refresh image* button renews the main station's image at any time.

### Examples

Save a snapshot of the ringing door station:

```yaml
automation:
  - alias: Doorbell snapshot
    triggers:
      - trigger: state
        entity_id: event.classe_300x_doorbell
        not_from: [unavailable, unknown]  # not the old event again after a lost bus connection
    conditions:  # once per ring, when the door station is known
      - "{{ trigger.to_state.attributes.address is not none }}"
    actions:
      - delay: 3   # the first images arrive about 2 s after the ring
      - action: camera.snapshot
        target:
          entity_id: >
            {{ {'21': 'camera.classe_300x_gate', '210': 'camera.classe_300x'}
               .get(trigger.to_state.attributes.address, 'camera.classe_300x') }}
        data:
          filename: "/config/www/rings/{{ now().strftime('%Y%m%d_%H%M%S') }}.jpg"
```

Play a message when someone rings:

```yaml
automation:
  - alias: Message at the door
    triggers:
      - trigger: state
        entity_id: event.classe_300x_doorbell
        not_from: [unavailable, unknown]  # not the old event again after a lost bus connection
    conditions:  # not again for the "station" event of the same ring
      - "{{ trigger.to_state.attributes.event_type == 'ring' }}"
    actions:
      - action: button.press
        target:
          entity_id: button.classe_300x_answer
      - action: tts.speak
        target:
          entity_id: tts.google_translate_en_com
        data:
          media_player_entity_id: media_player.classe_300x_speaker
          message: "Hello, I'll be right down."
```

Without answering, the message is played once the ringing is over, because a door station refuses our calls while it rings. If the visitor hung up less than 15 s ago, the message is refused rather than played to an empty door.

A dashboard card per door station comes with the integration (`custom:doorentry-camera-card`, no extra installation): the last image, a **Live** button (video, sound and the microphone button, right in the card) and the buttons of that station. Buttons with `confirm: true` must be tapped twice. *Answer* and *Hang up* are only usable in the card of the station that rings or talks. While a station rings, its card shows a red bar and plays a doorbell sound (at most a minute; `ring_sound: false` turns it off). Browsers only play sound after a tap on the page: tap the bar if it asks for it. For a tab in the background, turn off *Profile → This browser → Suspend background connections*. A pressed button flashes.

```yaml
type: custom:doorentry-camera-card
entity: camera.classe_300x_gate
title: Gate
buttons:
  - entity: button.classe_300x_open_lock_21
    name: Door
    icon: mdi:door-sliding
  - entity: button.classe_300x_open_lock_230
    name: Whole gate
    icon: mdi:gate
  - button.classe_300x_answer
  - button.classe_300x_hang_up
```

The live view in the card stops when the gateway ends the call, after 60 s as in the app, and when you leave the dashboard. Tap **Live** again to go on watching.

Entity IDs depend on your device and station names: check them in *Settings → Devices & services*.

## Installation

1. HACS → ⋮ menu → *Custom repositories* → `https://github.com/willheisenberg/hass-c300x`, category *Integration*.
2. Install **BTicino Classe 300X**, then restart Home Assistant.
3. *Settings → Devices & services → Add integration → BTicino Classe 300X*.
4. Sign in with your **Door Entry** app account, pick the installation, then check the gateway's local IP address. Give it a fixed lease in your router or DHCP server.

The integration creates its own SIP account on the installation ("Home Assistant", next to the phones) and gets a certificate for it. It never takes a phone's account: a new certificate for it could replace the phone's one. The installation has a limit on devices (cloud error 461).

### Users and invitations

With the account password stored (**Remember the password** at setup, or later *Reconfigure → Cloud account*, which requests no new certificate):

- The **Access** sensor (diagnostic) shows how many people may use the installation; the `users` attribute lists them (id, email, name). It is updated every 6 hours. BTicino advises checking it for unknown users. The list is not written to the history database.
- The **Invite** action (`doorentry.invite`) sends an invitation by email, like the app. The person accepts it in the *DoorEntry for HOMETOUCH* app with their own account.
- The **Remove access** action (`doorentry.remove_user`) takes a person's access away, by the id from the list. Home Assistant's own account cannot be removed.

Accounts of the *DoorEntry for HOMETOUCH* app sign in as that app (the cloud answers the Classe 300X app's sign-in with code 211).

### Certificate renewal

The SIP certificate signed by the cloud is valid for about 2 years.

- If you tick **Remember the password** (at setup or when signing in again), the integration renews the certificate automatically 30 days before it expires. It also fetches the new gateway password if the gateway has been reset. The password is stored in Home Assistant's configuration storage, like other cloud integrations.
- Otherwise, a warning appears in *Settings → Repairs* 30 days before expiry, with a button to sign in again.

### Requirements

- Home Assistant 2025.2 or newer, with `ffmpeg`, which is already included in Home Assistant OS and the official Docker image. Talking from the live view needs 2026.12 or newer (see above).
- The Speex codec of the door station comes from the [`speex-codec`](https://pypi.org/project/speex-codec/) package, which Home Assistant installs. Wheels with libspeex built in are available for Linux (x86_64, aarch64, glibc and musl) and macOS. Nothing has to be installed by hand.

## Options

- **Door stations** (`20` by default): addresses of the door stations with a camera, comma-separated, main one first. The main one is used by the speaker outside of a doorbell call and by *Refresh image*.
- **Lock addresses** (`20` by default): comma-separated list, one button per lock.
- **Locks only after a ring**: locks that only open during a call with their door station (see above).
- **Stair light address**: empty by default.
- **Speaker gain** (18 dB by default): amplification of what is played on the door station speaker (messages and the microphone).
- **Names**: for example `21=Gate, 210=Front door, 230=Garage`. They name the cameras and the lock buttons, and appear as the `name` attribute of the events.
- **Image refresh** (60 min by default), **from** (7:00) and **until** (22:00): minutes between two images of every door station, only within these times (across midnight if *until* is earlier). Skipped while it rings or talks. A door station that gave no image (network down for a moment) is tried again every 5 min until it does. 0 = only after rings and live views.
- **Record answered calls** (off by default): saves what the visitor says during a call answered from Home Assistant, as a WAV file in `doorentry_recordings` in the configuration folder. Recording people may require their consent: tell them, for example in the message you play.

## Limitations

- One call at a time per gateway: opening another camera ends an idle view of the previous station.
- A door station refuses local calls while it rings (about 30 s). Without the cloud connection there is no video and no answering during that time.
- Through the cloud, opening and calls take about 2 s longer. While the bus connection is down the cloud is used right away; otherwise the gateway is given up after 2 s.
- The gateway ends every call to a door station after 60 s, even while talking, like in the app.
- Not field-tested: the stair light and Home Assistant's own SIP account.

## Development

```bash
pip install -r requirements_test.txt
ruff check custom_components tests
pytest
```

## Troubleshooting

Enable debug logs:

```yaml
logger:
  logs:
    custom_components.doorentry: debug
```

The integration diagnostics (*Download diagnostics*) redact the email, the passwords, the SIP account and the certificates.

## Technical documentation

The [`docs/`](docs/) folder describes the protocol (Eliot cloud API, OpenWebNet authentication, SIP commands, field tests). The [`tools/`](tools/) folder contains the standalone field-test scripts used to validate the protocol outside Home Assistant (see [`tools/README.md`](tools/README.md)).

## Disclaimer

Independent project, not affiliated with BTicino or Legrand. Use at your own risk.
