# Contributing to SmartShading

Thanks for your interest in SmartShading. This is a community project and
contributions, testing and feedback are all welcome.

SmartShading v1.2.0 is the final planned feature release. The project remains
maintained for reproducible defects, necessary safety corrections and Home
Assistant compatibility; new features are not planned.

## Reporting bugs

Please open a [GitHub Issue](https://github.com/Mikasmarthome/SmartShading/issues)
and include as much of the following as you can:

- Home Assistant version
- SmartShading version
- The relevant part of your configuration (cover type, window orientation,
  selected sensors, behavior mode)
- Relevant log lines (`Settings → System → Logs → smartshading`)
- The **Diagnostics** download of the affected zone, if possible (Settings → Devices & Services →
  SmartShading → the zone entry → Download diagnostics)

Please do **not** post secrets, tokens, access credentials or other private
data. Review logs and exports before sharing them.

## Questions and feedback

For setup or behavior questions, please use
[GitHub Discussions](https://github.com/Mikasmarthome/SmartShading/discussions)
rather than issues. Describe what you expected SmartShading to do and what
happened instead.

## Pull requests

Pull requests are welcome when they address:

- A confirmed defect.
- A necessary safety correction.
- Compatibility with a current Home Assistant release.
- A documentation or translation correction.

New functionality, larger architectural changes or further feature development
are not planned and will generally not be accepted. For anything beyond a small
fix, please open an issue or discussion first so the approach can be agreed
before you invest time.

Please make sure changes:

- Keep all control logic local — no external services or cloud dependencies.
- Follow Home Assistant integration conventions.
- Do not break existing entities, configuration or backward compatibility.
- Stay focused: one logical change per pull request.

## Especially welcome

Reproducible bug reports, hardware compatibility reports, real-world experience
with different cover types, facade orientations, solar, rain and wind sensors
and window-contact setups, translation corrections, and help for other users in
the Discussions.
