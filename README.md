<p align="center">
  <img src="https://raw.githubusercontent.com/Mikasmarthome/SmartShading/main/brand/logo.png" alt="SmartShading" width="256"/>
</p>

<h1 align="center">SmartShading</h1>
<p align="center"><strong>Intelligent local shading control for Home Assistant</strong></p>

<p align="center">
  <a href="https://hacs.xyz"><img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg" alt="HACS Default"/></a>
  <a href="https://github.com/Mikasmarthome/SmartShading/releases/latest"><img src="https://img.shields.io/badge/stable-v1.2.1-brightgreen.svg" alt="Stable release"/></a>
  <img src="https://img.shields.io/badge/status-stable-brightgreen.svg" alt="Stable"/>
  <img src="https://img.shields.io/badge/HA-2026.8%2B-brightgreen.svg" alt="Home Assistant 2026.8+"/>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License"/></a>
</p>

---

> ⚠️ **Use at your own risk.** SmartShading is not affiliated with Home Assistant or Nabu Casa. It controls physical shading devices. Verify cover direction, hardware type, and safety sensors, and review the recommended positions in Learning Mode before enabling Active Control. SmartShading is one layer alongside your covers' own protections, not a replacement for them.

> ⚠️ **Check the hardware type of every window before you enable Active Control.** Wind, storm and rain
> protection move each cover to the position that is protective *for its configured hardware type*. An awning
> that is configured as another cover type (for example as a roller shutter or generic cover) is **not**
> retracted by wind protection, and during a storm it can be **extended** instead of retracted. SmartShading
> does not detect the hardware type and does not change an existing assignment for you.

---

SmartShading models your home as **zones** (comfort context) that contain **windows** (sun-exposure
surfaces), each with one or more **assigned cover entities** (the physical covers). For every window it
continuously evaluates the sun's position, the configured weather and solar inputs, comfort goals, and
safety conditions, then produces a recommended cover position — and, when you allow it, sends the command
to the cover. **Everything runs locally in Home Assistant; no cloud service is required.**

## Why SmartShading?

- **Per-window intelligence** — sun azimuth and elevation are evaluated per window, so surfaces with
  different orientations can be in different shading states at the same time.
- **Safe by default** — out of the box SmartShading observes and recommends, but never moves a cover until
  you explicitly enable Active Control for a zone.
- **Local and privacy-first** — all calculations run inside Home Assistant; no cloud, no account.
- **Learns gradually** — conservative, confidence-gated adaptation refines recommendations over time.

**Capabilities:** per-window sun-exposure evaluation · optional weather/solar inputs · heat, glare and
solar-gain comfort goals · night, morning, presence and absence handling · storm and wind safety ·
manual-override awareness · local learning and forecast trust · on-demand Support and Research exports.

---

## Supported shading devices

SmartShading supports common shading hardware types:

- Roller shutters
- Venetian blinds / blinds with tilt
- Exterior screens
- Awnings
- Generic covers

The actual capabilities (position control, tilt control, position feedback) depend on the specific Home
Assistant cover entity you assign. **SmartShading needs covers that can be set to a position**
(`cover.set_cover_position`). It works with covers that do not report a reliable position, but not with
covers that only support open and close: those receive no commands from it, **not even rain, wind and storm
protection**. They cannot be selected for a window; one that is already assigned stays in the configuration
and is named under Home Assistant's **Repairs** once it has reported this for about ten minutes in a zone
with Active Control. An unavailable cover is not judged.

**Tilt-only blinds get no protection.** A venetian blind that can be tilted but not set to a position still gets
its tilt commands for shading, but no rain, wind or storm protection: protection always needs a position. Such a
blind cannot be newly selected either; the exception applies to blinds that are already assigned.

## Core concepts

### System Entry and Zone Entries

SmartShading uses **one Zone Entry per zone**; it holds that zone's configuration and all of its zone and
window entities. There is no separate system-wide entry, device or entity any more. Installations created
by an earlier version may still show a legacy **System Entry**: it has no entities or options of its own,
and SmartShading removes it automatically as soon as every zone no longer depends on it. If a zone still
does, a Repairs notice names that zone and explains the safe fix (open the zone's options, then
**Manual Override** and **Presence**, and switch off **Use System default**).

### Zones, windows, and covers

A **zone** is the comfort context — typically a room. A **window** is a single sun-exposure surface with its
own orientation; sun exposure and learning are calculated per window, and windows are not separate devices.
Each window has one or more **assigned cover entities** — the physical covers driven for that window. Covers
only carry out what SmartShading decided for their window. All covers of one window get the same target;
different windows are decided independently, even when they face the same direction.

### Learning Mode

Learning Mode lets SmartShading observe, learn, and adapt its recommendations. It defaults to **on**.
Turning it off pauses observation, learning, and adaptation, but does **not** delete learned data — existing
data is reused when you turn it back on. Learning Mode never moves a cover by itself; automatic movement
is controlled separately by Active Control.

### Active Control

Active Control lets SmartShading send cover commands automatically for a zone. It defaults to **off** and
must be enabled explicitly per zone. While it is off, SmartShading still computes recommendations and
diagnostics but does not move any cover — this includes safety decisions (wind, storm, rain), which are then
shown as recommendations only and are not executed automatically. Enable it only when the covers in that zone
are safe to operate automatically.

### Behavior Modes

Each window has its own **Behavior Mode** (set under **Shading behavior** when editing the window), which
decides which situations may move that window's cover automatically. Safety conditions (wind, storm, rain)
and a recognized manual override always take priority, regardless of the selected mode.

| Behavior Mode | What it does |
|---|---|
| **Fully automatic** | Full control: safety, night/morning schedule, presence/absence, and the configured heat/glare/solar-gain/learning behavior all apply. |
| **Absence and schedule** | Presence/absence handling and the night/morning schedule stay active, but daytime heat/glare/solar-gain shading is not applied. |
| **Absence only** | Only presence/absence handling applies (the window closes for absence and releases when presence returns); the night/morning schedule and daytime comfort shading are not applied. |
| **Automation disabled** | No automatic shading decisions for this window; only safety conditions and manual-override recognition still apply. |

All position values reported for a window follow the same convention regardless of its Behavior Mode:
`0 = closed`, `100 = open` (see [Position and tilt semantics](#position-and-tilt-semantics)).

## Recommendations

For every window, SmartShading publishes a recommended cover position and the current shading state,
regardless of whether Active Control is enabled. With Active Control off, these let you review what
SmartShading would do; with it on, the same recommendation is what SmartShading attempts to apply, subject
to cover availability, safety, manual override, and timing safeguards.

## Position and tilt semantics

SmartShading follows the standard Home Assistant convention for all user-facing values:

- **Position:** `0 = closed`, `100 = open`
- **Tilt:** `0 = closed`, `100 = open`

Every position and target shown by SmartShading entities — including recommendations and target positions —
uses this convention.

## Safety behavior

Safety conditions take priority over normal automatic shading decisions:

- Safety decisions have the highest priority.
- The protective position depends on the configured cover hardware type, so it suits the kind of cover.
  **Wind protection below the storm threshold acts on awnings only**; **storm protection** (a storm weather
  condition or wind of 20 m/s and more) acts on every supported hardware type, each moved to its own
  protective position.
- Rain protection is on by default for awnings and exterior screens: when rain is detected an awning is
  retracted to Home Assistant position `0` and an exterior screen is raised to position `100`. Rain is
  evaluated as soon as the rain sensor changes (not only on the periodic cycle). Like wind and storm, rain
  protection overrides a manual override and is not delayed by the startup grace period or the minimum
  action interval; it never waits for normal movements, only for the one command that is being handed to
  Home Assistant at that moment and for safety commands that were queued before it.
- For storm an awning is retracted to position `0`, while exterior screens, roller shutters, venetian
  blinds and generic covers are raised to position `100`. Wind protection below the storm threshold retracts
  awnings to position `0`; other hardware types are not moved by it.
- The wind protection of awnings starts at 14 m/s by default. The Weather page of a zone can lower this to
  between 3 and 14 m/s; a cover assigned more than once uses the lowest value. Storm protection (20 m/s) and
  the other hardware types are not affected by this setting.
- A safety command for one cover does not hold back the normal control of the other covers of the zone: safety
  is sent first and the normal movements of the unaffected covers follow in the same evaluation. A cover that
  has a safety target is never sent a conflicting normal command.
- A cover that belongs to several windows or zones receives safety commands from one zone only. If the
  assigned hardware types conflict, the cover is quarantined: SmartShading sends it no safety commands and
  reports it in Repairs.
- An active safety condition remains latched for a release period rather than clearing the instant the
  triggering value drops.
- While a protection is active, its command is sent again with every evaluation, at least about every five
  minutes, even to a cover that already reports the protective position. This is intended: a command that got
  lost or a cover that was moved meanwhile is corrected this way. Some covers may click or send radio traffic
  each time.
- Wind is compared in m/s. A dedicated wind sensor may report m/s, km/h, mph, knots, ft/s, in/s, m/min,
  mm/s or Beaufort; a Home Assistant weather entity exposes its wind speed only in m/s, km/h, mph, knots,
  ft/s or Beaufort (a Beaufort value counts as the top of its range). Every source is converted
  automatically, and the highest valid value of the wind sensor, the weather entity's wind speed and its gust
  decides. A weather entity value without a supported unit, or any invalid number, is ignored and shown as
  unknown, never as calm; a wind sensor without a unit is read as m/s. If a configured wind sensor stops
  delivering a usable value, an active wind or storm latch is kept until it delivers again and the release
  period has passed. Weather entities that report km/h are now compared in m/s, so wind protection starts at
  the real threshold instead of earlier.
- If no configured wind source delivers a usable value for about ten minutes, a zone with Active Control that
  moves awnings on wind protection raises a notice under Home Assistant's **Repairs**. It closes by itself when
  a usable value returns. The notice is information only: it moves nothing and cannot guarantee the safety of
  the hardware.
- If such a zone has neither a wind sensor nor a weather entity configured at all, a separate notice appears at
  once and closes by itself when a source is configured.
- If a configured wind sensor delivers no usable value for about ten minutes while another source still does,
  Repairs says so, and also says when an active wind or storm protection state cannot end until that sensor
  delivers again.
- While wind data is missing, an active protection is kept in most cases, but not in all:
  - If a configured wind sensor delivers no usable value, an active wind or storm protection is kept until it
    delivers again.
  - If no source delivers a usable wind speed at all, an active wind protection is kept. An active storm
    protection is kept only if the weather condition is unavailable as well.
  - A storm protection that rests on the weather condition alone follows that condition: while the weather
    entity still reports its condition, the storm protection can end even though the wind speed is unknown.
- Rain, wind and storm protection do not depend on Home Assistant's `sun.sun` entity. If `sun.sun` is
  unknown or unavailable, safety still acts (the diagnostics then list `safety_active_without_sun`), while
  ordinary shading, schedule and comfort actions are paused. As soon as valid sun data returns,
  SmartShading starts a fresh evaluation immediately; nothing planned before the outage is replayed. A morning
  opening that came due during the outage follows then, unless something with priority applies.
- When a safety state clears, SmartShading does not automatically restore the previous position; it
  calculates a fresh normal decision for the current conditions.

Safety behavior depends on an appropriate cover hardware type and correct sensor values. SmartShading cannot
guarantee the physical safety of any specific hardware; treat it as one layer alongside the cover's own
protections, not a replacement for them.

## Manual Override

When you move a cover manually, SmartShading recognizes the manual override and holds back automatic
commands for that window so it does not fight your action. Safety conditions still take priority while an
override is held. When you get automatic control back is configurable — after a fixed duration, at a fixed
time, at the end of the day/night cycle, on the next automatic comfort or protection decision, on the next
automatic decision of any kind, or only when you clear it yourself.

To end an override immediately instead of waiting, call the `smartshading.clear_manual_override` service and
target the window's "Override active" entity (or a whole zone device/area to clear several at once).

**Known limitation:** if a cover first reports an outdated position after a restart or reload and corrects it
later, SmartShading cannot tell this from a movement by hand and may set a manual override. Automatic commands
for that window then pause until the override ends; safety protection keeps priority. The service above ends it
at once.

## Night and morning behavior

SmartShading can apply a night position during configured night hours and transition to daytime behavior in
the morning. Night and morning timing is configurable (fixed time, sun elevation, or both, with optional
weekday/weekend schedules), and the night behavior is independent of the normal daytime logic so it stays
predictable.

Options → Advanced → Advanced schedule holds the settings that are rarely needed:

- **Sun events** — sunrise, sunset, dawn or dusk can replace the configured night or morning time. Dawn and
  dusk mean civil twilight (sun at -6°).
- **Earliest and latest time** — limits for the configured time or sun event. They do not limit a night or
  morning that starts by sun elevation. Sun events and limits are only offered for a night or morning with a
  time.
- **Active months** — restricts the night and morning schedule to the selected months; no selection means
  every month. The last night of the active months still ends with its morning. Other shading and safety are
  not affected.

A scheduled morning time also ends a night that is only held by the sun elevation: from that time until noon
the elevation condition of the night trigger no longer applies, so the morning happens on schedule even while
the sun is still low. A configured night time that comes after the morning time and is itself due still applies.

Known limitation: with a sun-elevation night trigger (also in combination with a fixed time), that exemption
ends at 12:00. If the sun never rises above the configured night elevation during the day (for example in
polar regions, or with a night elevation set above the midday sun), the night starts again at noon instead of
in the evening. Locations and settings where the sun rises above the night elevation during the day are not
affected, nor is a night trigger that uses a fixed time only.

## Heat, glare, and solar behavior

SmartShading balances complementary comfort goals that can pull in opposite directions:

- **Heat protection** — may shade before a room is already hot when sun position, weather, and temperature
  signals indicate likely warming. This is intentionally preventive, not reactive.
- **Glare protection** — can reduce direct sun in rooms when the window is within the sun's sector.
- **Solar gain** — in cool conditions, may keep shading more open to allow passive warming through glass.

Heat protection takes priority when overheating is likely, and safety conditions always override comfort
goals. Each goal is optional and configured under Options → Comfort settings.

After a restart or reload, glare protection waits for the first value of a configured solar sensor, for at
most two minutes. Until then the window holds its position unless another rule applies, and a scheduled
morning opening waits as well when glare could apply to the window. The end of the wait is evaluated at once:
the window is then shaded, or the morning opening is carried out.

## Presence and absence

SmartShading can use optional presence input per zone. During absence it can apply a more conservative
position, and it returns to normal comfort behavior when presence is detected again. Presence is optional;
without it, SmartShading assumes someone is present.

A person whose state cannot be determined (unknown or unavailable) does not count as away. With "Anyone home"
an absence starts only when everybody is known to be away, so a tracker that is down permanently prevents it:
remove such a person from the zone's presence settings. An absence that is already confirmed continues while
trackers are down. With "Everyone home" this also applies while somebody else is home: if the tracker of the
person who is away drops out, the absence ends only when that person is known to be home, or when the person is
removed from the presence settings. If the person who cannot be read was last known to be home, the return of the
others ends the absence; the next departure then waits for the full absence delay again.

A presence state that cannot be determined (unknown or unavailable) does not hold back the scheduled morning
opening on its own; confirmed absence still applies. Once an absence has been confirmed, though, the morning
opening waits for the next definite presence state: an absence is not ended by trackers that drop out. This
also holds across a restart or reload, including one during the night. Only a definite "home" ends the wait
(with "Everyone home": of every person who was away), a definite "away" continues the absence; no timeout ends
it. The general daytime opening still waits until presence is known.

**Ending an absence that is stuck on a failed tracker:** waiting, a restart or a reload does not end it. Repair
the tracker so that the person is reported as home again, or remove this person under Options → Presence
settings. If other people remain selected, the absence continues until they are clearly reported as home; if
nobody remains, the zone works without presence and the absence ends.

## Learning Engine

SmartShading can learn from its own observations and from your manual adjustments, then adapt
recommendations over time:

- Learning is **local** to your Home Assistant instance; no cloud service is involved.
- Learning is **per window**, so each surface adapts to its own conditions.
- Manual adjustments and their outcomes inform future recommendations.
- Adaptation is gated by **confidence** and applied to **shading targets** conservatively and gradually.
- Learning data uses **bounded retention** and is pruned over time.
- Learning data is **not** deleted when Learning Mode is disabled.
- Changing a **shading position** of a zone or window resets what was learned for that position, so the value
  you enter is used. Learning then starts again from there; everything else is kept.

Learning refines recommendations over time. It does not promise perfect personalization, instant results, or
a guaranteed comfort outcome.

## Forecast learning

In addition to per-window learning, SmartShading maintains a local notion of how much to trust forecast
inputs, derived from observed outcomes. It is learned separately for forecasts made less than 2 hours, 2 to 6
hours and more than 6 hours ahead, and only once there are measured values to compare with. A trusted forecast
can move the shading thresholds by at most 30 W/m²; the newest forecast is used. Forecast trust also appears in
the diagnostics and the exports. The data is bounded and stored locally like the rest of the learning data.

## Entities

SmartShading creates entities per zone and per window. Internal calibration values are kept internal and are
not exposed.

### Zone entities

| Entity | Type | Description |
|--------|------|-------------|
| Zone Summary | Sensor | Compact, machine-readable overview of the zone (active / recommendation-only / disabled / override / safety) with aggregate counts. |
| Learning Progress | Sensor | 0–100% indicator of how much adaptation the zone's learning has reached so far. 0% means SmartShading is still collecting data; 100% means full confidence and adaptation strength — not a claim of perfect decisions. |
| Shading Result | Sensor | Zone-level quality rating for past shading decisions (excellent/good/acceptable/poor), based on resolved outcomes. Shows "unknown" until enough outcomes have been collected. |
| Learning Mode | Switch | Enables observation, learning, and adaptation for the zone. Default on. |
| Active Control | Switch | Enables automatic cover commands for the zone. Default off. |

### Window entities

| Entity | Type | Description |
|--------|------|-------------|
| Recommendation | Sensor | The recommended cover position for the window, with detailed execution context as attributes. |
| State | Sensor | The current shading state, with the human-readable reason and supporting details as attributes. |
| Exposure | Sensor | Effective solar exposure for the window, with the geometry breakdown as attributes. |
| Cover position | Sensor | Best-known cover position (reported or estimated) with capability details. |
| Solar sector | Binary sensor | Whether the window is currently within the sun's sector (geometry only). |
| Override active | Binary sensor | Whether a manual override is currently holding the window's cover. |

## Diagnostics and exports

SmartShading's Support and Research data is part of the standard Home Assistant Diagnostics download —
open **Settings → Devices & Services → SmartShading**, open the menu (⋮) of a zone entry and choose
**Download diagnostics**. The download is authenticated by Home Assistant itself, like any other
integration's diagnostics — SmartShading never uploads it anywhere. (Older versions had export buttons on a
System device; they are gone.)

The diagnostics download contains two sections, the Support and the Research export. Both cover only the
zone whose entry you downloaded; for a problem that affects several zones, download the diagnostics of each
of them. The Support section lists the latest decision of every window of the zone
(`current_window_decisions`):

- **Support** — a focused snapshot intended to help with troubleshooting. Reflects recent activity. For
  each window it also shows the wind reading with its thresholds and active holds, the hold time after the
  last movement, and whether several windows use the same cover.
- **Research** — a more detailed, anonymized technical view of learning and decision relationships,
  intended for you to review before sharing.

**Logging** — the former *Debug logging* switch was removed. SmartShading now follows the standard Home
Assistant logger configuration. To see its detailed diagnostic log lines while investigating an issue, add
this to `configuration.yaml` (or call the `logger.set_level` action) and remove it again afterwards:

```yaml
logger:
  logs:
    custom_components.smartshading: debug
```

Nothing in SmartShading changes your logger settings; a level you configured yourself stays as you set it.

Both sections, and the outer diagnostics block, include the **installed integration version** and a **history-metadata** block so the time span
and coverage are explicit:

- oldest and newest record timestamps,
- total available and exported record counts,
- whether the data was truncated and the cap reason,
- the store scope the export was read from.

The two sections read different sources, which is reflected in the store scope:

- **Support** is a **runtime-recent** diagnostic snapshot. It reflects recent activity since the last
  start and **resets on restart or reload** — so shortly after a restart it only shows recent data.
- **Research** uses the **persistent learning history**, so it reflects what has accumulated over time.

No-dispatch outcomes are reported with registered reason codes, including `same_position`,
`no_target_position`, `recommendation_only`, `guard_action_interval`, `manual_override`,
`comfort_position_hold`, and `fallback_release_pending`, so a "no command this cycle" result
is always explained rather than appearing as an unknown code.

SmartShading keeps a persistent, bounded learning decision history. Retention is age-based up to 365 days and
is additionally bounded by per-window caps, so the history is designed to support seasonal learning that
grows with real runtime. The Support and Research data of one download share a size limit that depends on
the number of active zones (2 MB with one zone, about 1 MB with two, about 300 KB with eight or more), newest
records first. Because these caps apply, the export history metadata shows whether
records were truncated or capped rather than implying that a full 365 days is always exported in full.

## Privacy

- SmartShading runs locally in Home Assistant.
- No SmartShading cloud account is required.
- SmartShading does not automatically upload the diagnostics download or any other data.
- Support and Research data are part of the standard, authenticated Home Assistant Diagnostics download —
  available only when you request it (Settings → Devices & Services → SmartShading → a zone entry's menu →
  Download diagnostics).
- The Research section contains anonymized technical learning data.
- Review the diagnostics download before sharing it, so you can confirm it contains only what you intend
  to share.

The diagnostics download is designed to avoid raw private data, but it can't be guaranteed to be completely
anonymous — please review before sharing.

## Installation

**Requirements:** Home Assistant 2026.8.0 or newer.

### Releases

SmartShading 1.2.1 is a stable maintenance release. HACS installs the latest **stable** release by default. Active
feature development ended with 1.2.0: from here on the project is maintained, which means fixes for
reproducible defects, safety corrections and necessary Home Assistant compatibility updates. Should a
pre-release ever be published, HACS only offers it when you choose its version explicitly (HACS's
"Redownload" → select a specific, tagged version).

**Hardware validation:** 1.2.1 is covered by automated tests, including tests against a real Home Assistant
core. It was not validated on physical shading hardware; the extended validation planned for 1.2.0
was **skipped by decision of the maintainer**. Automated tests do not replace it. Start with Active Control
off, check the hardware type of every window and verify one zone first (see *Recommended first setup*).

### HACS

1. In HACS, search for **SmartShading** and install it (it is part of the default HACS store — no custom
   repository needed).
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services**.
4. Add the **SmartShading** integration.

### Manual installation

1. Copy `custom_components/smartshading` into your Home Assistant `custom_components` directory.
2. Restart Home Assistant.
3. Add the **SmartShading** integration under **Settings → Devices & Services**.

## Initial setup

1. Add your first **Zone**.
2. Add one or more **Windows** and their **Covers** to the zone.
3. Optionally configure weather, solar, presence, and comfort inputs.
4. Keep **Learning Mode** enabled so SmartShading produces recommendations and can adapt.
5. Enable **Active Control** only when you want SmartShading to move covers automatically.

Every controllable shading element belongs to a zone, and there is one Zone Entry per zone. A minimal setup
needs only your covers, the window configuration, and Home Assistant's own sun and location data. Optional
sensors (weather, solar radiation, indoor temperature, presence) improve decisions but are not required.

### After setup: advanced zone settings

The initial setup covers the basic zone configuration. After creating a zone, open the zone's settings via
the gear icon to adjust schedule, night behavior, and other advanced options — see [Configuration](#configuration)
below for the full list.

## Configuration

SmartShading is configured through the Home Assistant UI (config flow). After the initial setup you can
adjust most runtime settings through the integration's options (three-dot menu → Configure):

| What you can change | Where |
|---|---|
| Weather entity and solar sensor inputs | Options → Weather and solar inputs |
| Night and morning trigger settings | Options → Schedule settings |
| Sun events, earliest/latest times, active months | Options → Advanced → Advanced schedule |
| Presence entities and absence delay | Options → Presence settings |
| Heat protection, glare protection and solar gain on or off; indoor temperature sensors | Options → Comfort settings |
| Shade-position defaults | Options → Shading behavior |
| Learning Mode per zone | Zone switch entity |
| Active Control per zone | Zone switch entity |

Windows and their assigned cover entities can be added, edited, or removed through the options flow of the
relevant zone. Some structural changes are made by adding another SmartShading entry, and a few may require
removing and re-adding the zone's entry. Removing a window also removes its entities and learned positions.

Editing a window is organized into four focused pages, reached from a menu after you pick the window:

- **Basics & cover** — name, floor level, orientation, and the assigned cover entities and hardware type.
- **Shading behavior** — behavior mode, absence and night position, and the light/normal/strong shade
  positions.
- **Solar sector & obstruction zones** — the optional manual sun sector and up to three obstruction zones. Each
  zone needs a start and an end angle; to remove a zone, switch it off and clear all of its fields.
- **Window contact & night ventilation** — contact sensors, night-open blocking, and ventilation behavior.

Each page saves only its own settings and keeps the others untouched. A window can use **multiple contact
sensors**; the night/ventilation logic then reacts to the aggregated contact state (open if any selected
sensor is open). Existing single-contact configurations remain compatible.

### How covers are moved

Cover movement follows one fixed rule; there are no pacing modes to choose from.

- **Zone by zone** — the normal movements of all zones form one sequence for the whole installation. The
  movements one zone currently needs (all its windows and covers, in a fixed order) run as one uninterrupted
  package before the next zone's package starts; zones take their turn in the order in which they became
  ready. A zone has at most one package waiting: if its evaluation changes while it waits, the waiting
  package is replaced by the newer one — targets of the old one are never carried out — and the zone keeps
  its place in the line. A package that is replaced while it is running ends there, and the zone's fresh
  evaluation queues up behind those already waiting.
- **Partial positions (1–99 %)** — exactly one cover moves at a time, in a fixed order, also from the last
  cover of one zone to the first cover of the next. The next cover starts only after the end of the previous
  one's travel has been detected (from the cover's own feedback, or from an estimated travel time for
  covers without feedback), followed by a fixed 2-second settle pause. The pause is applied once, not twice,
  where one group or zone hands over to the next. If a cover does not finish within the time limit, the
  remaining covers of that group are not started — a timeout is never treated as success — and other zones
  keep working.
- **Fully open / fully closed (0 / 100 %)** — covers are started at least 2 seconds apart without waiting for
  the end of travel, also from one group or zone to the next. SmartShading does not wait for these covers to
  arrive and does not claim that they travel one after another.
- **Mixed targets** — the command that was actually sent last decides when the next one may start: after a
  partial position the end of its travel plus the 2-second pause, after a 0 / 100 % command 2 seconds after
  its start.
- **Each cover on its own** — a cover is judged by its own state, not by the first cover of its window. One
  that is already at its target, already travelling there, unavailable or not controlled by this zone is
  skipped individually and causes no waiting time.
- **Failed commands** — if the cover's integration reports an error, at once or later, the command is shown as
  failed and sent again with the next evaluation that still wants it. SmartShading does not wait for the result;
  a call that never returns counts as sent. If the cover drives all the same after such an error, that is not
  read as moved by hand, and neither is a stop on that way.
- **Safety first** — storm, wind and rain protection never wait for a package; their commands are only kept at
  least 2 seconds apart, and an unavailable cover does not hold back the others. A cover without a
  known state still gets them, and the first ones go ahead of repeated ones. Safety
  commands are served before normal movements that are still waiting, across all zones, and they end running
  waits and settle pauses of normal movements. Nothing of the interrupted movements is replayed: the affected zones evaluate afresh
  afterwards. SmartShading does not send stop commands to movements that were already running.

Limits: for covers without position feedback (for example radio-controlled blinds) the end of travel is
estimated from a fixed 30 seconds for the full travel. A shorter movement counts as a share of that only when
the cover's position at the start is known. This time cannot be configured. A slower cover without feedback
can therefore still be moving when the next one starts. When a package is replaced, cancelled
or unloaded, or a cover does not confirm within the time limit, SmartShading keeps a bounded safety margin — the
estimated end of that travel plus the 2-second pause — before the next normal movement starts. This is an estimate, not
proof that a motor has stopped, and SmartShading cannot guarantee that covers are physically at rest.

Installations that were set up with the earlier pacing options keep working unchanged; those stored values are
ignored.

When referring to covers or sensors, use your own entity IDs. Generic examples:

```text
cover.example_living_room_blind
sensor.example_outdoor_temperature
```

## Recommended first setup

1. Add SmartShading and configure at least one zone, window, and assigned cover entity.
2. Leave Active Control **off** and watch the Recommendation sensor and Zone Summary for a while.
3. Confirm that the recommended positions match what you would expect for the sun and weather.
4. Enable Active Control for one zone and verify the cover behaves as intended.
5. Expand to additional zones once you are confident.

## Updating

- **HACS:** update SmartShading from HACS, then restart Home Assistant.
- **Manual:** replace the `custom_components/smartshading` directory with the new version, then restart Home
  Assistant.

Your zones, windows, options, and learned data are preserved across updates.

## Troubleshooting

**No entities appear** — make sure Home Assistant was restarted after installation, then add the integration
under Settings → Devices & Services.

**A zone is unavailable** — check that the cover entities assigned to that zone's windows exist and are
available, then reload the integration.

**Recommendations appear, but covers do not move** — Active Control may be off for that zone (it is off by
default); the cover may be unavailable, or a manual override or safety state may take priority; shortly after
a restart, a brief startup grace period and minimum action intervals apply.

**Cover does not move although a recommendation exists** — check, in order:
- Active Control is off for the zone (recommendation-only mode: SmartShading computes a target but never
  dispatches it).
- The cover entity is unavailable.
- The cover cannot be set to a position (`cover_no_position_command`): for example, it only supports open and
  close, or only tilting, see [Supported shading devices](#supported-shading-devices). Repairs names such covers.
- The Command Filter is holding the command back — the target may be within the configured position
  tolerance of the current position, or the minimum action interval since the last command hasn't elapsed
  yet.
- A manual override or a night-contact hold is currently active for that window.
- The global dispatch queue is briefly spacing this command out from another window's command (a short,
  expected delay, not a stuck state).

  The diagnostics download's Support section shows the exact reason for a held/skipped command
  (`command_blocked_reason` and related fields), so you do not have to guess between these causes.

**Cover stays closed / shutter stays down** — check, in order:
- The window's **Behavior Mode** — some modes intentionally skip daytime shading (see
  [Behavior Modes](#behavior-modes)).
- **Active Control** is enabled for the zone.
- Whether a **manual override** is currently held for that window.
- The **night/morning schedule** — the window may still be inside its configured night interval.
- The **absence** state — the zone may be in an absence position waiting for presence to return.
- The window's **contact sensor** state, if configured — an open contact can hold a window at its current
  position until it is confirmed closed again.
- The diagnostics download's Support section, or the Recommendation/State sensor attributes for that
  window, show the current reason and target position, so you can see exactly which of the above applies.

**Cover moves unexpectedly** — check, in order:
- A **safety condition** (wind, storm, or rain) — safety always takes priority and can move a cover even
  when Active Control was just enabled.
- The **night/morning schedule** — a scheduled transition may have just triggered.
- An **absence return** — presence returning ends the absence position and releases the cover back to normal
  behavior.
- The window's **Behavior Mode** — confirm it matches what you expect for that window.
- Whether a previous **manual override** has just expired, handing control back to SmartShading.
- The diagnostics download's Support section shows the decision and reason for the specific cycle in
  question.

**Active Control is disabled** — it is per zone and off by default; enable it on the zone's Active Control
switch once you are confident the covers are safe to operate automatically.

**Cover position looks inverted** — SmartShading uses the standard Home Assistant convention: `0 = closed`,
`100 = open`. Check that your cover entity reports position the same way.

**Physical position doesn't quite match the reported percentage** — SmartShading sends standard Home
Assistant cover positions (`0 = closed`, `100 = open`); how accurately the physical cover reaches that
position depends on the underlying cover integration's own calibration and position feedback (e.g. a
time-based cover's runtime calibration, or a lack of real position feedback). SmartShading does not replace
or perform your cover integration's own motor/runtime calibration — check that integration's setup if the
physical position is consistently off.

**Optional sensors are unavailable** — weather, solar, indoor temperature, and presence inputs are optional;
if one is unavailable, SmartShading falls back to its normal logic and continues to produce recommendations.
Without a usable solar sensor the sun's strength is estimated from its elevation and the cloud cover (from the
cloud cover sensor, otherwise from the weather entity). **If no cloud cover is available, a clear sky is
assumed**, so SmartShading may shade on overcast days as well.

**Creating a Support Export** — open **Settings → Devices & Services → SmartShading**, open the menu (⋮)
of a zone entry and choose **Download diagnostics**. For anything
you cannot explain from the Recommendation/State sensor attributes alone, the diagnostics download's
Support section is the better starting point — it bundles the relevant context in one place instead of raw
sensor attributes, and is a better format to attach when [asking for help](#contributing). Review the
download yourself before sharing it, and avoid posting one publicly unless you have checked its contents
first.

**Detailed logging** — enable the standard Home Assistant logger for `custom_components.smartshading` only
while investigating an issue (see *Logging* above), and remove it again afterwards.

## Uninstallation

1. Remove the SmartShading Zone Entries from **Settings → Devices & Services** (a legacy System Entry, if
   your installation still has one, is removed automatically with the last zone).
   Removing the entries also removes their stored learning data.
2. If you installed manually, delete the `custom_components/smartshading` directory and restart Home
   Assistant. If you installed through HACS, remove it from HACS.

## Languages

SmartShading includes user-interface translations for:
Bulgarian, Catalan, Chinese (Simplified), Czech, Danish, Dutch, English, Finnish, French, German, Greek,
Hungarian, Italian, Norwegian Bokmål, Polish, Portuguese, Romanian, Russian, Slovak, Slovenian, Spanish,
Swedish, Turkish, and Ukrainian.

Home Assistant selects the matching translation automatically based on your user language and falls back to
English when a language is unavailable.

## Contributing

**Bugs** → [GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues): Home Assistant version, SmartShading version, what happened, relevant log lines (`Settings → System → Logs → smartshading`), and, if possible, the diagnostics download's Support section.

**Project status:** SmartShading v1.2.0 is the final planned feature release. The project remains maintained for
reproducible defects, necessary safety corrections and Home Assistant compatibility; new features are not planned.

**Especially welcome:** Reproducible bug reports, hardware compatibility reports and real-world experience with
different cover types, facade orientations, solar, rain and wind sensors and window contact setups, translation
corrections, and help for other users in the Discussions.

**Setup or behavior questions?** Open a GitHub Discussion and include your cover type, window orientation, selected sensors, behavior mode, and a short description of what you expected SmartShading to do.

**Useful discussions:**
- [Getting help & support](https://github.com/Mikasmarthome/SmartShading/discussions/1)
- [Feedback & real-world experience](https://github.com/Mikasmarthome/SmartShading/discussions/2)

## License

SmartShading is released under the MIT License. See [LICENSE](LICENSE).
