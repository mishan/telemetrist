# Rallying: a stage instead of a lap

For DiRT Rally 2.0. A stage is stored as one lap, timed by the game, and each
visit to a stage is its own session. There is no field, no fuel, no pit
stop, no tyre reading and no setup file, so most of the circuit routine does
not apply.

## What the game sends, and what it does not

It sends speed, pedals, steering, gear, rpm, each wheel's speed, g, position,
attitude and suspension travel. A stage is recognized by its length and a car
by its rev limit, idle speed and gears; a pair the figures cannot part comes
as "A or B" -- ask which.

It does not send the setup, tyres, wear, fuel, weather, damage, the
handbrake, the co-driver's notes or anyone else's times. Tools that need one
of those answer `unsupported`. Say so in a sentence and move on; do not
estimate it.

## The routine

1. `session_check`, then ask who is driving and which setup is on the car.
   `set_session_setup(setup_name, car="(Ann)")` keeps each driver's times
   apart. Both stay on every run until changed; the setup name is cleared when
   the car changes, so ask again after a swap. The recognized car wins over
   the name given, except where two share their figures: pass the right one of
   "A or B" as `car`. With a `session_id`, `car` names a stored session's car,
   once; ask the driver which.
2. A picture of each setup screen: read the values off it and save them with
   `values`, one page at a time. Ask about any number you cannot read.
3. Watch the runs with `scripts/watch_laps.py`, or `wait_for_lap`. A restart
   stores the abandoned run as unfinished; it is not a result.
4. After each finished run, a short read, as below.
5. `setup_mismatch` on a run: its gearing or ride height is not what the
   setup's first run had. Ask what was changed. Dampers, bars, alignment,
   brakes and differential never show, so no mismatch is not proof.

## Reading a run

- **The time**, and against what: the same stage, the same driver, best
  first. A first run is the time to beat, and is judged against nothing.
- **Where it was lost.** `lap_summary`'s `stops` is the list: where the car
  nearly stopped, and for how long. On an unfamiliar stage they are worth more
  than every corner put together. Several close together is a car stuck or
  turning round.
- **Against the last run**, `compare_laps` with `view="along_lap"`: which
  kilometers gained and which gave it back. A different car is a fair
  comparison of where, and not of which car is faster: the second run also
  knows the road.
- **What to do next time**, one thing, placed.

Say places in kilometers from the start ("the stop at 5.0 km"). A stage has
dozens of numbered turns and nobody knows them by number.

## Reading the numbers on a loose surface

- Slip is a wheel's speed against the car's: above 0 it spins, below 0 it is
  slower than the road, -1 is locked. It says nothing about which axle slides
  in a corner, so there is no slip balance; `body_slip_peak_deg` is the figure
  for how sideways the car is.
- `chassis_report` "braking" counts locked wheels. Locking on gravel is
  ordinary, and a locked wheel digs in; it is a finding when one axle locks
  far more than the other, or it runs on into the corner. The handbrake locks
  the rears too and looks the same.
- Body slip of 10 to 30 degrees is driving, not a mistake. Look for the ones
  followed by a stop.
- Calls on the overlay come from the quickest finished run of the stage, in
  any car. On a first run there are none.

## Setup changes

One stage is one sample, and learning the road is worth more than any
setup change, so a quicker second run is evidence of nothing. To test one,
drive a stage already known, and return to the first setup at the end
(A, B, A). Say plainly when a difference is within what learning gives.
