# SmartShading v1.2.1

SmartShading 1.2.1 is a stable maintenance release with seventy fixes. It adds no
features, settings or entities, and safety thresholds are unchanged.

## Fixed

- **Glare shading after a restart waits for the solar sensor.** If a configured
  solar sensor had not reported yet, the weather estimate alone could start glare
  shading shortly after a restart. Glare now waits for the first sensor value; the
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
  night time and a morning by sun elevation below 0 degrees, such as "Dawn", the time until
  sunrise was read as night again, in normal operation and after a reload, so the
  window opened only at sunrise or at the stored morning time. A sun that is
  still setting after midnight does not start the morning.
  **Covers can now open earlier than before:** with a morning at -6 degrees or -12 degrees and a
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
- **Diagnostics: `safety_holds.latched` counts active holds only**, no longer every
  evaluated window.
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

## Known limitations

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

## Before you upgrade

- Requires Home Assistant 2026.8.0 or newer (unchanged since 1.2.0).
- Take a full Home Assistant backup first.
- When you upgrade from v1.1.x, read the upgrade notes of v1.2.0 in the
  [CHANGELOG](https://github.com/Mikasmarthome/SmartShading/blob/v1.2.1/docs/changelog.md)
  first. They still apply, above all: check the hardware type of every window
  before you enable Active Control.
- SmartShading cannot guarantee the physical safety of your hardware and must not
  be your only wind protection.

## Installation

1. In HACS, open SmartShading and choose **Update** (or **Download** for a new
   installation).
2. Restart Home Assistant.

Manual installation: copy `custom_components/smartshading` from the `v1.2.1`
source archive into your configuration and restart.

## Validation

- 6703 tests passed (6 skipped) in the complete stub suite, with deprecation
  warnings treated as errors.
- 1058 tests against a real Home Assistant core passed, on Home Assistant 2026.8.0,
  2026.8.1 and 2026.12.4. On 2026.12.4 SmartShading caused no deprecation warnings.
- The maintainer runs v1.2.0 on Home Assistant 2026.12.3 without issues; v1.2.1
  itself has not been run there.
- **Not validated on physical hardware.** The automated tests are not tests on
  physical devices.

## Feedback

Please open a [GitHub issue](https://github.com/Mikasmarthome/SmartShading/issues)
with the steps to reproduce, your Home Assistant version, the cover type, a
**Diagnostics** download of the affected zone and the relevant log lines.
