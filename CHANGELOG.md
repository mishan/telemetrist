# Changelog

What changed in each release of Telemetrist, formerly assetto-mcp. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/): until 1.0, tools, the database
and the setup files may still change between minor versions.

## [Unreleased]

### Added

- DiRT Rally 2.0, with `TELEMETRIST_SIM=dr2`, from the game's UDP telemetry
  (`extradata=3`): each stage is stored as a timed lap, with speed, inputs,
  gear, rpm, g, wheel spin, position and attitude, and a restart keeps the
  abandoned run unfinished. The game sends no car, stage name, tyre, fuel
  or weather data; a stage is named by its length. `recording --game dr2`
  records its packets.
- The stream overlay has a layout for a rally stage: speed and gear, the
  stage clock with last and best times, distance done, and the road drawn as
  it is driven, over the stored run once there is one. On a stage driven
  before it also shows the next corners as calls, worked out from that run.
- DiRT Rally 2.0's stages and cars go by their names, recognized by a stage's
  length and a car's rev limit, idle speed and gears.
- In DiRT Rally 2.0 a setup's values, read off its screen, are saved with
  `set_session_setup`'s `values`, and `compare_runs` lists what differs
  between two. A run whose gearing or suspension does not match earlier runs
  on its setup is flagged on the pit wall, by `wait_for_lap` and by
  `scripts/watch_laps.py`.
- `set_session_setup` takes the `car` in DiRT Rally 2.0, which reports
  neither it nor the setup; the pit wall has a form for it too. Both stay on every run until
  changed, last and best times are kept per car, and `compare_runs` finds a
  setup's runs over every visit to the stage.
- LapSeer's port reads back one saved setup, so the page can compare its
  answer with the driver's own setup: `GET /lapseer/v1/setup/<car>/<track>/<name>`
  returns the file's text, by the name exactly as the setup list gives it.
  Interface 1.1; `hello` lists it as the feature "setup".
- The port for LapSeer, the lap simulator: 127.0.0.1:9668 serves the data
  its page needs (installed cars and tracks, a car's data files, a
  layout's racing line, legal setup ranges, saved setups), and saves a
  setup through the same checks as `write_setup`, never over an existing
  name. It answers only its own paths, only requests naming it in Host,
  only JSON posts and only names of installed content.
- LapSeer's page itself, at <http://127.0.0.1:9668/lapseer/>.
  `telemetrist-lapseer --update` installs the newest release this
  telemetrist can serve, only when every file matches the release's
  manifest (size and sha256, nothing extra, no path that could leave the
  folder), and keeps the copy it replaces. Only the files the installed
  manifest lists are served. `telemetrist-lapseer --car C --track T` opens
  it on a car and track, `session_check` gives the link for the session's
  car and track, and the pit wall prints it on start.
- Every lap summary says what the gearing did: whether top gear sat on the
  limiter, for how long and where, or how far short of it it peaked.
  `detail="full"` adds each gear's speed at the limiter.
- The in-game app sends the setup screen's own text for each setting, such
  as "17/19" for a gear, so a setting written or listed reads as the screen
  shows it. With it, `lap_summary(detail="full")` prices every gear and
  final-drive setting in km/h at the limiter, from the gearing one lap
  measured.
- `list_rivals` says whether each rival's best laps were driven alone or
  in a tow: "solo", "towed" or "pushed" by a car within 60 m, with the
  typical gap and who it was, the driver's own car included.
- Hot tyre pressures against the tyre file's ideal. The in-game app reads
  PRESSURE_IDEAL for every compound from the car's tyres.ini, through CSP
  so an encrypted data.acd is no obstacle, and the server matches each lap
  to the compound it ran on. `live_snapshot` and the pit wall show each
  wheel's hot pressure, the ideal and the difference; `lap_summary` gives
  the lap's difference; `live_snapshot` and each stint in `stint_wear`
  give the cold change per wheel that would bring the settled hot pressure
  (lap 3 of a stint on) to the ideal, and the cold pressure itself, on the
  setup's steps and inside its range, when the laps' cold pressure was
  measured. It is the tyre file's ideal, not a claim about lap time.
  Needs the updated in-game app.

- `lap_summary` says where each excursion was and how long it lasted
  (`track_limits.at`), and where the car nearly stopped (`stops`).
- The race-engineer skill has a guide to rallying, `references/rally.md`.
- `setup_ranges` takes `fields`, to list only the entries asked about.

### Changed

- `list_setups` is now `read_setup` without a name.
- On a rally stage a place is said in kilometers from the start, and
  `lap_summary` and `compare_laps` list twelve corners unless asked for all.
- The race-engineer skill no longer carries figures from one car and driver;
  those belong in the notes kept for each.

### Fixed

- A request that the pit wall or LapSeer's port refuses always gets its answer.
  Refusing it before its body had arrived could reset the connection, and
  the page saw a dropped connection instead of the reason.
- In DiRT Rally 2.0, `chassis_report` finds locked wheels, and no longer
  reads wheelspin as understeer: the game sends each wheel's speed against
  the car's, which is not the combined slip Assetto Corsa gives.
- `fuel_plan` and `stint_wear` say a game does not send fuel or tyre data,
  rather than advising on Assetto Corsa's terms, and a DiRT Rally 2.0 run is
  no longer reported as never having run wide.
- A place just outside a very short turn no longer reads as thousands of
  meters after its turn-in.
- `write_setup` files the tyre setting under `[TYRES]`, the name setup
  files use, whether it is given as `TYRES` or as the setup screen's
  `COMPOUND`. It used to drop `TYRES` as unknown and write `COMPOUND`,
  which the game ignores.
- When the bridge port is taken, telemetrist now says who holds it instead
  of guessing "an orphaned server": another chat's live server (normal), a
  telemetrist whose client is gone (with the command to stop it, and a
  `session_check` to-do), an older telemetrist, or another program. It
  asks the holder first, since Windows can report the owner as PID 0;
  `/status` now names the server's process and its parent for this.
- Cars that number their gears from first gear had every gear filed one
  off from their setup files: a loaded setup matched none of its files,
  `write_setup` refused top gear, and first gear was limited to second
  gear's range. Gears already stored are renumbered when the server
  updates.

## [0.3.0] - 2026-11-17

assetto-mcp is now Telemetrist, and it reads Automobilista 2 as well as
Assetto Corsa. An install that updates itself keeps working under the old
names; re-run `install-windows.bat` to move Claude Desktop's entry to the
new one. Restart a pit wall or an older server left running across the
update: until then it serves no pit wall, overlay or line map.

### Added

- Automobilista 2, with `TELEMETRIST_SIM=ams2`: laps, the out-lap, corners,
  tyres, fuel and track limits from the game's shared memory, and its
  recordings replay like AC's. Opponents and setup files are not there yet.
- Assetto Corsa laps record each tyre's tread temperature, inner, middle and
  outer, and the camber each wheel runs at. Lap summaries give the spread
  across each tyre and the camber in a straight line and when loaded, and
  `lap_trace` can plot them.
- After an update, the servers in Claude Desktop's other chats restart onto
  the new code by themselves once the game is off track. Another chat's
  session holds an update back only while the game is on track.
- Turns carry the circuit's own number where the track's sections.ini
  settles it: the line map labels them as the circuit does, and tools give
  `circuit_turn` ("Turn 2") beside the session's T-number and the name.
- `session_check` and `apply_update` say when a Claude Desktop config
  still has a pre-rename entry, and that re-running the installer renames it.

### Changed

- The project is now Telemetrist: the package, commands (`telemetrist`,
  `telemetrist-update`, `telemetrist-pit-wall`), `TELEMETRIST_*` settings,
  `~/.telemetrist`, the in-game app and the GitHub repository. The old names
  keep working: `-m assetto_mcp.server` and the `assetto-mcp` commands,
  `ASSETTO_MCP_*` settings, and `~/.assetto-mcp`, which is moved at the
  first start that finds nothing holding it open. See [upgrading](docs/INSTALL.md#upgrading-from-assetto-mcp-or-ac-race-engineer).
- The Windows installer keeps the settings on an existing Claude Desktop
  entry (`env` and anything besides the command), from whichever config
  holds it, instead of writing a bare entry over them. It says what each
  config held before it writes, and backs up an existing one even when it
  is empty.
- A lap left mid-way for the pits (AC's Return to Pits) or the garage
  (AMS2) is kept, marked unfinished, as a crash already was, and so is the
  lap so far when the driver quits to the menus or restarts. They used to
  be lost, or a pit return joined onto the next out-lap.

## [0.2.0] - 2026-10-24

The first tagged release, covering everything since the project began.

### Recording

- Every lap is recorded from Assetto Corsa's shared memory as soon as the
  server starts, including out-laps and the lap that ended in the barrier.
  Each lap is stored with facts about it (out-lap, pitted, off track, scrappy)
  so a lap whose time isn't a lap time can't skew the best-lap numbers.
- An in-game app (Custom Shaders Patch) adds what shared memory lacks:
  opponents' positions and names, the setup on the car, suspension travel,
  and four complaint buttons (understeer, oversteer, braking, traction) that
  mark the moment on track. It also shows the engineer's messages in the
  game.
- Only one copy of the server records, however many chats are open, and a
  recording survives the chat restarting the server.
- The database is kept to a bounded size by thinning old samples; no lap is
  ever deleted.

### Analysis

- Corners are found from the driving itself and named the way the circuit
  names them, with places given in meters and turns rather than fractions of
  a lap.
- Per corner: brake point, entry, minimum and exit speed, balance
  (understeer or oversteer), and how much time it's worth against another lap.
- Time gained and lost against any other lap, by position on track, including
  an opponent's lap timed from their own trace.
- Tyre pressures, temperatures and wear; braking, lockups and body slip;
  damper histograms, ride height and roll balance.
- Contacts inferred from acceleration and opponents' positions, for servers
  that run with damage off.
- A setup change is judged against the driver's own lap-to-lap spread, so a
  good lap isn't mistaken for a better car, and every A/B goes in a setup book
  that plans the next test.
- Fuel per lap measured from the game, and whether the fuel on board reaches
  the flag; position, lap N of M and laps left in a race.

### Setups

- Revised setups are written as files that appear in the in-game setup menu,
  with values snapped to what each setting can actually reach.
- Every lap is stamped with the setup the car was measured on.

### The pit wall

- A live dashboard in the browser: lap time and gap to your best lap,
  position, fuel to the flag, tyres, and the driving-line map, where the
  engineer can put laps, zoom to a turn and add a caption. Click the map and
  type a question, and the engineer gets it.
- On a phone or tablet over the local network, at a secret link with a QR
  code.
- A stream overlay for OBS, with a track map of every car.
- `assetto-mcp-pit-wall` runs the pit wall and the recorder without a chat.
- The lap clock stops when the driver takes the checkered flag.

### The race engineer

- A skill that turns the assistant into a race engineer: the session routine,
  which tool answers which question, how to read the numbers and run an A/B,
  with a spoken channel for live sessions.
- The engineer can restart the server itself, and check for and apply
  updates when the driver says so. Updates follow tested releases by
  default, or each change as soon as it's finished, if the driver asks.

### Install

- A Windows installer that sets up the server, the in-game app and Claude
  Desktop, and a diagnostic report for when something doesn't work.

[Unreleased]: https://github.com/mishan/telemetrist/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/mishan/telemetrist/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/mishan/telemetrist/releases/tag/v0.2.0
