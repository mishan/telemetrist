# Reading the numbers

What the fields mean once they are on the screen, and the rules that have
held across the sessions so far. Figures given as examples come from GT3
cars; what holds for the car being driven is in its own notes
(`<data_dir>/notes/<car id>.md`), and those win. For a stage, read `rally.md`.

## Positions into meters

The tools do this. Beside every lap fraction a payload carries the
same place in meters past the start line (`at_m` for `pos`, `apex_m` for
`apex_pos`, `brake_point_m`, `from_m`/`to_m` and so on), and a `where`
that says it the way a driver would: "T1, 70 m after turn-in", "T4
braking zone, 90 m before turn-in", "210 m after T6 exit". Each turn
carries `brake_before_turn_in_m` -- negative when the braking starts
after turn-in -- and a brake-point difference between laps comes with
`brake_point_delta_m`. Quote those; they line up with the 50 m and 100 m
boards. Name the corner the way the driver does when you know it.

The `_m` fields are for lining tool outputs up with each other, not for the
driver: nobody at the wheel knows they are 3,335 m into the lap. Say it
from the corner. Where the track ships `data/sections.ini` (Road Atlanta
and the Glen do), turns carry the circuit's `name` and `where` uses it;
the session's T-numbers can drift from the circuit's (Road Atlanta's
session T12 was Turn 10A). `track_corners(meters=..., fractions=...)`
turns any position from a script into the same wording.

`track_length` on the payload says where the length came from: `game` is
AC's own figure, `estimated` is integrated from the speed of recent clean
laps and has been within 0.4% of the game's on every session checked.
With neither there are no meters at all, and `pos × track_length_m` from
a figure you trust is the fallback. One thousandth of position is 4.2 m
at Interlagos, 4.5 m at Kyalami, 5.4 m at Watkins Glen.

## Balance: slip and steering lock

`slip_balance` is front slip minus rear slip. Positive is the front sliding
more. Whole-lap values around +0.2 to +0.4 are normal for a GT3 driven
hard; a single corner at +0.7 or more is a real complaint.

Before calling a corner front-limited, look at `peak_steer_norm` on it. Slow
corners can read +0.8 to +1.1 whenever lock is over about 0.5, and near zero
under 0.35, on the same setup and the same lap; bars and camber then move
nothing. Over 0.5 of lock it is a driving question; under 0.4 it is a setup
one. A fast corner with a high slip balance at 0.3 lock, on every clean lap,
is the car.

`direction` says left or right. Tyre temperatures correlate with it: a
left-hander loads the right-hand tyres.

## Entry phase and spins

`entry_phase` runs from the brake point (or turn-in when the corner is
taken without braking) to the apex. `rotation_deg` over about 150 with a
`yaw_rate_peak_deg_s` over 100 is a spin. Clean corners rotate 15 to 90
degrees at 20 to 45 deg/s.

A common spin shape: brake applied after turn-in on a loaded corner.
`brake_point_pos` later than `entry_pos`, entry-phase rear slip two to four
times front, yaw peak over 100 deg/s, where on the clean laps the braking is
finished before turn-in. Say this first when it is the shape; it is an input,
not a setup property.

Check the contact list before saying any of that. See tools.md group 6.

Throttle on a slippery kerb is another: full throttle at 0.4 lock on a
painted kerb, then the rear goes. One step more TC is the first thing to try,
not dampers.

An excursion on exit with the throttle at 100% and lock still at 0.4 is
an entry overshoot: the car arrived faster than the clean lap at the
brake point, braked deeper, coasted longer on lock, and picked up the
throttle later and with more steering. Compare the speed trace against
the clean lap from 100 m before the brake point.

## Braking and brake bias

`chassis_report`'s braking gives slip per axle under straight-line braking.
Front-to-rear ratio above 1 means the front is nearer its limit, which is
where a GT3 at 60% front bias usually sits (about 1.1). Two points rearward
can bring it just under 1, with a shorter braking distance at the same entry
speed and more entry yaw. Below about 0.9 the rear is doing the stopping and
a second brake input inside the corner becomes dangerous.

Braking distance is measured from the first brake sample over 0.3 to the
last, in meters, with the entry speed beside it. Before advising a later
marker, check that the field brakes later (`field_benchmark`): often it does
not.

## Tyres

Read hot pressures and core temperatures at the end of the lap, all four,
and say which side and which axle. What has held:

- The loaded side of a circuit runs 8 to 12 °C and about a psi hotter.
  Lowering that side's cold pressure to even them out has made both the split
  and the wear worse.
- Rears 3 psi or more under the fronts with the loaded rear the hottest
  tyre on the car wants a psi more in the rear, and it is the first change
  to make at a stop.
- Wear can jump late in a stint with no temperature rise to warn of it.
  `stint_wear` shows it in `trend`: `late_per_lap` well above
  `early_per_lap`, and a positive `change`. Look for it on the longest stint
  there is before a race longer than that.
- Cold tyres explain the first flying lap and nothing after it.

## Fuel

Quote the session's measured rate. At a new circuit, scale a rate from the
car's notes by track length for a first guess. The in-game estimator is
right; a stint arithmetic that counts an out-lap as a full lap is not. One
lap of margin unless `driver.md` says otherwise.

Read `fuel_l` at each lap boundary and difference readings taken at the
same point in the lap. When the tank is at three laps, say pit within two.

## Gearing and aero

`lap_summary`'s `gearing` on the fastest clean lap says whether top gear
reached the limiter. Within 200 rpm of it solo means the limiter in a tow,
which costs little; at the limiter solo means the next ratio up; well short
of it means a shorter one is worth a test.
Over-revs show as one downshift with rpm above the others.

Wing is a planned test, not a race-day change: share of the lap over
1.5 g above 180 km/h against share at full throttle in a straight line
says which way the trade leans; the run comparison's `top_speed_kmh` and
`peak_lat_g` are both in the metric family.

## Run comparisons

Three clean laps a side is the floor; lap time needs five or six to clear
its own noise. Report the mechanism (braking distance, slip ratio, entry
yaw, temperatures) alongside the statistical verdict, and say which
metrics the run was long enough to see. "Within noise" with a `resolution`
larger than the change is "too short". A `corner_lead` alone is where to
look, never a result.

Exclude nothing silently. A warm-up lap in the baseline widens its spread;
say so rather than dropping it.

## Suspension

Render-rate capture is fine for ride height and front load transfer, which
is the quietest channel there is: a rear bar change moves it by a point
against 0.3 of noise. Damper histograms need the 333 Hz worker, which is
single-player only. `chassis_report`'s attitude carries banking and grade
and was useless at the circuits driven so far.

## Contacts, in one paragraph

Over 3 g is not tyres. A car within 10 m at the same instant is a hit.
Nobody near and 15 km/h gone in the instant is a wall. Nobody near, speed
kept, rotating over 90 deg/s is a snap. The rest is a kerb. A hit on the
throttle with the brake arriving after it is the other car's fault; say it
that way.
