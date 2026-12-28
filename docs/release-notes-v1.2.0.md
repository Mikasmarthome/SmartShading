# SmartShading v1.2.0

SmartShading 1.2.0 is a stable release and the last one with new features. From
here on the project is in maintenance mode: fixes for reproducible defects,
safety corrections and necessary Home Assistant compatibility updates.

This release summarizes everything that changed since **v1.1.0**, including the
v1.1.x releases and the v1.2.0 beta and release candidate versions, so it can be
read on its own.

## Before you upgrade

- **Requires Home Assistant 2026.8.0 or newer.** (Earlier releases: 2024.6.)
- **Take a full Home Assistant backup first.**
- **Check the hardware type of every window before you enable Active Control.**
  Wind, storm and rain protection move a cover to the position that is
  protective for its configured type. An awning that is configured as another
  cover type is not retracted by wind protection and can be extended during a
  storm. SmartShading does not detect the hardware type and does not change an
  existing assignment.
- **The configurable wind protection below the storm threshold applies to awnings
  only.** Storm protection (a storm weather condition, or wind of 20 m/s and
  more) acts on every supported hardware type, each moved to its own protective
  position.
- **Wind from a weather entity is now compared in m/s.** A weather entity that
  reports km/h (the Home Assistant metric default) used to start wind and storm
  protection far too early. Protection now starts at the real thresholds, 14 m/s
  (about 50 km/h) for awnings by default and 20 m/s for storm. If you want awnings
  to retract earlier, lower the zone's awning wind threshold (3 to 14 m/s).
- **Going back is not validated.** Returning to v1.1.x after upgrading may need a
  restore of the backup. A Learning Store saved by 1.2.0 no longer contains the
  retired strategy sections.
- **No extended physical hardware validation.** The planned validation on real
  shading hardware was skipped by decision of the maintainer. The automated tests,
  including tests against a real Home Assistant core, are not tests on physical
  devices. Enable Active Control zone by zone and watch the first days.
- SmartShading is one protection layer. It cannot guarantee the physical safety of
  your hardware and must not be your only wind protection; keep the protections of
  the cover itself.

## What is new since v1.1.0

### Zones and upgrade
- Zone-only configuration: every zone holds its own settings and there is no
  system-wide entry, device or entity. At start, a zone that still takes Manual
  Override or presence settings from the old System entry gets the values it
  runs with written into its own configuration; a zone whose stored values cannot
  be verified is left as it was. Zone configuration and entity IDs are kept.
- The legacy System entry is removed automatically with the last zone (issue #5).
  Its export buttons and the debug-logging switch are gone; their content stays
  in the Home Assistant diagnostics download, and detailed logging follows the
  standard Home Assistant logger configuration.
- A damaged Manual Override setting can be repaired from the zone's options.

### Safety
- Rain, wind and storm protection also work without usable `sun.sun` data.
- Rain protection retracts awnings and raises screens; rain, wind and storm have
  the same safety priority and override a manual override (rain fixes of v1.1.12,
  issue #4). Exterior screens are raised, not lowered, in wind and storm.
- Wind is converted to m/s from every source (m/s, km/h, mph, knots, ft/s,
  Beaufort; a dedicated sensor also in/s, m/min and mm/s). The highest valid value
  of the wind sensor, the weather entity's wind speed and its gust decides, and an
  invalid or unsupported value counts as unknown, never as calm.
- Optional per-zone wind threshold for awnings (3 to 14 m/s, default 14).
- **When wind data is lost, an existing protection is held in most cases, not in
  all.** A wind protection is kept while the configured wind sensor delivers no
  usable value or while no source reports a wind speed. A storm protection is kept
  while the dedicated sensor is lost; when no source reports a wind speed, it is
  kept only if the weather condition is unavailable as well, so a storm protection
  that rests on the weather condition alone can end while the wind speed is
  unknown. A permanently unavailable dedicated sensor can keep a protection
  active.
- Repairs warnings, information only (they move nothing): *No wind source
  configured*, *Wind measurement unavailable* and *Wind sensor not usable*. When
  every source is lost, only zones that move awnings on wind protection show a
  warning; a zone with, for example, roller shutters only shows none, even if a
  storm protection is still held.
- A cover assigned several times with conflicting hardware types is quarantined:
  SmartShading sends it no safety commands and reports it in Repairs.

### Cover movement
- Movements run zone by zone, one package per zone. Intermediate positions move
  one cover at a time with a fixed pause after the end of travel is detected;
  fully open or closed commands start at least 2 s apart. Every cover is judged by
  its own state, and a timeout is never treated as success.
- Safety is served first and ends running waits and pauses of normal movements.
- A safety command for one cover no longer holds back the other covers of the
  zone: safety is sent first, the unaffected covers follow in the same evaluation,
  and a cover with a safety target never receives a conflicting normal command.

### Manual override, schedule and presence
- The release of a manual override is configurable: after a duration, at a fixed
  time, at the next schedule transition, at the next matching comfort or
  protection decision, or only when you clear it. A manual stop of one cover of a
  group is recognised more reliably and kept across a restart.
- A scheduled morning time ends a night that is only held by the sun elevation, so
  dark mornings no longer delay the opening. An unreadable presence state no longer
  delays the scheduled morning, and a confirmed absence is kept across a reload or
  restart until presence is read definitively. Absence starts when its delay has
  elapsed and is released on the first evaluation after everyone is home.
- Comfort shading (solar, heat, glare) holds its position for 60 minutes against
  rapid switching, with stronger hysteresis for strong glare. The glare minimum is
  fixed at 100 W/m² and is no longer a setting.

### Learning, diagnostics and settings
- One composite outcome score and one confidence authority; the position and
  confidence of covers without reliable position feedback are kept across restarts.
  A Learning Store written by v1.1.x is restored with its learned data.
- One authenticated diagnostics download with Support and Research sections under a
  shared 2 MB budget, built without blocking Home Assistant. It names the selected
  zone, lists the latest decision of every window, reports the installed version
  and wind and lifecycle state, and keeps identifiers pseudonymized.
- Clearer weather, wind and Manual Override settings. Texts are available in all
  supported languages; the translations of the new texts have not been reviewed by
  native speakers.

### Removed entities and settings
- The System entry, its device and its entities: the *Create Support Export* and
  *Create Research Export* buttons and the *Debug logging* switch. Their content is
  part of the Home Assistant diagnostics download; automations or dashboards that
  use these entities need to be adjusted.
- The cover pacing options (the stored values are ignored) and the glare minimum
  setting (fixed at 100 W/m²; an old value no longer takes effect).
- The unused strategy-adoption subsystem. Old public export files in
  `/config/www` are cleaned up at every start.

## Known limitations

- Wind-loss behavior is described above; a protection does not always last while
  wind data is missing.
- A scheduled morning ends the sun-elevation night only until noon; where the sun
  never rises above the configured night elevation, the night restarts at noon.
- After a confirmed absence, permanently unknown presence keeps the absence hold
  until presence is read definitively.
- Covers without reliable position feedback (for example radio-controlled covers)
  work with estimated positions, and radio delivery is not guaranteed.
- A dismissed wind warning stays dismissed after a restart.

## Installation

1. Take a full Home Assistant backup.
2. In HACS, open SmartShading and choose **Update** (or **Download** for a new
   installation).
3. Restart Home Assistant.

Manual installation: copy `custom_components/smartshading` from the `v1.2.0`
source archive into your configuration and restart.

## Validation

- 6220 tests passed (6 skipped) in the complete stub suite, with deprecation
  warnings treated as errors.
- 878 tests against a real Home Assistant core passed, on Home Assistant 2026.8.1.
  Compatibility with newer Home Assistant releases such as 2026.12 is not fully
  validated.
- hassfest and HACS validation passed.
- No extended validation on physical hardware (see above).

## Issue #5 (could not uninstall)

The fix for the legacy System entry is included and covered by automated tests
against a real Home Assistant core. The reporter confirmed that uninstalling
through the Marketplace worked; the removal of the System entry with the last zone
has not been confirmed on a physical installation.

## Feedback and history

Please open a [GitHub issue](https://github.com/Mikasmarthome/SmartShading/issues)
with the steps to reproduce, your Home Assistant version, the cover type, a
**Diagnostics** download of the affected zone and the relevant log lines.

The [CHANGELOG](https://github.com/Mikasmarthome/SmartShading/blob/v1.2.0/CHANGELOG.md)
keeps the detailed notes of every earlier release, including the v1.1.x releases
and the v1.2.0 pre-releases.
