# Changelog

All notable changes to this project will be documented in this file.

## [1.9.1] - 2026-12-23

### Fixed
- **A cover that goes silent during a travel now shows the travel's target.**
  When a receiver stopped answering in the middle of a travel started from
  Home Assistant, the cover stopped showing it as moving after 20 seconds and
  kept the last position it had heard, e.g. "open 32 %" for a blind that had
  in fact closed. The receiver drives the motor on its own once it has
  acknowledged the command, so the cover now shows the target of that travel
  instead, with the new attribute `position_assumed` set to `true`. The next
  answer from the receiver replaces it with the real position. A travel
  started with a wall switch or remote has no known target and keeps the last
  reported position as before.
- **Connection quality values survive a restart.** The four link-quality and
  signal-strength sensors showed "unknown" after every restart of Home
  Assistant until the measurement was run again. They now keep the last
  measured values, and their `measured_at`, until the next measurement.

## [1.9.0] - 2026-12-23

### Upgrade notes
- **Weather station brightness has a new entity.** The old *Brightness (lx)*
  entity is removed on the first weather broadcast after the update. It is
  replaced by *Brightness* (0–100) and the new *Dusk* sensor (0–500), both
  without a unit. Automations and dashboards that used the old entity need the
  new one. All other weather-station entities keep their IDs.
- **Weather station temperature jumps up by 5 °C.** Earlier versions read it
  5 °C too low; the history is kept, so the graph shows a step at the update.
- **Comfort position set with an earlier version.** It was stored in the wrong
  scene. Set it again in the motor parameter dialog if you use the comfort
  button.

### Added
- **Device type `2D` (Actuator 24V UP) is now supported.** It is handled
  like the other in-wall actuators (`20`, `2E`): cover with tilt, and motor
  parameter configuration. (PR #31)
- **"Invert tilt" per device.** The options menu's display-direction step now
  also offers *Invert tilt*. The tilt direction is chosen per product
  (venetian blinds close towards the maximum slat angle, a slat roof towards
  the minimum); this flips that default for an installation mounted the
  other way round. HA-side only, the motor is not touched. (issue #7)
- **Support for serial ports via sockets.** It is now possible to connect to a
  WMS stick that is exposed to the network via `ser2net` or similar solutions,
  by entering `socket://<host>:<port>` as the serial port. A dropped network
  connection is detected on read and write and triggers the same automatic
  reconnect as a USB stick that disappears. (PR #15)
- **Switching plug receivers (device type `24`) as on/off lights.** The WMS
  Zwischenstecker that switches a light or socket reports device type `24`
  and a switching product type (e.g. `16` LightSwitching). It is now accepted
  by the scan and by "Add a device by serial number" and exposed as a light
  entity without brightness: on sends level 100, off sends level 0, using the
  same command the dimmers use. Plugs that were only ever paired to a handheld
  remote never answer the scan; add them by serial number. (issue #1)
- **Add a device by serial number.** Some actuators (e.g. the integrated
  lighting on a Lamaxa slat roof) are only ever paired to a handheld
  Wandsender and never join the WMS network on their own, so a broadcast scan
  never finds them. The options menu now offers "Add a device by serial
  number", which reads the device directly (product type, device type,
  firmware version) once its serial number is known - no re-pairing or
  Wandsender handshake required. See issue #8.
- **Per-device key/transmission mode.** Until now every unicast frame was sent
  with the factory key (`R06`). Radio motors answer that, but WMS Studio Pro
  addresses networked devices with the network key (`R11`), and some actuators
  - apparently including dimmers - answer nothing else. "Add a device by
  serial number" now probes `R11`, `R16`, `R01` and `R06`, stores the mode the
  device answers on, and uses it for all later commands to that device. If a
  device only answers on the broadcast PAN (`FFFF`), it never joined the
  network; this is logged but the device cannot be added. See issue #8.
- **Measure connection quality.** Every device gets a diagnostic button that
  asks the USB stick to probe the radio link to that device, plus four
  diagnostic sensors with the result: link quality and signal strength in
  each direction (stick to device, device to stick), as raw values reported
  by the stick. Useful to tell an out-of-range receiver from a protocol
  problem. (issue #16)
- **Device type `30` (plug receiver, newer generation) is now supported.**
  It answers the network scan like the known plug receiver (`21`) and is
  handled the same way, so awnings and sun sails driven by it show up as
  cover entities instead of being skipped as `<unknown>`. (issue #18)
- **Weather station battery sensor.** The weather broadcast carries the
  station's battery level (half-percent steps); it is now exposed as a
  diagnostic `sensor` entity. (issue #17)
- **`responding` attribute on covers.** `false` once a motor has left about
  a minute of position polls unanswered; position and tilt then show its
  last known state. A warning is logged when it stops and when it starts
  answering again.

### Fixed
- **Move commands to products without slats no longer carry a slat angle.**
  Roller shutters, awnings and other products without slats were sent a slat
  angle with every move command. The angle byte is now marked as unused for
  them. Products with slats and devices whose product type is unknown are
  sent the angle as before. (issue #34)
- **"Comfort position" now sets the comfort scene.** The motor parameter
  dialog wrote the comfort position and its slat angle into the first of the
  numbered scenes instead of the comfort scene that the comfort button on the
  handheld recalls. They now go to the comfort scene. A value set with an
  earlier version is still stored in that first scene; set the comfort
  position again to put it where it belongs.
- **No slat parameters for products without slats.** Roller shutters,
  awnings and the other products without slats have no slat angles, tilting
  time or tilting steps; the receiver keeps unused placeholder bytes there
  and ignores writes to them. The motor parameter dialog no longer offers
  these fields for such a product, and they are not written even if
  requested. Devices whose product type has not been read yet still show
  them. (issue #35)
- **Valance sensors of a product without a valance show "unavailable".**
  "Valance 1" / "Valance 2" used to sit at "unknown" forever on venetian
  blinds and other products that have no valance.
- **"Software version" and "Device type" no longer stay empty until the next
  restart.** The motor parameters and the device info are read once in the
  background after startup, when the radio is busy; a device that did not
  answer kept its diagnostic sensors unavailable or unknown until Home
  Assistant was restarted. Devices that are still missing an answer are now
  asked again after 30 seconds, 2 minutes and 10 minutes.
- **The motor-parameter dialog no longer writes fields nobody touched.**
  Parameters the device has not set (raw `0xFF`, e.g. comfort and away
  position on a plug receiver) were filled with fallback values in the form
  and written on save. Such fields now stay empty, and an empty field is never
  written. A comfort or away value can be returned to "not set" by ticking it
  under "Reset to not set", which also repairs devices where earlier versions
  wrote those values. When copying from a device that has them unset, they
  are ticked in advance and can be unticked. (issue #35)
- **Changed motor parameters now take effect without a power cycle.**
  New run times were written and read back fine, while the receiver kept
  positioning with the old ones. The new parameter block is now handed to the
  device through its transfer block, read back before it is committed, and the
  device is asked to take over the changed range. Afterwards the whole block
  is compared: any byte that changed without being part of the write is logged
  with its old and new value and the dialog reports it. If the device does not
  confirm the take-over, the values are written directly as before and the
  dialog says that they may only take effect after the device has been without
  power.
  (issue #34)
- **A blind could stay "moving" for hours, and positions jumped back during
  travel.** When two devices reported a new state at almost the same moment,
  the second report overwrote the first one with that device's previous
  state. A blind that had just reported "standing" was thrown back to
  "moving" and stayed there until its next command, because the stick only
  reports changes. With several blinds travelling at once this happened many
  times a day, mostly unnoticed as a position briefly jumping back
  (86 → 89 → 86). The reports are now merged one after the other. In
  addition every device's state is repeated once a minute even when
  unchanged, so a state that did go wrong corrects itself.
- **A tilt command could move the blind.** A tilt command has to name a
  position as well, and it named the last position the blind had reported.
  Sent while the blind was still travelling, that stopped it right there
  (e.g. at 72 % instead of closed); sent after a travel whose last report
  was missed, it drove a closed blind back up by one percent. A tilt command
  now names the target of the travel that is under way, so the blind
  finishes its travel and ends up with the new slat angle. The same applies
  to valance commands. Standing blinds and slat roofs behave as before.
- **"moving" now expires.** If a blind counted as moving does not answer
  for 20 seconds it is no longer reported as moving, and a warning with
  some queue diagnostics is logged. Until now "moving" stayed on for as
  long as the position polls went unanswered, and automations waiting for
  the blind to stop ran into their timeout.
- **Command queue: two races fixed.** Two timer threads could both find the
  queue idle and each send a message; the first one was then never
  completed. And a timeout timer that outlived its message could abort
  whichever message was in flight when it fired, which showed up as
  sporadic timeouts for devices that had in fact answered. The check and
  the hand-over are now one step, and each timeout belongs to its message.
  The position pollers also no longer queue a second poll for a device
  while one is still on the air.
- **Covers showed "open" instead of "opening"/"closing" during a travel.**
  The direction was dropped whenever another device reported between the
  command and its acknowledgement. It is now kept until the cover's own
  travel ends.
- **Slat-roof tilt ran the wrong way and "100 %" was silently ignored.**
  Three findings from testing on a Lamaxa L50 (issue #7):
  - HA "0 % tilt" drove the roof fully *open* and "100 %" fully closed: a
    slat roof is closed (louvres flat) at its *minimum* angle, the opposite
    of a venetian blind. Slat roofs now map HA 0 % = closed = minimum angle,
    and the cover's open/close buttons drive the louvres instead of sending
    a position command the motor has no axis for (which closed the roof on
    "open"). The position slider is no longer offered on such a cover.
  - When the motor's own tilt range could not be read (the one-shot read at
    startup usually finds a slat-roof motor asleep), every tilt command fell
    back to the venetian-blind range of -75..+75. "100 %" then became a
    target below the louvres' travel, which the motor acknowledges and does
    not execute - the "pressed 100 %, no reaction" in the test log. Slat
    roofs now fall back to the louvre range of -45..+90 instead, so every
    target lies inside the travel.
  - The tilt-range read is now retried in the background right after the
    motor answered a position poll (i.e. while it is awake) until it
    succeeds, instead of being given up for the whole session. The log line
    `slat-roof angle range for <SNR>: min=… max=…` shows when it did.
- **A new tilt command no longer lets the previous one fire afterwards.**
  Tapping the tilt slider (or Stop) while the motor had not yet answered the
  previous command only replaced commands still waiting in the queue; the
  command already *in flight* kept retrying, and each retry was appended
  behind everything else - so the motor received the old target after the
  new one, stopped and set off again. Reported on a Lamaxa L50 as
  "stopped responding and executed the stuff later" and
  "an intermediate stop before continuing" (issue #7). Now a newer command
  for the same device marks the in-flight move as superseded (no retry, a
  late reply is ignored), a retry of a user command keeps its place at the
  head of the queue instead of queuing behind the background position
  polls, and Stop is queued ahead of those polls as well. The same log shows
  the roof motor ignoring every frame for about 3 s in the middle of each
  travel and once for 13 s right after one, while the other devices kept
  answering; a tilt command to a slat roof is therefore now retried for up to
  about 15 s instead of 5 s, so a single tap outlasts such a gap.
- **"Add a device by serial number" now asks several times per radio mode.**
  The probe sent a single frame per key/transmission mode and waited 2 s.
  The slat-roof motor of the same installation (issue #7) typically ignores
  the first frame after an idle period and answers the second or third, so
  one frame per mode said little about a light that lives in the same
  family. Each mode is now tried with six frames at 0.5 s, and the two reads
  that follow a successful probe (firmware/device type, product type) repeat
  the same way. The whole probe can take about 20 s on a silent device; the
  log line `probe_radio_mode … -> no answer (6 frames, 0.5 s each)` shows
  each mode's result. (issue #8)
- **"Gerätetyp" and "Softwareversion" diagnostic sensors are now translated.**
  Their names were hard-coded in German while every other entity follows the
  Home Assistant language; they now read "Device type" / "Software version"
  in English and keep their German names in a German UI. Entity IDs are
  unchanged.
- **"Add a device by serial number" now says what it found.** When a device
  answers the probe but its type is unknown to the integration, the form and
  a log warning now show the device type, product type, firmware and radio
  mode, so the values can be reported without enabling DEBUG logging.
- **Weather stations without a temperature or rain sensor no longer report
  92.5 °C.** `FF` in the weather broadcast means "sensor not present"
  (e.g. *Wetterstation eco*). The temperature, wind and rain entities now
  become *unavailable* instead of showing a bogus value. (issue #17)
- **Wind speed was reported at twice the real value.** The broadcast counts
  in 0.5 m/s steps, matching what WMS Studio displays. (issue #17)
- **Weather station temperature was 5 °C too low.** The value is sent in
  0.5 °C steps starting at −40 °C, not −35 °C. Existing temperature entities
  keep their history and jump up by 5 °C with this version. (PR #32)
- **Weather station brightness is no longer a made-up lux value.** The
  broadcast carries separate brightness channels and a dusk value; the old
  "Brightness (lx)" combined two of them. *Brightness* is now the first
  brightness channel (0–100) and *Dusk* is a new sensor (0–500), both without
  a unit because the device does not define one. The old lux entity is removed
  automatically; automations that used it need the new entity. All other
  weather-station entities keep their IDs. Rain now reads the precipitation
  value (anything above 0 is rain). (PR #32, issue #17)
- **No more `via_device` deprecation warning.** Every entity linked its device
  to a hub device that this integration never registers, which Home Assistant
  2026.8+ reports as a deprecated `via_device` call (removal in 2027.8). The
  dangling link has been dropped; devices are unaffected. (issue #14)
- **Hassfest validation passes again.** `pyserial` is bundled with Home
  Assistant itself and recent Hassfest rules reject it in a custom
  integration's manifest. The explicit requirement has been removed; the
  integration keeps using the pyserial shipped with Home Assistant.
- **Slat-roof (Lamellendach) tilt now uses the motor's real angle range.**
  The integration assumed every motor's slat angle spans a fixed ±75°. Slat
  roofs (product types 27/28/29) actually span -45°..+90° - confirmed
  against WMS Studio Pro and against hardware logs in issue #7 - so their
  tilt position was read and commanded incorrectly (e.g. "fully open"
  landing short of the real end stop). The range is now read from the motor
  (Block 38) and used for both directions; it falls back to the previous
  ±75° when unread or implausible.
- **Slat-roof tilt no longer requires a known cover position.** These motors
  have no position axis at all, so tilt commands were permanently blocked
  waiting for a position that would never arrive. Tilt now works
  independently of position; the motor frame's position byte is left
  untouched instead of naming a value these actuators reject.
- **Slat-roof motors get a longer command retry window, and a new target
  replaces a pending one.** These motors go back to sleep quickly, so the
  ~2 s retry budget of a move command often ran out before they woke up and
  control went unresponsive for minutes. The budget is now ~5 s for slat
  roofs. For every cover, a new position/tilt command now replaces a move
  command for the same cover that is still waiting in the queue instead of
  stacking up contradictory targets. (issue #7)
- **Device discovery can now start from an idle command queue.** Starting a
  network scan enqueued its three scan requests but did not wake the USB-stick
  queue processor. If no other WMS command followed, Home Assistant waited for
  the scan timeout and reported no devices even though they were reachable.
- **Cover setup is no longer blocked by optional motor diagnostics.** Reading
  firmware parameters requires several serial requests per motor. These reads
  now continue in the background after the covers are available, avoiding long
  startup delays when a receiver is slow or temporarily unreachable.
- **Block 81 (firmware/device-type) read used the wrong address.** The
  "Softwareversion" and "Gerätetyp" diagnostic sensors read raw placeholder
  bytes instead of the actual values. The correct address and byte offsets
  were verified against WMS Studio Pro's own read of this block.
- **The connection to the stick now comes back on its own, however long it
  was gone.** After a dropped link the integration gave up after five
  attempts within a few seconds, so a restarted ser2net gateway or a
  re-plugged stick needed a reload of the integration. It now keeps retrying,
  with the pause growing to one minute, and logs an error once if the stick
  stays away. After reconnecting it sets the stick up again (key, channel,
  network) before resuming the waiting commands, since a re-plugged stick has
  forgotten that. For `socket://` ports TCP keepalive is switched on, so a
  gateway that drops off the network without closing the connection is
  noticed after about a minute instead of never. (issue #25)
- **Parameter reads no longer time out while they wait in the queue.** A read
  of a receiver's product info, motor parameters or firmware data waited for
  its answer from the moment it was queued. At startup it queues behind a
  position poll for every device, so on a larger installation it could time
  out before it was even sent, and the answer that followed was dropped. The
  receiver then stayed without a product type. The answer window now starts
  when the frame is sent; a read that never gets its turn gives up after 30 s
  and is taken out of the queue. (issue #35)
- **The "WMS Position" sensor shows "unknown" when the receiver does.** When a
  receiver answers with an unknown position (e.g. after taking over new run
  times), the sensor kept showing the last known value while the cover entity
  showed "unknown". It now shows "unknown" too. (issue #34)

### Known issues
- **Slat roofs (Lamellendach).** The integrated lighting of a slat roof may
  still not be found by "Add a device by serial number", and a slat-roof motor
  may stop answering position polls after closing. Both are open in issues #8
  and #7; feedback from slat-roof owners is welcome there.
- **Position "unknown" after changing run times.** When the receiver takes
  over new run times it drops its position reference right away, without
  moving. The cover shows "unknown" until the next full open or close, after
  which positions are valid again. This is the receiver's own behaviour.
  (issue #34)
- **Receivers with weak reception.** If a receiver stops answering in the
  middle of a travel, the cover is no longer shown as opening or closing after
  20 seconds and keeps the last position it reported (e.g. "open 32 %") until
  the receiver answers again. The `responding` attribute shows when this
  happens; *Measure connection quality* helps to find receivers that are out
  of range.

## [1.8.0] - 2026-08-26

### Added
- **Valance control.** A motor's valance is now a `cover` entity of its own
  (*Valance 1* / *Valance 2*) on the same device, with open, close, stop and
  set-position, alongside the read-only sensors added in 1.6.x. The valance
  travels in the two settings bytes that the manual command frame already
  reserved and that this integration previously sent as a fixed `FFFF`; they
  use the same encoding as a position (percent × 2), with `0xFF` meaning
  "leave this channel alone". Verified against a Warema awning with a valance
  (device type 25). (Resolves the remaining part of #4.)

  A valance entity appears only for a channel that has actually reported a
  position, so hardware without a valance is untouched — no new entities, and
  every command frame it receives is byte-for-byte what it received before.

  The valance and the cover move independently: a valance command carries the
  position the cover is already at, and a cover command leaves the valance
  masked. Verified on hardware that the motor handles the awkward cases
  itself - it raises a lowered valance before travelling and lowers it again
  at the destination rather than dragging it, and it accepts a lowered valance
  at any cover position, including retracted.

## [1.7.0] - 2026-07-26

### Added
- **Light entities for WMS dimming actuators.** Dimmers (device types 26, 28
  and 31) are now discovered and exposed as dimmable lights with brightness
  (0–100 %) and on/off. A WMS light is always a stand-alone actuator with its
  own serial number — it is never a sub-channel of a motor — and it answers
  the same scan as any other device; the integration simply filtered it out
  and had no light platform. Brightness only: the protocol carries no colour
  information. Existing configurations are unchanged — run *Configure → Add
  new devices* to pick up dimmers. (Fixes #8; resolves the LED part of #4.)
- **Product type diagnostic sensor.** Every device now shows the product type
  it reports (e.g. `28 SlatRoofL70`) under *Diagnostics*, with the raw
  device/product type fields as attributes. This is the field that decides how
  a device is driven, and the one to quote in a support request. Startup also
  logs one identifying line per device at INFO, and the position poll logs the
  raw state bytes at DEBUG.

### Fixed
- **Firmware parameter editor guarded against differing block-38 layouts.**
  The block-38 addresses the editor reads and writes are correct for the
  actuators driving blinds, shutters and awnings, but slat roofs and dimmers
  lay that block out differently — a write would have silently changed
  unrelated parameters (on a slat roof, run times would land on the louvre
  angle limits). Reading and writing motor parameters is now refused for
  those products, and they no longer appear in the editor's device picker.

### Note on slat roofs (issue #7)
This release does **not** yet fix stepwise slat-roof control. It ships the
diagnostics needed to finish that fix: the *Product type* sensor identifies
which slat-roof variant a system reports, and the debug log now shows the raw
angle values at the physical end positions. If you own a slat roof, please
report those values on issue #7 — the tilt fix lands in the next release.

## [1.6.1] - 2026-07-18

### Fixed
- **Valance position sensors never updated in Home Assistant.** The read-only
  valance sensors added in 1.6.0 always stayed *Unknown*: the WMS position frame
  decodes `valance_1`/`valance_2` correctly, but the stick dropped them when
  building the `wms-vb-blind-position-update` payload, so the coordinator only
  ever saw `None`. The values are now carried on `BlindPosition` and forwarded
  in the payload. In addition, valance readings are now part of the position
  equality check, so moving a valance while the awning stays put actually emits
  an update instead of being suppressed as "no change". (Fixes #4.)

### Added
- **Per-device position inversion (awning mode).** A new *Per-device settings →
  Position direction* option in the options flow lets you mirror a cover's
  open/closed direction in Home Assistant. Awnings (Markisen) report their
  retracted/home position as WMS position 0, which maps to HA "open"; enabling
  inversion makes the retracted position read as "closed" and extending
  (shading) read as "open", with open/close/set-position commands matching.
  This is a Home-Assistant-side display setting only and does not touch the
  motor — the physical alternative remains the *motor rotation direction*
  firmware parameter. Default is off, so existing setups are unchanged.
  (Fixes #5.)
- **Read-only valance position sensors.** Valance position readings are now
  exposed as diagnostic sensors (Valance 1 / Valance 2, 0–100 %). These
  are read-only snapshots of the current valance tilt/position from the WMS
  protocol. Full valance control (set position) is not yet supported pending
  protocol reverse-engineering. (Partial support for #4.)

## [1.5.0] - 2026-06-09

### Added
- **Lamellendach (slat-roof) support.** Warema slat-roof systems
  (SlatRoofL60 / SlatRoofL70 / SlatRoofL70Tilting) are now discovered and
  controllable. These products use a dedicated radio motor type
  (`RADIO_MOTOR_L60_L70`, device type `2A`) that was previously filtered out of
  the device-discovery wizard, so the roof never appeared as a selectable device
  even though it answered the network scan. Device type `2A` is now recognised:
  - added to `BLIND_DEVICE_TYPES` so the slat-roof motor shows up in the scan
  - mapped to the `awning` HA cover device class with slat-tilt enabled
  - product types `27`/`28`/`29` added to the product-name and tilt tables

## [1.4.0] - 2026-05-29

### Added
- **Full motor-parameter configuration.** The *Configure motor firmware
  parameters* options flow now exposes all 17 writable block-38 parameters
  instead of the original 5:
  - *Komfortfunktionen* (`comfort_auto_enabled`) — enable/disable the sensor
    automatics (sun, wind) on the handheld remote
  - *Position/Winkel bei Status Abwesend* (`absent_position`, `absent_angle`)
    — position and slat angle applied when the "Away" status is active
  - *Laufzeit Hoch/Tief* (`run_time_up`, `run_time_down`) — seconds for a
    full travel stroke, used for accurate position tracking
  - *Kalibrierung Hoch/Tief* (`calibration_up`, `calibration_down`) — extra
    run time after hitting the end stop for precise referencing
  - *Wendezeit* (`tilting_time`) — seconds for a full 180° slat rotation
  - *Minimaler/Maximaler Lamellenwinkel* (`min_angle`, `max_angle`) — slat
    travel limits in degrees (−127 … +127)
  - *Wendeschritte pro Wendung* (`tilting_steps`) — intermediate steps per
    full slat rotation (finer = smoother)
  - *Motordrehrichtung umkehren* (`motor_rotation`) — reverses motor direction
    if the blind moves the wrong way
  Each field is pre-filled with the value currently stored in the motor. Only
  changed fields are written; unchanged fields are never touched.
- **Firmware/hardware diagnostic sensors.** Two read-only diagnostic entities
  are now created for each configured blind:
  - *Softwareversion* — firmware version string read from block 81
  - *Gerätetyp* — hardware device-type name read from block 81
  Both are marked `entity_category: diagnostic` and appear in the device's
  diagnostic card in the HA UI.
- **German translations for all options-flow strings.** The
  `translations/de.json` file now contains full German labels and one-sentence
  field descriptions for all 17 firmware parameters, matching the ZHA style
  (clean label + concise description below the input).
- **Copy parameters from another blind.** The device picker now has an optional
  *Load values from* dropdown. Choose another configured blind as the source and
  the form opens pre-filled with that blind's values, ready to write to the
  selected device; leave it on *current values of the device* to edit the device's
  own settings. Handy for replicating a tuned setup across identical blinds.

### Changed
- **Redesigned the motor-parameter form for clarity.** Numeric fields are now
  **input boxes instead of sliders** (with %/s/° units shown), the 17 fields are
  organised into **collapsible sections** (Manual operation, Comfort, Away
  status, Run times & calibration, Slats, Other), and the redundant current-value
  table above the form was removed since every field is pre-filled with its
  current value.
- **Parameters are read up front with a loading indicator.** Selecting the device
  (and optional copy source) leads through a short progress step that reads the
  values over the radio network before the form opens. The form's *Submit* now
  only writes — the previous two-step "submit to load, submit again to write" copy
  flow is gone. The form title shows which device is being edited.
- **Minimum Home Assistant version raised to 2024.6.0** (`hacs.json`), required
  for the collapsible form sections.

## [1.3.1] - 2026-05-29

### Fixed
- **Motor-parameter writes no longer risk corrupting unrelated settings.**
  Writing firmware parameters (manual/comfort position & slat angle, dwell time,
  absent flag) previously staged a full 496-byte snapshot of block 38 into a
  staging buffer and committed it atomically ("transfer block"). On some
  firmware a partial commit could silently overwrite *unrelated* bytes — most
  critically `motorRotation` (block 38, addr 475), which inverts a blind's
  up/down direction. Because verification only re-checked the bytes that were
  intended to change, this corruption went undetected.

  Writes are now **targeted single-byte writes** to the exact block-38 address
  for each changed field. Only the requested bytes are ever touched, so a failed
  or interrupted write can no longer scramble other parameters. Each write is
  retried, no-op writes are skipped, and every written byte is read back and
  verified before the operation reports success.

## [1.3.0] - 2026-05-28

### Added
- **Weather station sensors.** WMS weather stations (device type `06`) broadcast
  their readings periodically over the radio network. The integration now
  decodes those broadcasts and exposes them as Home Assistant entities:
  - Temperature (`°C`, device class `temperature`)
  - Wind speed (`m/s`, device class `wind_speed`)
  - Brightness (`lx`, device class `illuminance`)
  - Rain (binary sensor, device class `moisture`)

  Weather stations are not part of the device-selection wizard because they
  transmit unsolicited; their entities are created **automatically** the first
  time a broadcast is received (typically within a few minutes of startup), each
  grouped under its own "Weather station &lt;SNR&gt;" device.
- **Identify button.** Every cover now has an *Identify* button
  (`ButtonDeviceClass.IDENTIFY`) that sends a wave/beckon request, making the
  blind briefly move so you can tell which physical device an entity controls.
- Entity names are now provided through Home Assistant translation keys, with
  **German translations** (`translations/de.json`) for the new weather and
  identify entities (Temperatur, Windgeschwindigkeit, Helligkeit, Regen,
  Identifizieren).

### Notes
- The brightness value is decoded empirically from the weather broadcast and is
  exposed in lux; the exact magnitude may need calibration against your station.

## [1.2.0] - 2026-05-28

### Added
- Automatic product detection: on first connect, the integration reads the
  motor's `productType` from Block 37 (productParameters) and remembers it in
  the config entry. The cover entity then exposes the right HA
  `CoverDeviceClass` (`awning`, `blind`, `shutter`, `shade`, `window`) and
  enables slat tilt only for products that actually have slats
  (ExternalVenetianBlind, InternalVenetianBlind, VerticalLouvreBlind), based on
  the motor's own `isWithBlinds` flag.
- The known WMS product-type variants are mapped (the Awning family,
  Markisolette, Pergola, Roller Shutter, Pleated Blind, Window, Sun Sail, …).
  Unknown IDs fall back to `CoverDeviceClass.BLIND`.
- The device picker in the setup wizard and the rescan flow now show the
  product name (e.g. "PergolaAwning") instead of the generic actuator hardware
  name ("Plug receiver"), so users pick the right device by what's actually
  installed on their facade.
- New helper `WmsStick.read_product_info()` (single MB8 read on Block 37) and
  the `pywarema.protocol.PRODUCT_TYPE_NAMES` table covering the WMS
  product-type IDs.

### Changed
- The previous hard-coded "tilt only for actuator types 20/2E" rule from 1.0.2
  is now only a *fallback* used when Block 37 cannot be read (e.g. motor
  asleep at setup time). The authoritative source is the motor's own
  `isWithBlinds` flag, so a Raffstore on a plug receiver now correctly gets
  tilt controls.
- The HA device-info `model` field shows `ProductName (Hardware)` (e.g.
  "ExternalVenetianBlind (Actuator UP)") instead of only the hardware name.

## [1.1.0] - 2026-05-26

### Added
- Read and write the persistent motor firmware parameters that WMS Studio Pro
  configures: *Position bei manueller Bedienung*, *Winkel bei manueller
  Bedienung*, *Haltezeit*, *Komfortposition* and *Status Abwesend*. These live
  in Block 38 on the motor and also apply when the handheld remote operates it.
- Options-Flow menu entry **Configure motor firmware parameters** with a device
  picker (friendly names from the device registry) and a form pre-filled with
  the current values read from the motor. Empty fields leave the corresponding
  parameter unchanged.
- New `MotorParameters` dataclass and `read_motor_parameters()` /
  `write_motor_parameters()` methods on `WmsStick`. The write path drives the
  full 2-phase transfer-block protocol (8 data chunks to Block 8 → header,
  trailers → commit at addr `0x01F7` → verify read-back).
- Generic MB8 block read/write (`mb8_read`/`mb8_write`, opcodes
  `0x8010`/`0x8020`) for arbitrary block/addr access on top of the existing
  hard-coded position/clock/auto request types.
- Block-38 parameter addresses for the Plug Receiver v3, used to map each
  user-visible parameter to its `(block, addr)` pair.

### Fixed
- Race condition in `WmsStick._process_queue`: a fast device response could
  clear `_current_msg` before `_send_frame` returned, raising `AttributeError`
  on `.timeout`. The current message is now captured into a local before send.

### Verified
- Round-trip tested against real hardware on two Zwischenstecker devices.

## [1.0.3] - 2026-05-23

### Fixed
- Declared the `usb` integration as a dependency so USB auto-discovery of the
  WMS stick works reliably and the manifest passes Home Assistant's hassfest
  validation.
- Removed an invalid `homeassistant` key from `manifest.json` (the minimum HA
  version belongs in `hacs.json`) and reordered the manifest keys to the
  hassfest convention.

### Added
- Bundled brand icons (`icon.png`, `dark_icon.png`, plus `@2x` hDPI variants) in
  `custom_components/warema_wms/brand/`. From Home Assistant 2026.3 these are
  served through the local Brands Proxy API, so the integration shows its own
  icon in the UI without a separate brands-repository submission.
- Continuous integration: HACS Action and hassfest validation now run on every
  push, plus a daily scheduled check.

## [1.0.2] - 2026-05-22

### Fixed
- Sensors and the moving binary_sensor now appear on first setup, not only after a
  later rescan. If no device is explicitly ticked in the setup wizard, all discovered
  blinds are added, so `CONF_DEVICES` is always populated and every platform creates
  its entities consistently.

### Changed
- Tilt controls are now only exposed for actuator types 20 (Actuator UP) and 2E
  (Actuator 230V UP), which drive slatted blinds (Raffstoren). Awnings and roller
  shutters on plug receivers (21) or radio motors (25) no longer show a meaningless
  tilt control.

## [1.0.1] - 2026-05-22

### Fixed
- Position polling no longer lets the serial queue grow without bound: background
  position queries (pos-update / watch-moving) now skip motors that already have a
  pending `blindGetPos` request (dedup guard).
- Reduced retry count for background position polls (new `POS_POLL_RETRY`), so an
  unreachable motor costs ~1 s instead of ~3 s per cycle and the 5 s poll cycle
  stays ahead of the backlog even with one or two flaky motors. Working blinds keep
  updating reliably. Explicit user commands (stop/move follow-ups) keep full retries.

## [1.0.0] - 2026-05-21

### Added
- Initial Home Assistant integration for Warema WMS venetian blinds control
- Config flow UI for easy setup with multiple discovery methods:
  - Manual configuration with IP/port
  - Wandsender auto-pairing
  - New network creation
- Cover entities with full blind control:
  - Open, close, stop, set position and tilt
  - Position and angle feedback
- Sensor entities for position and angle monitoring
- Binary sensor entities for motion detection (moving/stopped)
- USB auto-detection for FTDI FT232R (Warema WMS USB Stick)
- Support for 4 blind device types: Type 20, Type 21, Type 25, Type 2E
- Localized UI strings with English translation
- Brand assets (logos and icons) for Home Assistant UI

### Requirements
- Python 3.9+
- Home Assistant 2023.1.0+
- pyserial >= 3.5
- Warema WMS compatible hardware (venetian blinds/shades)
