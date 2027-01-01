# Changelog

## v1.2.1

SmartShading 1.2.1 is a stable maintenance release with seventy fixes. It adds no
features, settings or entities, and safety thresholds are unchanged.

### Fixed

- **Glare shading after a restart waits for the solar sensor.** If a configured
  solar sensor had not reported yet, the weather estimate alone could start glare
  shading. Glare now waits for the first sensor value; the
  wait ends after two minutes at the latest, and its end is evaluated at once
  instead of on the next periodic cycle. Meanwhile the window holds its position
  unless another rule applies. A scheduled morning opening that is due during the
  wait waits as well when glare could apply to the window, so a shaded window is
  not opened and closed again shortly afterwards. The opening is not lost: it
  follows after the wait unless glare or another protection applies then. Safety,
  night, absence and installations without a solar sensor are unchanged.
- **A cover moved by hand while SmartShading holds its position is recognized as a
  manual override.** During the wait for the solar sensor, while presence could not
  be determined, and while sun data was missing since the start, such a movement
  could go unnoticed. The next automatic command then moved the cover away from the
  position chosen by hand.
- **A cover's own movement is no longer taken for a manual override when another
  cover of the same window fails.** If the command to one cover of a window failed,
  the movement of the others was not remembered as SmartShading's own. The next hold
  or a new target could then set a manual override. Movements by hand are still
  recognized.
- **The morning position is kept when sun data is missing at the change to
  morning.** The configured morning position was skipped for that day. It now follows
  once sun data is available again, unless a protection, an absence or a manual
  override applies then.
- **The morning opening happens once a day.** If the morning started by sun elevation
  and sun data was missing before the fixed morning time, SmartShading took the time
  in between for night again and could move the cover to the morning position a
  second time, also after a reload. A window that a night really closed again still
  gets its morning opening.
- **Hold time and cooldown also apply when another cover of the same window fails.**
  If the command to one cover failed, the others could move on in the next cycle, for
  example from the morning position to fully open. They now keep their position as
  after a cycle without a failure. The failed cover still receives commands, and
  safety protection is not delayed.
- **Shading opens promptly when the sun has left the window.** The hold time between
  two comfort movements was meant to end early in this case, but the last check before
  the command did not know about it, so the cover stayed shaded for up to an hour. The
  hold time still applies while the sun is at the window and after the morning position.
- **A cover moved by hand is not held after the override has ended.** The same check also
  took back this release, so the next shading or opening could wait for the rest of
  the hour. A cover that reports its position late or not at all is still held.
- **A manual override with a fixed duration ends when its time is up.** If the cover
  had to open afterwards while the sun was still at the window, SmartShading took the
  unchanged position for a new movement by hand and started the override again, often
  several times in a row, so the cover could stay where it was for hours. The same
  could happen with a later shading target. It now stays ended until the cover is
  really moved by hand.
- **A cover moved by hand to the same position again is recognized.** After an override
  had ended by time (at a fixed clock time or through the safety timeout), a later movement
  by hand to the same position was not seen as an override, and the next automatic
  command moved the cover away from it.
- **A morning below the horizon starts at the configured sun elevation.** With a fixed
  night time and a morning by sun elevation below 0°, such as "Dawn", the time until
  sunrise was read as night again, in normal operation and after a reload, so the
  window opened only at sunrise or at the stored morning time. A sun that is
  still setting after midnight does not start the morning.
  **Covers can now open earlier than before:** with a morning at -6° or -12° and a
  fixed night time, they open when the sun reaches that elevation. In summer this can be
  up to several hours earlier. If the night combines a fixed time with the sun elevation,
  they do not open before the sun is above the configured night elevation. To open later,
  set a higher morning sun elevation.
- **A fixed night time after midnight ends in the morning.** With a night time such as
  00:00 or 01:00 the night did not end at the configured morning, so the covers stayed
  closed. The night now lasts from that time until the morning of the same day; without a
  configured morning it ends at sunrise.
- **A night by sunset or dusk ends in the morning when the event is after midnight.** In
  northern summers sunset or dusk can come after midnight or not at all. The night then
  lasted all day, so the covers closed and did not open again. An event after midnight now
  belongs to the evening before it, and the night ends with the next morning. On an evening
  without the event the night starts only if a latest night time is set, at that time.
- **A running night keeps its plan until the morning.** When the active months or the
  weekday/weekend schedule changed at midnight, covers could open, close or move to the
  other night position at 00:00. Active months, night time and night position now follow
  the evening the night started on. The last night of the active months still gets its
  morning opening, and the first one starts in the evening of the first active day.
  Morning time and position remain those of the new day.
- **A morning by sunrise or dawn no longer comes at midnight when the event does not
  occur.** In far northern summers there is no dawn or sunrise for weeks, and in winter no
  sunrise; the covers then opened at 00:00. On such a day the latest morning time now
  applies, or the configured morning time if no latest time is set. To choose another time
  for these days, set a latest morning time.
- **A night without a configured morning stays stable after midnight.** From 00:00 on,
  SmartShading changed between day and night in every cycle. This ended a manual override
  that lasts until the next change of day and night, and the cover left the position chosen
  by hand. The night now continues without interruption.
- **Missing sun data after the morning opening no longer ends a manual override.** If the
  morning had started by sun elevation and sun data went missing before the fixed morning
  time, the change back to night and to morning again ended a manual override, and the
  cover moved away from the position chosen by hand.
- **A cover that fails at the morning opening still gets the morning position.** If the
  command failed or the cover was unavailable, its next command opened it fully. The
  morning position is now sent again for up to one hour, unless a protection, an absence
  or a manual override applies.
- **The next cover starts 2 s after the real end of travel, also after a restart.**
  If a cover was not available yet when SmartShading started, its position feedback
  was treated as unreliable until the next reload. Between intermediate positions
  (1 to 99 %) SmartShading then waited for an estimate based on 30 s for the full
  travel: too long for fast covers, and for slow ones the next cover could start
  before the travel had ended. The cover is now assessed once it reports a state.
  Covers without usable feedback still use the estimate. For the affected covers,
  a stop by hand during a travel and Learning now also use the reported position,
  as they already did for covers that were available at the start.
- **An unavailable cover no longer holds back the other covers of its window.** If the
  first cover of a window was unavailable, none of the others received a command, not
  even rain, wind or storm protection. Each cover is now judged on its own: an
  unavailable one is skipped without waiting time and is tried again with the next
  evaluation.
- **A first or only cover without a known state now gets its protection.** If the first
  or only cover of a window reported "unknown", which covers without position feedback
  can do permanently, it received no rain, wind or storm command. It now gets them like
  every further cover. Normal shading still waits for a known state.
- **Protective commands leave at least 2 s apart.** With several covers, all commands of
  a rain, wind or storm protection were sent at the same moment, which can overload a
  radio gateway. They now follow each other every 2 s, across all zones; the first one
  still leaves at once unless another command was sent less than 2 s before. With ten
  covers the last one starts about 18 s after the first. While a protection is active
  its commands are still repeated with every evaluation; first protective commands, of
  the same zone and of others, go ahead of such repeats. The thresholds are unchanged.
- **A cover without a position command is no longer reported as moved.** SmartShading moves
  covers by setting a position. A cover that only supports open and close ignored this, but
  its commands were shown as sent, including rain, wind and storm protection. Such a cover
  now gets no position commands, the diagnostics name the reason
  (`cover_no_position_command`), and it does not delay the others. A notice under Repairs
  names it after about ten minutes if its zone has Active Control on. It can no longer be
  selected for a window. Existing configurations are not changed. **These covers are still
  not moved and have no protection by SmartShading;** open and close are not used as a
  substitute. A venetian blind that can only be tilted keeps its tilt commands for shading,
  but **gets no rain, wind or storm protection** either. A cover that is only unavailable is
  not affected.
- **A command the cover's integration fails to carry out no longer counts as sent.**
  SmartShading did not notice the error. After a failed shading command it took the cover,
  which had not moved, for one moved by hand and left it alone for two hours. Such a command
  is now shown as failed, logged as a warning and sent again with the next evaluation that
  still wants it. This also covers errors that come seconds later, such as a gateway that
  does not answer. If the cover drives all the same, that does not count as moved by hand.
  SmartShading does not wait for the result, and a call that never returns still counts as
  sent. A failed command starts no hold time either: after an error that came seconds later,
  a new target could wait for up to an hour.
- **Position and tilt of a venetian blind are judged separately.** If only the tilt fails, the
  position still counts as sent; the diagnostics and a warning in the log name the failed
  tilt. In a window with several covers, each one that can be tilted now gets the tilt
  target. Before, the first cover decided for all of them. **A further blind of a window can
  therefore start to tilt** if the first one cannot.
- **Coming home shortly after the absence move is acted on at once.** Between two commands
  to a window SmartShading waits at least 3 minutes. If somebody came home less than
  3 minutes after the covers had moved to the absence position, the opening or shading was
  skipped and followed only with the next periodic evaluation, up to 5 minutes later. The
  first command after an absence no longer waits for this interval, in every behavior mode
  and for every cover of the window. A cover that is still closing turns round, and this is
  not taken for a manual override. This applies only when presence is clearly "home", not
  when it is unknown. Protection, the night and manual overrides are unchanged.
- **A cancelled evaluation no longer blocks the commands of all zones.** If an evaluation
  was cancelled at the very moment its turn to send came, for example because the
  settings of a zone were saved, the turn was never given back. No cover of any zone
  then received normal commands until Home Assistant was restarted, in some cases no
  protective commands either. The turn is now passed on to the next zone. This was very
  unlikely and was found in a code review, not through a report.
- **A person whose tracker fails no longer counts as away.** If one person was away and the
  tracker of the other one became unknown or unavailable, SmartShading took the house for
  empty and moved the covers to the absence position. With "Anyone home" an absence now
  starts only when everybody is known to be away. With "Inverted" the zone counts as
  present only when everybody is known to be away, and as absent when somebody is home. An
  absence that is already confirmed continues while trackers are down, and shading no
  longer moves the covers out of the absence position during that time. It ends as before
  when somebody is known to be home. **A tracker that is down permanently now prevents an
  absence:** remove such a person from the presence settings of the zone.
- **"Everyone home": a failing tracker no longer ends a confirmed absence.** If one person
  was home, the other one away and the tracker of the person who was away became unknown or
  unavailable, the covers left the absence position. They now stay until that person is
  known to be home. After a restart during such an outage they are not opened for the day
  either. If the person who cannot be read was last known to be home, the return of the
  others still ends the absence.
- **"Everyone home": a new absence waits for its delay although a tracker is down.** If one
  person came home while the tracker of another person, last known to be home, was
  unknown or unavailable, the absence ended, but the next departure counted as its
  continuation. The covers then moved after about a minute instead of after the
  configured absence delay.
- **The temperature of a weather entity in °F is converted.** Without an outdoor temperature
  sensor, 68 °F was read as 68 °C and started heat protection. Room temperature sensors in
  °F are now converted for Learning as well. Dedicated sensors were already converted for
  the shading decisions.
- **The manual sun sector can be switched off.** After switching it off and saving, the old
  range stayed active. If you have already tried to switch it off, do it once more. The
  entered range is not kept; the form then suggests the one from the orientation again.
- **A manual sun sector that is wider than the automatic one takes effect.** In the added
  range no sun was calculated for the window, so nothing was shaded. The angle still
  counts: sun that strikes the window at a flat angle shades less, and sun from behind the
  window does not shade at all. **Windows with such a sector can now be shaded earlier or
  longer.**
- **A cover can no longer be assigned to two windows that are added together.** Within one
  pass of "Add window" the check did not know the windows just entered. Existing double
  assignments are not changed; they are still reported under Repairs.
- **The absence position of a zone can be cleared.** The old value stayed stored. Clearing
  the field now restores the default of 10%.
- **The absence position of a zone is shown as it is used.** A zone without a stored value
  moves to 30%, but the form showed 10%, and saving the page changed the position to 10%.
  It now shows 30%, and saving it unchanged changes nothing.
- **"Shading result" rates the newest results.** Once more than 30 rated results were
  stored for a window, it kept using the oldest of them. The value can change after the
  update; control is not affected.
- **A changed shading position is used as entered.** Learning can adopt an adjustment of 5 or
  10 percentage points to a shading position after several successful trials. If the position
  was changed afterwards, for the zone or for a window, the cover still moved to the adjusted
  old one. The adjustment now ends with the change. It also ends when the orientation or the
  cover of the window is replaced. An adjustment left over from a position changed before the
  update ends as well.
- **Changing a shading position resets what was learned from movements by hand for it.** The
  learned value kept pulling the new position towards the old habit, by up to 40 percentage
  points. Only the changed position of the affected windows is reset; everything else stays, and
  saving without a change resets nothing. If a position was already changed before the update,
  SmartShading cannot tell: change it once more to reset it.
- **A damaged field no longer discards the stored learning data.** If one stored field had an
  unexpected type, the whole learning history was dropped at the start, together with
  active manual overrides and the restart markers. Now only that field is ignored, with a
  warning in the log.
- **Forecast temperatures in °F are converted.** Forecast Learning stored the forecast and the
  measured outdoor temperature without converting them. They do not control anything.
  Records already stored in °F are not corrected; they expire after 90 days.
- **The position uncertainty of a cover without feedback stops at 100%.** It grew with every
  command without a limit.
- **The minimum opening of 10% also applies to a cover that is already closed.** Roller
  shutters and exterior screens stay at least 10% open while they shade. With a shading
  position below 10% an open cover stopped at 10%, but one that was already closed, for
  example after an absence, stayed closed. **Such a cover now opens to 10% when shading
  starts.** Night, absence, the morning position, protection and manual overrides are
  unchanged, and so are zones with shading positions of 10% or more.
- **A night or morning by sun event starts at the event.** With sunrise, sunset, dawn or
  dusk the covers followed only with the next periodic evaluation, up to 5 minutes later.
  They now move at the event, as with a fixed time; earliest and latest times apply as
  before. A night or morning by sun elevation still follows with the periodic evaluation.
- **A zone whose start fails leaves no forecast timers behind.** If the start failed after
  Forecast Learning had begun, its two timers kept running, and every new attempt added
  two more, all writing to the same stored data. They now end with the failed start.
- **The attribute `next_action` shows the real target.** It named fixed positions, for
  example `MOVE_TO_50`, although the window has its own position. The commands were right.
- **An obstruction zone needs both angles.** An angle left empty was stored as 0° without a
  message: with a start of 100° only, everything from 100° over south and west to north
  counted as obstructed, and nothing shaded against direct sun there. A zone that was switched
  on without any values was dropped. The page now asks for both angles and keeps what was
  entered. **Please check your zones:** a 0° stored by an earlier version cannot be told from
  one that was entered and stays until you correct it.
- **The schedule pages can be saved when stored times are empty or unreadable.** Saving ended
  with an error in very old or manually edited entries. The pages now show the default
  times, and saving stores the times shown.
- **A removed room temperature sensor stays removed.** In entries that still contain the
  former field for a single sensor, the comfort page showed the removed sensor again, and
  the next save restored it. If that has already happened, remove the sensor once more.
- **Forecast Learning uses the newest forecast.** For every hour only the first forecast was
  kept, which after the first day was always the one made 24 hours before. If the weather
  service changed its forecast later, SmartShading still worked with the old value. It now
  uses the newest one. How reliable forecasts are is learned separately for less than 2 hours,
  2 to 6 hours and more than 6 hours ahead. As more forecasts are kept per hour, the stored
  history covers about 17 days instead of about 50. The effect on the shading thresholds is
  still limited to 30 W/m².
- **Forecast Learning no longer delays the start.** Comparing stored forecasts with the
  measured values could block Home Assistant for a few seconds on slow hardware when the
  store was full. It now takes a few milliseconds.
- **A removed window leaves nothing behind.** Its entities stayed as "unavailable" and its
  learned positions stayed stored. Both are now removed, also for windows that were removed
  earlier.
- **The window pages and the advanced schedule keep what was entered.** After an error message
  the window pages were empty again or showed the old values, and changed active months were
  lost.
- **A window needs a name.** A name made of spaces only was accepted.
- **The observation of an applied learning adjustment counts every day.** A day that began with
  an unusable result was not counted, and a worse result after a good one on the same day was
  ignored. Confirming an adjustment or taking it back could therefore come too late.
- **Remaining English texts are translated.** The titles of the window settings, the texts for
  window contacts and night ventilation and the state "Rain safe" were still in English in
  22 languages.
- **The help text for "Inverted" is correct.** It said that one person who is away is enough
  to count as present. In fact everybody has to be away; the behavior is unchanged.
- **The README matches the behavior.** It described a coordination of several windows and a
  configurable travel time that do not exist. It now also covers the repeated protective
  commands, missing cloud data, sun events, active months and how to end an absence that is
  stuck on a failed tracker.
- **Diagnostics: a target of 0 (fully closed) is exported as 0** instead of
  falling back to the recommendation.
- **Diagnostics: `safety_holds.latched` counts active holds only**, no longer
  every evaluated window.
- **Diagnostics: rain protection is reported for the right window.** In a zone with several
  windows each one showed the rain state and remaining dry time of the last window.
- **Diagnostics: the reason for a missing command is named.** Holds by the behavior mode or by
  an unknown presence, the minimum interval and the pause after a start appeared as a general
  block or, in some cases, as a failed command. `dispatch_suppressed_reason` now also names
  what held back an allowed command right before it was sent, for example the hold time.
- **Diagnostics: references to shortened decisions are marked.** `current_window_decisions`
  could refer to a decision that the download no longer contains.
- **Diagnostics: wind, hold time and cover assignment are included.** The Support section
  collected them for every window and then left them out. It now shows the wind reading, its
  sources, thresholds and active holds, the remaining hold time after the last movement, and
  whether several windows use the same cover. Names and entity IDs are still not included.
- **Diagnostics: repeated events are summarized in zones with several windows.** From two
  windows on, every evaluation added its own line to the timeline of the Support section, and
  repeated entries pushed older ones out. Each window is now summarized on its own.
- **Diagnostics: three more reasons for a missing command are explained.** A manual override,
  the hold time after a comfort movement and an opening that is not yet confirmed appeared as
  an unregistered reason code.
- **Diagnostics: `experiment_delta_ha` shows the difference.** It contained the target
  position instead of the difference from the previous one.
- **Diagnostics: the download of a zone contains only that zone.** Every download
  carried the Support and Research data of all zones, so the downloads of an
  installation with several zones repeated the same data. A download now holds the
  selected zone only. The size limit of its Support and Research data depends on the
  number of active zones: 2 MB with one zone, about 1 MB with two and about 300 KB
  with eight or more, so that a zone keeps at least the exported history of its
  former equal share. The truncation data in the download states what was left out.
  To report a problem that affects several zones, download the diagnostics of each
  of them. The stored learning history is unchanged.
- **SmartShading states its category.** Home Assistant versions that sort integrations by
  category can now list it under "Blinds & curtains". The logo of the integration has the
  size Home Assistant asks for.
- **No more deprecation warning in the log of newer Home Assistant versions.** Home Assistant
  2026.12 logged a warning about SmartShading at every start because of an internal call that
  ends with Home Assistant 2027.8. SmartShading now uses its replacement, which also works on
  2026.8.0.

### Known limitations

- If a cover first reports an outdated position after a restart or reload and
  corrects it later, SmartShading cannot tell this from a movement by hand and may set
  a manual override. Automatic commands for that window then pause until the override
  ends; safety protection keeps priority. To end it at once, call
  `smartshading.clear_manual_override` for the window's "Override active" entity.
- If you move a cover by hand right after it has turned round because somebody came
  home, SmartShading may recognize this only after its travel time plus about 1 minute.
  Until then an automatic command can still move the cover.
- The earliest and latest trigger times of the advanced schedule limit the configured
  time or sun event only. A night or morning that starts by sun elevation can begin
  outside of them.
- A cover that fails at the morning opening and is back only after more than an hour,
  or after a restart, skips the morning position.
- Home Assistant only reports the next sunrise or dawn. On the day directly before it
  occurs again after a gap, the morning can still come shortly after midnight, once a
  year.
- Where the sun does not rise in winter, a night by sunset ends in the morning and starts
  again at noon. Set an earliest night time to move it to the evening.

### Validation

Covered by automated tests, including tests against a real Home Assistant core.
**Not validated on physical hardware.** The upgrade notes of v1.2.0 below still
apply.

## v1.2.0

SmartShading 1.2.0 is a stable release. It is the last release with new
features: from here on the project is maintained (fixes for reproducible
defects, safety corrections and Home Assistant compatibility updates). This
section lists every net change since the previous stable release, v1.1.13, and
does not rely on the descriptions of the earlier pre-releases.

**Requires Home Assistant 2026.8.0 or newer** (v1.1.13: 2024.6). Please take a
full Home Assistant backup before upgrading.

### Read before upgrading

- **Check the hardware type of every window before you enable Active Control.**
  Wind, storm and rain protection move a cover to the position that is
  protective for its configured hardware type. An awning that is configured as
  another cover type is not retracted by wind protection and can be extended
  during a storm. SmartShading does not detect the hardware type and does not
  change an existing assignment.
- **Wind protection below the storm threshold acts on awnings only.** Storm
  protection (a storm weather condition or wind of 20 m/s and more) acts on every
  supported hardware type. The optional awning wind threshold (3 to 14 m/s,
  default 14) does not change the storm threshold or other hardware types.
- **Wind from a weather entity is now compared in m/s.** Before, a weather entity
  reporting km/h (the Home Assistant metric default) started wind and storm
  protection far too early. Protection now starts at the real threshold: 14 m/s
  (about 50 km/h) for awnings and 20 m/s for storm. If you want awnings to
  retract earlier, lower the zone's awning wind threshold.
- **Physical hardware validation was skipped.** The planned extended validation
  on real shading hardware was not carried out, by decision of the maintainer.
  1.2.0 is covered by automated tests, including tests against a real Home
  Assistant core; these are not tests on physical devices. Enable Active Control
  zone by zone and watch the first days.
- **SmartShading cannot guarantee the physical safety of your hardware** and must
  not be your only wind protection. Keep the protections of the cover itself.
- **Going back is not validated.** Returning to v1.1.13 or another earlier version
  after upgrading may need a restore of the backup. A Learning Store written by
  1.2.0 drops the retired strategy sections that v1.1.13 could contain.

### Zones and upgrade from v1.1.13

- SmartShading is zone-only: each zone holds its own settings and there is no
  system-wide entry, device or entity. At start, a zone that still takes its
  Manual Override or presence settings from the old System entry gets the values
  it runs with written into its own configuration. A zone whose stored values
  cannot be verified is left as it was, and the System entry stays until no zone
  depends on it. Zone configuration and zone entity IDs are kept.
- The System entry is removed automatically with the last zone, so the
  integration can be uninstalled cleanly (GitHub issue #5). The reporter has
  confirmed uninstalling through the Marketplace; the removal of the System entry
  with the last zone has not been confirmed by the reporter with this version.
- The *Create Support Export* and *Create Research Export* buttons and the
  *Debug logging* switch of the System entry are removed, together with their
  entities and the System device. Their content stays in the standard Home
  Assistant diagnostics download. Detailed logging follows the Home Assistant
  logger configuration (`logger: logs: custom_components.smartshading: debug`).
- A damaged Manual Override setting can be repaired from the zone's options
  instead of preventing the zone from starting.
- Old public export files in `/config/www` are cleaned up at every start.

### Cover dispatch

- Normal movements run zone by zone as one uninterrupted package per zone, in the
  order in which the zones became ready. The pacing options are gone; the stored
  values are ignored.
- Intermediate positions (1 to 99 %) move one cover at a time, each followed by a
  fixed 2 s settle pause once the end of the travel is detected from the cover's
  own state (a travel-time estimate is used for covers without feedback). A
  timeout is never treated as success. Fully open and fully closed commands start
  at least 2 s apart without waiting for the end of travel.
- Every cover is judged by its own state. A cover that is at its target, already
  travelling there, unavailable or not controlled by this zone is skipped
  without waiting time.
- A cover can only be controlled by one assignment. A cover assigned several
  times with conflicting hardware types is quarantined: it receives no safety
  commands from SmartShading and is reported in Repairs.
- Safety is served first by one global, priority-aware admission and ends running
  waits and settle pauses of normal movements. Interrupted movements are not
  replayed.
- **A safety command for one cover no longer holds back the other covers.** In a
  zone with a persistent safety protection, for example an awning kept in during
  rain, the normal control of the covers that safety does not touch continues in
  the same evaluation. Safety is sent first, a cover with a safety target never
  receives a conflicting normal command, and an event that arrives while the
  safety commands are sent drops the normal plan of that evaluation.

### Safety

- Rain, wind and storm protection run without usable `sun.sun` data, and wind
  and storm events trigger an immediate evaluation.
- Wind sources: every wind value is converted to m/s (m/s, km/h, mph, knots,
  ft/s and Beaufort; a dedicated wind sensor also accepts in/s, m/min and mm/s),
  and the highest valid value of the wind sensor, the weather entity's wind speed
  and its gust decides. Missing, unsupported or invalid values are unknown, never
  calm.
- While wind data is missing, an existing protection is held in most cases, not
  in all: a wind protection is kept while the configured wind sensor delivers no
  usable value or no source reports a wind speed. A storm protection is kept while
  the dedicated sensor is lost, and, when no source reports a wind speed, only if
  the weather condition is unavailable as well; a storm protection that rests on
  the weather condition alone can end while the wind speed is unknown.
- Repairs warnings, information only and never persistent: *No wind source
  configured*, *Wind measurement unavailable* (about ten minutes without any
  usable source) and *Wind sensor not usable* (a configured sensor without a
  usable value while other data remains).
- The rain protection corrections released in v1.1.12 (rain as Tier-1 safety,
  rain-safe targets, exterior screen positions, immediate refresh on rain
  changes) are part of v1.1.13 and are not new in this release.

### Manual override

- The release of a manual override is configurable: after a fixed duration, at a
  fixed time, at the next schedule transition, at the next matching comfort or
  protection decision (any, comfort only or protection only), or only when you
  clear it.
- A manual stop of one cover of a group is recognised more reliably and keeps
  protecting that cover, also across a restart, until it is released like an
  override. A cover's own movement that was not reported in time is no longer read
  as a manual override.
- `smartshading.clear_manual_override` works on current Home Assistant releases.

### Scheduling, morning, night and presence

- A scheduled morning time ends a night that is only held by the sun elevation
  (from the scheduled time until noon), so dark mornings no longer delay the
  opening.
- An unknown or unavailable presence state does not delay the scheduled morning on
  its own. A confirmed absence is kept while presence cannot be read, also across
  a reload or restart, until presence is read definitively.
- The absence delay ends exactly when it has elapsed instead of at the next
  periodic update. When everyone is home again, a cover closed for absence is
  released on the first evaluation, also inside its solar sector. An absence
  position of 0 % is kept.
- The schedule options are split into one page per enabled phase; the stored
  schedule format is unchanged.
- The morning position is part of the shared dispatch pipeline, and a crash for a
  morning position that resolved to nothing was fixed.

### Shading and comfort

- The minimum exposure for glare protection is no longer a setting: SmartShading
  uses 100 W/m². A value you configured earlier no longer takes effect and is
  removed the next time the comfort options are saved.
- Shading still uses the fixed three intensities (light, normal, strong). There
  are no other changes to the solar, heat or weather decisions.

### Adaptive learning

- Outcome scores are one composite derived from a multi-objective outcome, and
  one confidence authority replaces several overlapping computations.
- The assumed position of covers without reliable position feedback, including
  its confidence and drift state, is stored across restarts and shown in
  diagnostics.
- The unused strategy-adoption subsystem was removed. A Learning Store written by
  v1.1.13 is restored with all compatible learned data; the retired strategy
  sections are ignored and are not written again. Malformed records are skipped
  individually, an unknown newer storage format is neither loaded nor
  overwritten, and a restore never writes by itself.

### Diagnostics and support

- One diagnostics download with the Support and Research sections under one
  shared size budget. It names the selected zone (`selected_zone_ref`), reports
  the installed version in the outer block as well, lists the latest decision of
  every window of a zone (`current_window_decisions`) and reports lifecycle and
  wind state. Identifiers stay pseudonymized.
- The learning-authority summary of the diagnostics no longer fails.

### Configuration and translations

- Clearer weather settings texts, wind sensor labels and Manual Override pages in
  all 25 text files. The translations of the new texts have not been reviewed by
  native speakers.
- The Advanced menu names what it contains. Presence and Manual Override pages of
  a zone that owns its settings no longer refer to a System default.

### Reliability and compatibility

- Home Assistant 2026.8.0 or newer is required; CI runs the full test suite and a
  suite against a real Home Assistant core (2026.8.1), and the tests were also
  run against 2026.8.0.
- Unload, reload and recovery were hardened, background tasks are tracked and
  cancelled on unload, and a start-up that could wait for Home Assistant's 300 s
  setup timeout after a failed System-entry removal was fixed.

### Known limitations

- The extended physical hardware validation was skipped (see above).
- A wind or storm protection does not always last while wind data is missing: a
  storm protection that rests on the weather condition alone can end while the
  wind speed is unknown.
- A permanently unavailable dedicated wind sensor can keep a protection active.
- When every wind source is lost, only zones that move awnings on wind protection
  show a warning; a zone with, for example, roller shutters only shows none even
  if a storm protection is still held.
- A dismissed wind warning stays dismissed after a restart, even if it returns in
  a more serious form.
- A scheduled morning ends the sun-elevation night only until noon; where the sun
  never rises above the configured night elevation, the night restarts at noon.
- After a confirmed absence, permanently unknown presence keeps the absence hold
  without timeout until presence is read definitively.
- Covers without reliable position feedback (for example radio-controlled covers)
  work with estimated positions.
- Recognising a manual stop needs usable cover state feedback and can happen in a
  later evaluation.

## v1.2.0-rc.2

**This is a release candidate, published as a pre-release. It is not a stable
release.** The current stable release remains v1.1.13; installing the release
candidate requires deliberately opting into a pre-release.

Please take a full Home Assistant backup before upgrading. Home Assistant
2026.8.0 or newer is required.

Practical verification of this exact release candidate on real devices in a live
installation has not been confirmed yet. The sections below describe the changes
since v1.2.0-rc.1.

### Compatibility and safety notices

- **Wind from a weather entity is now compared in m/s.** Before, the value was
  compared as delivered, so a weather entity that reports km/h (the Home
  Assistant default for metric systems) started wind and storm protection far
  too early: 14 km/h was treated like 14 m/s. Protection now starts at the real
  threshold, 14 m/s (about 50 km/h) for awnings and 20 m/s for storm. On an
  existing installation that relied on a weather entity in km/h, awnings and
  other covers will therefore retract later than before. If you want earlier
  protection, lower the new awning wind threshold of the zone.
- **A zone that moves awnings on wind protection without any wind source now
  says so.** An existing zone with Active Control, awnings and neither a wind
  sensor nor a weather entity shows a Repairs warning immediately after the
  update. It closes by itself once a source is configured. Nothing is moved
  because of it.
- SmartShading is one protection layer. It cannot guarantee the safety of your
  hardware and should not be your only wind protection. Keep the protections of
  the cover itself.
- No stored configuration is migrated by these changes.

### Morning and presence

- **A scheduled morning time wins over a night held only by the sun.** From the
  scheduled morning time until noon, the sun-elevation part of the night trigger
  no longer applies, so the morning opening is not delayed while the sun is
  still below the night elevation. A configured night time that is itself due
  still applies. Nothing changes when the morning is disabled, has no time, or
  the month is inactive.
- **Presence that cannot be read no longer delays the scheduled morning.** An
  unknown or unavailable presence state does not hold the opening back on its
  own.
- **A confirmed absence is kept while presence cannot be read.** Once an absence
  has been confirmed, the morning opening waits until presence is read
  definitively: a definite "home" ends the wait, a definite "away" continues the
  absence, and there is no timeout.
- **A confirmed absence survives a reload and a restart,** including one during
  the night. The state is stored as one optional value in the learning data. Data
  written without it is read as no pending absence, and an unreadable value is
  read as still pending, never as a verified return.

### Wind protection

- **Per-zone wind threshold for awnings.** The Weather page of a zone takes an
  optional threshold from 3 to 14 m/s (default 14). It can only be set lower than
  the default. A cover assigned more than once uses the lowest threshold. Other
  cover types and the storm threshold (20 m/s) are not affected.
- **Every wind source is converted to m/s** before any comparison:
  m/s, km/h, mph, knots, ft/s and Beaufort (the upper bound of the force). The
  dedicated wind sensor additionally accepts in/s, m/min and mm/s. Home
  Assistant weather entities expose only m/s, km/h, mph, knots, ft/s and
  Beaufort. A dedicated sensor without a unit is read as m/s as before; a
  missing or unsupported unit, an invalid number or a negative speed is not a
  measurement, is shown as unknown in the diagnostics and is never taken as calm.
- **The highest valid value counts.** The wind sensor, the weather entity's wind
  speed and its gust are compared, and the highest valid one decides. A lower
  gust no longer hides a stronger sustained wind.
- **A lost wind sensor keeps an active wind or storm protection.** While a
  configured wind sensor delivers no usable value, an active wind or storm state
  does not end, even if the weather entity reports calm conditions. It ends after
  its usual release period once the sensor delivers again.
- **Shared covers.** A cover that belongs to several windows or zones receives
  safety commands from one zone only. Where the assigned hardware types
  conflict, the cover is quarantined: SmartShading sends it no safety commands
  and says so in Repairs.

### Repairs warnings for wind

Three warnings, all information only: they move nothing and change no protection.
They are not persistent; they close by themselves when the cause is gone, when
the zone no longer depends on wind protection and when the zone is removed.

- **Wind measurement unavailable** after about ten minutes without any usable wind source.
- **No wind source configured** for a zone that moves awnings on wind protection
  (immediately).
- **Wind sensor not usable** after about ten minutes while another source still
  delivers. A second wording says that an active protection state cannot end
  until that sensor delivers again. If the first wording was dismissed and the
  warning then becomes this more serious one, it is shown once more; a dismissal
  of the serious wording is respected.

The texts and the new settings are available in all 25 text files. The
translations of the new texts have not been reviewed by native speakers.

### Diagnostics

- The diagnostics download names the selected zone: the support and research
  export state `selected_entry_ref` and `selected_zone_ref`, pseudonymized like
  every other reference. The exports still cover every zone, the System entry
  selects none, and no raw identifier is added.
- The wind diagnostics show per source whether it is measured, missing or
  invalid, and report the latch of every window.

### Known limitations

- A scheduled morning ends the sun-elevation night only until noon. Where the sun
  never rises above the configured night elevation, the night starts again at
  noon instead of in the evening.
- The night boundary after midnight is fixed.
- After a confirmed absence, permanently unknown presence keeps the absence
  hold with no timeout until presence is read definitively.
- If the whole learning store is lost, a confirmed absence cannot be recovered.
- Covers with conflicting hardware are quarantined and receive no safety
  commands from SmartShading.
- A permanently unavailable dedicated wind sensor can keep an existing wind or
  storm hold. The *Wind sensor not usable* warning says so only while another
  source still delivers wind data.
- When every wind source is lost, only a zone that moves awnings on wind
  protection gets the *Wind measurement unavailable* warning. A zone without such
  awnings, for example with roller shutters only, then shows no wind warning, and
  an open *Wind sensor not usable* warning is closed, although a held storm
  protection can keep its covers in the protective position.
- A wind warning can be briefly out of date: its wording may lag by up to ten
  minutes, a warning dismissed before a restart stays dismissed after it, and
  disabling a zone that is not loaded leaves an open warning until the next
  restart.
- Home Assistant does not reveal when a weather entity last received data, so the
  freshness of weather data cannot be guaranteed.
- The internal gust sensor of a zone cannot be configured in the interface.

## v1.2.0-rc.1

**This is a release candidate, published as a pre-release. It is not a stable
release.** The current stable release remains v1.1.13; installing the release
candidate requires deliberately opting into a pre-release.

Please take a full Home Assistant backup before upgrading. Home Assistant
2026.8.0 or newer is required.

Practical verification of this exact release candidate on real devices in a live
installation has not been confirmed yet. Feedback and diagnostics exports are
welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).

### Upgrade notes

- SmartShading zones are zone-only: each zone holds its own settings, and no
  System entry is created. At start, existing zones that still take settings
  from the old System entry get the values they run with written into their own
  configuration; no manual migration is required in that case. A zone whose
  stored values cannot be verified is left as it was, and the System entry stays
  until no zone depends on it.
- The fix for the System entry that could not be removed, and so got in the way
  of uninstalling (GitHub issue #5), is included. It was introduced in earlier
  pre-releases. The current stable release v1.1.13 does not contain it yet.
- Going back to v1.1.13 or to an earlier pre-release has not been validated, and
  an older version is not guaranteed to handle data written by this one. To go
  back, restore the backup taken before the upgrade.
- When upgrading from v1.1.13, also read the v1.2.0 beta sections below. They
  describe removed settings and changed behavior that are part of this release
  candidate.

### Changes since v1.2.0-beta.3.3

- **Zone option descriptions.** The Manual Override and Presence pages of a zone
  that owns its settings no longer describe them as following a default of the
  retired System entry. A zone that has not been converted yet still shows the
  corresponding switch, with a help text that explains it.
- **Advanced menu description.** It now names what the menu contains, Advanced
  schedule and Manual Override, instead of the removed Lifecycle Profiles.
- **Manual Override first page.** For a zone that owns its settings, the first
  page now shows the detection tolerance, the release choice with all five
  options and what may still run during an override. Pages for further details
  still appear only when the choice needs them, and everything is still saved in
  one step at the end. A zone that has not been converted yet keeps the previous
  page sequence.

Shading behavior, Safety, command dispatch, migration and learning are unchanged
since v1.2.0-beta.3.3. Shading still uses the fixed three levels (light, normal
and strong); Smart Dynamic is not part of this release.

## v1.2.0-beta.3.3

**This is a pre-release.** It is intended for testing on suitable Home
Assistant systems, not for production use. Please take a Home Assistant backup
before installing. Stable users should stay on the current stable release
(v1.1.13); installing the beta requires deliberately opting into a pre-release.

It requires Home Assistant 2026.8.0 or newer.

Practical verification of this exact Beta 3.3 release on real devices in a live
installation is still pending. Feedback and diagnostics exports are welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).

When upgrading, zones that still take their Manual Override or absence delay
settings from the old System entry get the values they run with written into
their own configuration at start; no manual migration is required in that case.
The System entry is removed once no zone depends on it any more. A zone whose
stored values cannot be verified is left as it was.

### Changed: absence starts at the configured delay, not at the next periodic update

When nobody is home, the absence delay counts from the first evaluation that finds the household away.
Previously the evaluation that found the delay elapsed was the next periodic update, up to five minutes
later. SmartShading now asks for an evaluation exactly when the delay ends. The evaluation goes through the
same path as every other one: Safety, manual overrides, window contacts, shared-cover ownership and the
shared dispatch order decide as before, and a cover can still start moving a little later when the
dispatch is busy. Coming home, an unavailable presence entity, a reload, an unload or a changed delay
cancels or replaces the pending deadline. A restart still counts a pending (not yet active) delay again
from the first evaluation after the restart; an absence that was already active continues as before.

### Changed: the next cover starts sooner after an intermediate position was reached

While a cover travels to an intermediate position, SmartShading now checks it every 0.25 s (was 1 s)
and reacts at once to the cover's own state changes, so the next cover starts about 0.5 s sooner after
the travel really ended. The safeguards are unchanged: a cover that reports its target without ever
having been seen moving is still waited for by the distance-scaled travel estimate, covers without
trustworthy position feedback still wait by estimate, the 2 s pause after each intermediate travel and
the 2 s spacing between full open/close commands stay, and Safety still takes over immediately.

### Changed: minimum Home Assistant version is 2026.8.0

SmartShading v1.2.0 requires Home Assistant 2026.8.0 or newer (HACS and the README now say so). The
compatibility code for older Home Assistant versions in the `clear_manual_override` service was removed;
its behavior on supported versions is unchanged.

### Fixed: a damaged Manual Override setting can be repaired from the zone's options

If a zone's stored Manual Override settings were damaged (for example by hand editing or a faulty
restore) so that they were no longer a settings block, the zone could not start and its Manual Override
page crashed, so the damage could not be repaired in the interface. The page now opens, writes nothing
until you save, does not pre-select "use the System default" for settings it cannot read, and saving
your own settings repairs the zone. Adding a window to such a zone no longer fails either. A zone with
damaged settings still does not run with invented values. Damaged System settings are never rewritten:
the zones that depend on them can each choose their own settings, and the System entry is retired once
no zone depends on it any more.

### Removed: the legacy System entry's interface

The old System entry (created by earlier versions, no longer created or needed) has lost everything
it used to show. This is not a feature loss: nothing a zone does depends on these controls.

- **Export buttons.** *Create Support Export* and *Create Research Export* are gone. Their content is
  unchanged and stays in the standard Home Assistant diagnostics download (open the menu of a zone
  entry, then *Download diagnostics*): Support and Research sections, one shared size budget.
- **Debug logging switch.** The switch and its stored option are gone. SmartShading follows the
  standard Home Assistant logger configuration, e.g.
  `logger: logs: custom_components.smartshading: debug`. Detailed per-cycle log lines appear exactly
  when that logger level allows them; SmartShading never changes your logger settings. If the old
  switch was on, the detail lines stop until you configure the logger as above.
- **System options menu.** The Manual Override and Presence defaults of the System entry can no longer
  be edited. A zone that still follows them is changed in the zone's own options (*Manual Override*
  and *Presence*, switch off *Use System default*); once no zone depends on the System entry any more
  it is removed automatically.
- **Repair guidance.** The notice for a zone that still depends on the System entry no longer suggests
  deleting and re-adding the zone as the fix. It points to the zone's own options, and mentions
  deleting the zone only as a last resort, with the loss of configuration, learned data and entity
  identities that implies. Translated in all languages.
- Old public export files in `/config/www` are still cleaned up at every start, now independently of
  the System entry.
- **Leftover registry rows.** The entities (two export buttons, the debug switch) and the device
  an earlier version registered for the System entry are removed at start, also while the System
  entry itself has to stay because a zone still depends on it, and also when an interrupted
  removal left them behind. Only these exact rows are matched; zone entities, devices and
  settings are never touched.

### Fixed

- If the automatic removal of the old System entry failed while Home Assistant was starting,
  restoring the kept entry waited for the integration's own start-up, which blocked the setup
  until Home Assistant's 300 second setup timeout. The kept entry is now simply set up by Home
  Assistant together with the other entries.

## v1.2.0-beta.3.2

**This is a pre-release.** It is intended for testing on suitable Home
Assistant systems, not for production use. Please take a backup before
installing. Stable users should stay on the current stable release (v1.1.13);
installing the beta requires deliberately opting into a pre-release.

Practical verification of this exact Beta 3.2 release on real devices in a live
installation is still pending. Feedback and diagnostics exports are welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).

Existing installations upgrade without reconfiguration. Stored settings keep
working; no manual migration is required. The one deliberate behaviour change
is described under "Fixed comfort thresholds" below.

### Changes since v1.2.0-beta.3.1

- **Absence position 0 %.** An absence position of 0 % is kept in the presence
  options. Previously the form showed the default of 10 for a stored 0, and
  saving the step unchanged wrote that default over your value.
- **Return home.** When everyone is home again, a cover closed by an absence is
  released on the first evaluation triggered by the presence change, also for
  a window inside its solar sector. Heat, glare and solar protection, manual
  override, window contact and Safety keep their priority.
- **Absence across a restart or reload.** If the household was still away when
  Home Assistant restarted or the integration was reloaded, the absence stays
  in force instead of starting its activation delay over. A genuine return home
  still releases at once.
- **Sensor smoothing (EMA) removed.** The optional smoothing was off by default
  and is gone, including its setup and options fields. Sensor values reach the
  evaluators exactly as read. Entries that still carry the old keys load
  unchanged; the keys have no effect and are dropped the next time any options
  step is saved.
- **System entry removal.** The System entry cannot be removed by hand in Home
  Assistant. It is now removed automatically together with the last zone, so
  the integration can be uninstalled cleanly (GitHub issue #5). A System entry
  left over by an earlier version is removed when it is set up with no zone
  present; adding a zone in the meantime keeps it.
- **Simpler schedule options.** The schedule details are split into one page per
  enabled phase (Night, Morning, and weekday/weekend where used), showing only
  the fields that apply. A custom sun elevation is asked only when "Custom" is
  chosen. Sun events, earliest/latest limits and active months moved to
  "Advanced". The stored schedule format is unchanged.
- **Fixed comfort thresholds.** The minimum exposure for glare protection and
  the heat-protection release hysteresis are no longer settings. SmartShading
  now always uses a glare minimum of **100 W/m²** and a heat-release hysteresis
  of **1.0 °C**. **Values you configured earlier for these two settings no
  longer take effect**, including a hysteresis of 0. The stored values are
  ignored safely and are removed from the stored entry the next time the
  comfort options are saved. Diagnostics report the values in use.
- **Simpler Manual Override options.** The release choice is one selection with
  five options: after a duration, at a fixed clock time, at the next schedule
  transition, at the next matching comfort or protection decision (any,
  comfort only or protection only), or only when you clear it. Only the page a
  choice needs is shown; the schedule-transition and manual choices need none.
  Daytime and night durations, the safety timeout and the comfort/protection
  passthrough remain available, and values that are not shown are kept as
  stored. The seven internal release strategies, the stored format and the
  override runtime behaviour are unchanged.
- **Tests.** Regression tests were added or extended for each of the points
  above, including real Home Assistant tests for restart/reload and System
  entry removal.

### Notes

- GitHub issue #4 (rain safety) was corrected in v1.2.0-beta.3.1 and is not
  part of this list.
- Radio-controlled (RTS) covers without reliable physical feedback keep their
  existing limitations.

### Please test

Before installing, take a backup. After installing, check in your own
installation, where it can be done safely:

1. Set an absence position of 0 %, save the presence options unchanged and
   check that 0 % is still shown.
2. Leave the house, restart or reload while away, return home: the covers stay
   closed while away and open when you return.
3. Open the comfort options and the Manual Override options and check that the
   pages match your expectations.
4. Remove the last zone and check that the System entry disappears with it.

## v1.2.0-beta.3.1

**This is a pre-release.** It is intended for testing on suitable Home
Assistant systems, not for production use. Please take a backup before
installing. Stable users should stay on the current stable release (v1.1.13);
installing the beta requires deliberately opting into a pre-release.

Practical verification of this exact Beta 3.1 release in a live installation is
still pending. Feedback and diagnostics exports are welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).

No configuration changes and no manual migration are required. Existing
installations upgrade without reconfiguration.

### Changes since v1.2.0-beta.3

- **Zone by zone.** Normal cover movements are serialized globally across all
  zones. The movements one zone currently needs run as one uninterrupted
  package that is never interleaved with another zone's package. Packages are
  processed in the order in which the zones became ready (first in, first
  out). A zone has at most one package waiting; a newer evaluation replaces it
  and the old targets are never carried out.
- **Intermediate targets (1–99 %)** are completed one cover after another, with
  one 2 s settle pause between movements. This also holds from the last cover
  of one zone to the first cover of the next. The pause is applied once, not
  twice, at a hand-over.
- **Fully open / fully closed (0 % / 100 %)** are started at least 2 s apart
  across the whole installation, without waiting for the movement to complete.
  For mixed targets, the command that was actually sent last decides when the
  next one may start.
- **Each cover on its own.** Every cover is checked individually before it is
  sent. A cover that is already at its target, already travelling there,
  unavailable or not controlled by this zone is skipped without causing a
  waiting time for the others.
- **Manual stop of a cover.** A manual stop of a further cover of a group is
  recognised more reliably, also in the regular evaluation cycle after the
  cover's own-motion window has ended.
- **No unintended re-commanding.** A recognised manual stop keeps protecting
  the cover beyond the own-motion window, even if the target changes, until it
  is released like a manual override (duration, fixed time, lifecycle, manual
  clear or one of the `FIRST_*` release strategies). Safety is never held back
  by it, and the other covers of the group keep moving.
- **Restart.** A recognised stop is kept across a restart or reload with its
  original end time. Expired or no longer valid entries are discarded, and no
  old command is replayed.
- **Consistent `FIRST_*` release.** The `FIRST_COMFORT`, `FIRST_PROTECTION` and
  `FIRST_ANY_DECISION` strategies release a stopped cover by the same rule as
  the window's override.
- **Unreported own movements.** A cover's own movement whose state was not
  reported in time is no longer read as a manual override.
- **Tests.** Real Home Assistant regression tests were added for zone order and
  timing, per-cover handling, manual stop and its release, and restart.

### Notes and limits

- Recognising a manual stop requires usable cover state feedback and may happen
  during a later evaluation cycle, not instantly.
- Radio-controlled (RTS) covers without reliable physical feedback keep their
  existing limitations: their positions are computed estimates, not physically
  confirmed motor positions.
- SmartShading cannot guarantee that covers are physically at rest, and radio
  delivery is not guaranteed.

### Please test

Before installing, take a backup. After installing, check in your own
installation:

1. An intermediate position (1–99 %) with several zones: the movements must run
   one cover after another, zone by zone.
2. 0 % / 100 % moves: starts are at least 2 s apart.
3. Stop a cover of a group by hand: it must not be driven again until the
   override ends, while the other covers continue.
4. Reload the integration after such a stop: the stopped cover stays protected.
5. Your normal automation and, only where it can be tested safely, Safety.

## v1.2.0-beta.3

**This is a pre-release.** It is intended for testing on suitable Home
Assistant systems, not for production use. Please take a backup before
installing. Stable users should stay on the current stable release (v1.1.13);
installing the beta requires deliberately opting into a pre-release.

The real-world test in a live installation is still open. This beta is not
declared stable-ready and has not been fully tested on real devices yet.
Feedback and diagnostics exports are welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).

### Highlights

- **Rain, wind and storm safety, also without a usable sun.** Tier-1 safety
  now runs when `sun.sun` data is missing or unusable, rain is treated as
  Tier-1 safety in the state guard and transitions, rain-safe targets and
  exterior screen safety positions were corrected, wind protection is wired
  into the production path, and wind/storm events trigger an immediate
  reaction.
- **Global safety priority and plan preemption.** Safety commands are admitted
  ahead of comfort commands by one global, priority-aware admission. A safety
  condition interrupts a running comfort plan, including its completion waits
  and settle pauses. Interrupted comfort commands are not replayed.
- **Duplicate-cover ownership.** A cover can only be controlled by one
  SmartShading assignment. Conflicting duplicate assignments are quarantined
  and reported as Home Assistant repairs instead of being driven by two zones.
- **Trustworthy travel-end detection.** The end of a cover movement is
  recognised from real state reports. A timeout is never treated as success:
  the rest of that group is stopped (other zones continue).
- **One fixed driving rule inside a synchronized group:**
  - Normal targets between 1 % and 99 % run one cover at a time. Each cover
    must report completion, followed by a 2 s settle pause, before the next
    cover starts.
  - Normal end positions 0 % and 100 % are started with a 2 s spacing between
    starts, without waiting for completion.
  - Safety always takes precedence over both.
- **Removed dispatch mode and pacing selection.** The old dispatch mode and
  pacing options are gone from the UI and translations. Previously stored
  dispatch settings are ignored; no migration is needed.
- **Lifecycle hardening.** Unload, reload and recovery were hardened, hazard
  states are refreshed immediately, and diagnostics references stay
  resolvable across reloads.
- **Diagnostics.** The diagnostics download is bounded by one shared size
  budget with linear-time size accounting (this includes the correction
  already released in v1.1.13), and lifecycle state is now reported.
- **Morning one-shot position** in the shared dispatch pipeline, and a fix for
  a crash when the morning position resolved to `None`.
- **Compatibility.** `smartshading.clear_manual_override` works again on
  current Home Assistant releases (relocated target API, with a fallback for
  older versions). `integration_type` and documentation metadata were aligned
  with the stable line.
- **Tests and CI.** The test suite is now fully tracked in the repository. CI
  runs the stub suite and a suite against a real Home Assistant installation,
  with a gate that fails when a tracked real-HA test file is not collected.

### Notes and limits

- Beta 3 does not yet contain the dynamic percent model planned for Beta 4.
- Existing learning data is preserved; this release adds no new travel-time
  learning.
- Computed positions for radio-controlled (RTS) covers are estimates, not
  physically confirmed motor positions.
- Radio delivery is not guaranteed, and no general Safety reaction time is
  promised.

### Please test

Before installing, take a backup. After installing, check in your own
installation:

1. An intermediate position (1–99 %) with several covers: the driving order
   must be one cover after another.
2. 0 % / 100 % moves: starts are about 2 s apart.
3. Your normal automation.
4. Reloading the integration and downloading the official diagnostics.
5. Safety behaviour, only where it can be tested safely.

## v1.2.0-beta.2.1

**This is a pre-release.** It is a narrow compatibility hotfix on top of
v1.2.0-beta.2's current `develop` state (including in-progress, not yet
finalized Beta 3 work) — not a completed Beta 3 milestone.

- Restored compatibility with current Home Assistant releases: SmartShading
  failed to import at all under Home Assistant 2026.8 with
  `ImportError: cannot import name 'async_extract_referenced_entity_ids'
  from 'homeassistant.helpers.service'` — that function was removed from
  Home Assistant core after being moved to a new
  `homeassistant.helpers.target` module. `smartshading.clear_manual_override`'s
  target resolution now uses the current API on a recent Home Assistant, and
  automatically falls back to the older API on Home Assistant versions
  still within this integration's documented "2024.1+" minimum that predate
  the move — encapsulated in a single small adapter, with no change to
  entity/device/area target resolution behavior on either path.
- Added a regression test that imports the integration against a real,
  installed Home Assistant package rather than only the test suite's
  existing lightweight stubs, specifically so this class of upstream API
  removal is caught in the future.

## v1.2.0-beta.2

**This is a pre-release.** It is intended for testing on suitable Home
Assistant systems, not for production use. Please take a backup before
installing. Feedback and diagnostics/support exports are welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).
Stable users should stay on the current stable release; installing the beta
requires deliberately opting into a pre-release rather than the default
HACS/stable installation.

### Highlights

- Deterministic dispatch ordering and pacing: comfort cover commands are now
  planned and executed through a single, pure dispatch plan (fixed-priority
  sort: fully-open moves before intermediate moves, then a stable per-zone/
  per-cover order) for both sequential/spaced and parallel dispatch modes,
  replacing the previous implicit ordering and fixing a lock-span bug where
  the global dispatch lock was held across the entire completion wait and
  pacing pause instead of only around the dispatch call itself.
- Safety always preempts comfort dispatch, including across cycles: a newly
  arriving safety condition (storm, wind, rain, manual override, absence,
  etc.) now promptly interrupts an already-running comfort dispatch plan —
  mid-pacing-interval, mid-completion-wait, or mid-throttle-wait — in every
  dispatch mode, instead of only being checked at the start of a cycle.
- Fixed several cases where a presence, contact, night/morning-lifecycle, or
  Active Control toggle event could be silently delayed or dropped while a
  comfort dispatch was still in flight, due to Home Assistant's coordinator
  refresh debouncer holding a lock a fresh event needed.
- Corrected a diagnostics field that could report the dispatch subsystem as
  healthy even while real completion timeouts were present elsewhere in the
  same diagnostics output.
- Closed a narrow shutdown race where a just-triggered background save of
  learning data could keep running invisibly to the coordinator's own
  shutdown/unload sequence instead of being tracked and awaited like every
  other background task.
- Hardened the Learning Mode toggle and pending-outcome lifecycle: interrupted
  observations, experiments, and adoptions are now consistently reconciled
  across Learning Mode on/off toggles, coordinator restarts, and window
  removal, with expanded regression coverage for the real persistence
  round-trip (save/restore) of these records.
- Simplified configuration: Cover Dispatch pacing, Manual Override policy, and
  presence absence-delay timing can now be set once as System-wide defaults
  and overridden per zone only where needed, instead of being repeated in
  every zone's configuration. The zone options menu is reorganized into
  grouped submenus. The Manual Override release-strategy choice is presented
  as 4 concepts with sub-choices instead of a flat 7-value list (stored
  configuration format is unchanged).
- Removed the unused, never-triggered "strategy adoption" subsystem and the
  already-unreachable legacy manual-override evaluator; the active
  experiment/adoption (P7/P8) systems are unaffected.
- Reduced repeated-hold noise in the Support Export timeline (a repeated
  identical hold no longer produces one entry per cycle) and made
  explainability/decision-trace/timeline target and influence reporting
  consistent by resolving them from a single shared source instead of three
  independently-drifting implementations.
- Continued expansion of the automated test suite, including new dispatch
  ordering/pacing, cross-cycle safety preemption, event-triggered refresh,
  Learning Mode toggle, and restart-persistence regression tests.

### Upgrade notes

- Existing configurations and learning data are migrated/restored
  automatically; no manual reconfiguration should be required.
- Named Lifecycle Profiles (an alternative Night/Day schedule preset you
  could switch between) have been removed. Whichever schedule was actually
  active on your install is carried over unchanged as the zone's plain
  schedule; any other, inactive stored profiles are not carried over. If you
  used this feature, please verify each zone's Night/Day schedule after
  upgrading.
- If you notice unexpected behavior after upgrading, please save a
  diagnostics or support export before reporting it.
- Returning to the stable release afterward may require restoring from a
  backup if beta-generated data is not compatible with an older stable
  version; no automatic downgrade path to older stored data is guaranteed.

### Notes

No breaking changes to configuration storage are intended in this release;
the configuration UI has been reorganized (see Highlights and Upgrade notes
above).

## v1.2.0-beta.1

**This is a pre-release.** It is intended for testing on suitable Home
Assistant systems, not for production use. Please take a backup before
installing. Feedback and diagnostics/support exports are welcome via
[GitHub Issues](https://github.com/Mikasmarthome/SmartShading/issues).
Stable users should stay on the current stable release; installing the beta
requires deliberately opting into a pre-release rather than the default
HACS/stable installation.

### Highlights

- More robust cover dispatch orchestration: configurable pacing (parallel,
  spaced, or one-after-another) with optional zone batching, and hardened
  task-handle tracking so a dispatch in progress cannot race an unload.
- More deterministic behavior across multiple zones and covers, including
  clearer dispatch-generation guarding against stale in-flight commands.
- Improved manual override strategies and release handling.
- Consolidated multi-objective learning and adaptation: a single composite
  outcome score and a single confidence authority replace several
  previously separate, overlapping computations.
- Expanded explainability and diagnostics: structured decision explanations
  and richer, privacy-safe diagnostic detail.
- Assumed-state confidence and drift handling for covers without reliable
  position feedback (e.g. Somfy RTS) is now fully wired into dispatch
  decisions, persisted across restarts, and exposed in diagnostics.
- Persistence and restore improvements across the learning store and the
  forecast store, including safer handling of malformed or partial restored
  data.
- Reload/unload/task-lifecycle stability: background refresh tasks are now
  tracked and cleanly cancelled on unload instead of racing teardown.
- Continued refinement of Support Export and Research Export.
- Config flow, options flow, and general UX wording improvements.
- Full translation cleanup across all 24 supported languages — no missing,
  orphaned, or untranslated keys remain.
- A broad dead-code and architecture cleanup pass, removing confirmed-unused
  code while documenting deliberately reserved or backward-compatible pieces.
- A large expansion of the automated test suite, including new lifecycle,
  migration, persistence, and release-readiness tests.

### Upgrade notes

- Existing configurations and learning data are migrated/restored
  automatically; no manual reconfiguration should be required.
- If you notice unexpected behavior after upgrading, please save a
  diagnostics or support export before reporting it.
- Returning to the stable release afterward may require restoring from a
  backup if beta-generated data is not compatible with an older stable
  version.

### Notes

No breaking changes to configuration are intended in this release.

## Earlier stable releases (v1.0.0 to v1.1.13)

The notes below summarize the published release descriptions of the earlier
stable releases, which are kept here because the individual GitHub release pages
are being retired. Dates are the publication dates of the GitHub releases.

## v1.1.13 (2026-11-01)

- **Fixed:** downloading the diagnostics could block Home Assistant for a long
  time when the decision and learning histories were large. The size limiting of
  the embedded support and research data removed records one by one and measured
  the whole payload each time, inside the event loop.
- **Fixed:** the size limit of the multi-zone diagnostics now applies to the
  history kept under the individual zones.
- The embedded support and research data share one budget of about 2 MB.
  Overviews, current state, error counters, learning status and metadata are
  always kept; only history lists are shortened, fairly between zones, newest
  records first. The truncation information states what was removed. The data is
  built in small steps and hands control back to Home Assistant between zones,
  and decision histories are no longer embedded twice.
- Stored learning, forecast and history data is only read, never changed. No
  migration or re-setup is required.

## v1.1.12 (2026-10-22)

- **Fixed (issue #4):** rain protection could drive awnings to fully extended
  (HA 100) instead of retracting. Awnings now retract to HA 0. The rain-safe
  target is resolved once, in the internal position convention, and is no longer
  altered by the daytime-minimum or anti-heat-buildup limits.
- **Fixed:** exterior screens are raised (HA 100) instead of lowered in wind and
  storm. This is a visible change in behavior; rain protection keeps raising
  screens.
- Rain has the same safety priority as wind and storm: it overrides an active
  manual override and is not delayed by the startup grace period, the minimum
  action interval or a stale assumed position.
- Rain is evaluated as soon as the rain sensor changes status, not only in the
  periodic cycle. Planned but not yet sent normal commands of the same zone are
  discarded; commands other zones already queued are still sent first.
- Diagnostics: the support export reports the real hardware type, `next_action`
  shows the target that is actually sent for a safety state, and rain protection
  is reported with the reason `RAIN`.
- With Active Control off, safety decisions are recommendations only and no cover
  is moved. Rain protection for roller shutters and venetian blinds is off by
  default and cannot be enabled from the UI. No migration is required.

## v1.1.11 (2026-09-07)

- The integration is declared as a "device" type instead of "helper" in
  `manifest.json`; its entities already declare a real device.
- The README describes the diagnostics download instead of the former export
  files, and the installation from the HACS default store.
- Metadata and documentation only: no migration, no entity or device removal and
  no config-entry change.

## v1.1.10 (2026-08-28)

- HACS stable-conformance fixes: the real Home Assistant minimum version (2024.6.0)
  is declared in `hacs.json` and the README badge, and the integration is
  declared as a "helper" type.
- The Support and Research export data moved out of an unauthenticated file under
  `/config/www/` into the standard, authenticated Home Assistant diagnostics
  download; the export buttons point to that download.
- Fixed a blocking file read on the event loop when building diagnostics.

## v1.1.9 (2026-07-17)

- Debounced fallback-open release after comfort shading and safer manual override
  handling after a timeout release.
- 2-second global dispatch spacing with preserved zone order.
- Clearer support-export debug details, clarified advanced settings and schedule
  wording, and a test-isolation fix for the lifecycle boundary timer tests.

## v1.1.8 (2026-07-10)

- Fixed a case where covers could stay fully open after the morning cycle although
  glare, heat or solar protection had already calculated a lower protective
  target.

## v1.1.7 (2026-07-09)

- Fixed a false manual override detection right after SmartShading dispatched a
  command to a cover without reliable position feedback, such as RTS-style covers
  with delayed or optimistic position updates.

## v1.1.6 (2026-07-09)

- More reliable morning release for windows vented overnight through contact-based
  night handling.
- New optional per-window night position override.
- Richer time context in the Support Export (local time, decision age, time since
  the last dispatch) and improved time bucketing in the Research Export.
- Translation parity restored across all shipped languages, better error
  visibility around forecast handling, storage, exports and dispatch, and more
  regression tests.
- No breaking configuration changes.

## v1.1.5 (2026-07-06)

- A guarded, direction-safe recovery path for behavior modes: absence-only and
  absence-and-schedule windows can recover to open when the internal state says
  open but the reported position is still clearly below open (after a restart,
  reload, upgrade or state/position desynchronization). It can only allow an
  open/release command, never an additional closing command.
- Safety, manual override, night contact handling, rain/wind/storm protection,
  active absence close and nighttime lifecycle guards stay authoritative.
- Recovery diagnostics in recommendation attributes and support exports.

## v1.1.4 (2026-07-05)

- Fixed the absence release after a Home Assistant restart or reload by restoring
  the last runtime shading state, so absence windows release when presence returns.
- Manual overrides: daytime overrides expire after a time-based hold, nighttime
  overrides stay until the morning transition, and safety protection still
  overrides a manual override immediately.
- Manual-override diagnostics in recommendation attributes and support exports.

## v1.1.3 (2026-07-05)

- Fixed an observability crash when NIGHT_VENT was used by Night Contact handling
  and added robust next-action handling for NIGHT_VENT, RAIN_SAFE and unknown
  states, so observability can no longer crash a coordinator refresh.
- Stabilized the comfort movement hold: STRONG_SHADE no longer bypasses it
  unconditionally, fallback/open decisions no longer reset its context, and a
  confirmed solar-sector exit lets covers open again.
- Morning behavior is unchanged; safety, manual override, night handling, Night
  Contact and absence handling remain priority paths.

## v1.1.2 (2026-07-03)

- Added a Comfort Movement Stability Hold: solar, heat and glare comfort decisions
  hold the last dispatched comfort position for 60 minutes before another normal
  comfort movement is sent, preventing rapid switching between evaluators.
- Diagnostics: the `comfort_position_hold` block reason and comfort-hold timing.
- Safety, wind/storm/rain, night/morning behavior, night-contact ventilation,
  absence handling and manual override are exempt from the hold.

## v1.1.1 (2026-07-03)

- Night Contact Option B: repeated open/close/open sequences can immediately
  trigger night ventilation again.
- A stronger exit hysteresis for strong glare reduces flapping between normal and
  strong shading.
- Fixed the support timeline after falling back to open from a strong shading
  state.
- Diagnostics: `measured_solar_may_be_locally_shaded` in recommendation attributes
  and support exports. It is diagnostic only and changes no decision.

## v1.1.0 (2026-07-02)

- Separated Learning Mode and Active Control runtime behavior, and refined
  behavior modes including Absence and Schedule.
- Improved morning release after night or schedule states and presence handling
  after restarts.
- Solar source handling: valid measured solar sensors stay authoritative, forecast
  data only adds a bounded threshold bias, and the normal solar exposure threshold
  was calibrated.
- More conservative Learning Progress reporting, a richer Support Export with a
  critical event timeline, Research Export improvements, and improved command
  filtering and release diagnostics.

## v1.0.0 (2026-06-21)

- First stable release: a local integration that produces per-window shading
  recommendations from sun exposure, weather and solar inputs, comfort goals,
  safety conditions, manual overrides and adaptive learning, and can optionally
  control covers per zone. It observes and recommends until Active Control is
  enabled, and runs entirely locally.
