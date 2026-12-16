# Signal processing and classification

This page says what the pipeline computes, why, and what was measured. All measurements are from
2026-12-14: one IWR6843LEVM, one living room, one person. Treat every threshold as provisional.

## What the radar gives

The mmWave SDK 3.5 out-of-box demo sends one packet per frame. radarscope uses two parts.

| Part | Content | Resolution in the packaged profiles |
|---|---|---|
| Points | x, y, z, radial speed, SNR per detection | range 4.4 cm, speed 0.81 m/s per Doppler bin |
| Azimuth heatmap | one complex value per range bin and per azimuth virtual antenna (8), zero Doppler | 256 range bins, 8 antennas half a wavelength apart |

The antenna array (IWR6843LEVM user guide, SWRU585): 15° resolution in azimuth, 58° in elevation, field of
view 120° by 80°. The heatmap has no elevation. Only the points carry height.

Axes: x sideways, y distance from the radar, z height relative to the radar. The board must stand upright
with the antenna end up and the receiver row horizontal.

## Profiles

| Profile | Range bins | Speed bin | Frames/s | Sends | Gives |
|---|---|---|---|---|---|
| `presence_8hz` (default) | 128 × 4.4 cm (5.6 m) | 0.126 m/s, ±4 m/s | 8 | points, azimuth heatmap | movers, tracks, still targets, room |
| `presence_5hz` | 256 × 4.4 cm (11.3 m) | 0.81 m/s, ±13 m/s | 5 | points, azimuth heatmap | the same, coarse speed |
| `room_scan` | 256 × 4.4 cm | 0.81 m/s | 5 | points (CFAR 6 dB), azimuth heatmap | room model only |
| `doppler_3hz` | 128 × 4.4 cm | 0.126 m/s | 3.3 | points, range-Doppler heatmap, firmware clutter removal | movers, tracks, the radar's range-speed map |
| `low_latency` | 128 × 4.4 cm | 0.25 m/s | 18 | points, firmware clutter removal | movers, tracks |

**The speed bin comes from the idle time, not only from the loop count.** One Doppler sample is taken per
chirp period of one transmitter: 3 × (idle + ramp). The first profile used a 7 µs idle time, so that period
was 93 µs: a highest speed of 13 m/s and, with 32 loops, a speed bin of 0.81 m/s. No person moves at
13 m/s. `presence_8hz` waits 76 µs between chirps (period 300 µs, highest speed 4 m/s) and uses 64 loops:
the bin is 0.126 m/s. To keep 64 loops in the radar's 768 kB of cube memory, it samples 128 range bins at
half the rate. The bin stays 4.4 cm and the reach falls from 11.3 m to 5.6 m.

Measured on 2026-12-14: the demo reported point speeds in steps of 0.126 m/s (599 frames at a 100 ms
period, 0 lost). At 125 ms through the service: 8.0 frames/s, 0 lost, 44 ms of each frame free.

**One frame must fit its period.** The mmWave SDK user guide says that the demo asserts when the next
frame starts while the current one is still in work. Two profiles halted the board that way, and only the
reset switch recovered it: 20 ms period with 19.5 ms of UART output, and 62.5 ms period with 19 ms chirps
+ 7 ms processing + 46 ms UART. `profile.parse_profile` adds the three parts (the UART part with 150
points per frame) and refuses a profile over 90 % of its period. The most points seen in one frame was 51.

## Step 1: remove Doppler leakage from the points

With firmware clutter removal off, a strong static return leaks into the two Doppler bins beside zero.
The demo then reports it three times at one range: at -0.81, 0 and +0.81 m/s. A moving point within
`leak_range_m` (0.1 m) in range of a static point is dropped.

Measured: two static captures held exactly 6 such points in every frame. The filter removed all of them.

## Step 2: movers, from the points

A point with a speed of at least `point_speed_min` (0.4 m/s) at a range of at least `r_min_m` (0.5 m) is a
moving point. Closer returns are coupling between the transmit and receive antennas. When the last second
holds at least `moving_points_min` (5) moving points, the scene is `moving`. The target position is the
median of those points, in 3D, smoothed with the last position. The points also give the body extent: the
10th to 90th percentile in height and in width. The positions of the last `trail_s` (30 s) are the track.
A jump of more than `track_jump_m` (1.2 m) starts a new track. There is one track: two walkers are not
separated.

Measured, in another profile (100 ms frames, firmware clutter removal on, CFAR 15 dB): a walking person
gave a point beyond 0.5 m in 81 % of frames, a median of 16 moving points per frame. An empty room at CFAR
10 dB gave 5 points in 599 frames. Not measured: a walk in the presence profile itself.

A point counts as moving from 1.5 speed bins, and at most from `point_speed_min`: 0.4 m/s in the 0.81 m/s
profiles, 0.19 m/s in the 0.126 m/s profiles. In the fine profiles the leakage sits at ±0.126 m/s, below
that limit, so it is never a mover. A seated person who moves an arm now gives moving points. The app
labels a track slower than 0.25 m/s "moves in place".

## Step 2b: tracks, from the moving points (`tracker.py`)

1. Drop moving points more than 1.6 m above or below the radar, or outside ±60° of azimuth.
2. Pool the moving points of the last 0.4 s. Group them: two points within 0.6 m on the floor plane are
   one group (single linkage). A group needs 6 points.
3. One measurement per group: the SNR-weighted centre.
4. One Kalman filter per track (state x, y, vx, vy, constant velocity, 3 m/s² process noise, 0.25 m
   measurement noise). Measurements go to tracks nearest first, inside a 1 m gate.
5. A track is reported after 5 hits. Without a measurement its speed is damped by 0.6 per frame, and it is
   removed after 1 s.
6. **Shadow.** A track behind another one within 20° of direction, with at most half of its points, is
   marked `shadow` and is not counted.
7. **Parked.** A track that ends inside the view (0.7 m to 4.7 m, within ±50°) leaves a parked place for
   `parked_s` (45 s), until a track starts within 1 m or a still target appears within 1 m. This keeps
   the count from falling to zero between "stopped walking" and "seen as a still target". The place of a
   still target also becomes a parked place when a motion starts, because the still-target window restarts
   at every motion, also at a small one of a seated person. Measured on one 109 s recording of the evening
   (871 frames, 0 lost, nobody instructed): without this rule the scene was `empty` for 14.8 % of the time
   between movements of a person who stayed in view; with it, 0 %. That the person stayed is what the live
   view showed, not a logged fact.

`people` = tracks that are not shadows + still targets that are not echoes and are farther than 0.8 m from
every track + parked places.

Measured on one capture (60 s, about 18 s of movement, the number of people in the room not recorded):
before the filters of steps 1 and 6 the tracker reported up to 4 tracks at once. The extra tracks had 4 to
6 points against 20 to 45 of the main track. They lay about 1.2 m behind it in the same direction, or 1.6
to 2.7 m above the radar, or behind the radar's plane. A second path by way of a wall or the ceiling fits
all three. With the filters: 123 frames with one track, 55 with two, none with more, and the second track
was the one 1.2 m behind. **Not measured:** two people, and any count against ground truth. The cluster
and Kalman recipe is the published one for point-cloud radar
(Huang 2021, "Indoor Detection and Tracking of People Using mmWave Sensor"); the shadow and parked rules
are this project's own and rest on that one capture.

## Speed over time

Per frame, one row: for each speed bin, the summed SNR of the moving points with that radial speed. The
app stacks the rows of the last 30 s. This is a point-cloud speed picture, not a spectrogram of the raw
signal: it shows only what passed the radar's detector. `doppler_3hz` sends the radar's own range-Doppler
map instead (16.4 kB per frame, so 3.3 frames/s).

## Step 3: still targets, from the heatmap

1. Keep the last `window_s` (24 s) of heatmaps, range bins from `r_min_m` to `r_max_m`.
2. Subtract the mean over time from every range bin and antenna. This removes the static room.
3. Beamform over the 8 antennas (FFT, 64 directions).
4. Keep the band `band_lo_hz` to `band_hi_hz` (0.1 to 0.7 Hz) in slow time. Breathing and small posture
   changes are in this band. Walking is not.
5. Sum the power per cell. Express it in dB over the median of the map.

A cell at least `micro_db` (18 dB) over the median is a still target. The window restarts after the last
mover, and a still target is reported `quiet_s` (4 s) or more after it, when at least `min_window_s` (12 s)
of data exist.

Measured: a seated person at 2.3 m gave 27 to 36 dB over the median in every one-second update of a 103 s
recording. A standing person at 2.2 m was a still target in 95 % of classified frames.

Not measured: an empty room in this profile. The false-alarm rate of this rule is unknown.

### Echoes of a still body

One still person gives more than one still target. Measured on 2026-12-16 (`presence_8hz`, one person in the
room by his own statement, 903 s, 891 updates):

| Still target | Slow-motion power, mean dB over median | Static return, dB over median | In updates |
|---|---|---|---|
| 2.51 m, 13° to 26° | 28.9 | +16.5 | 100 % |
| 3.57 m, −3.6° | 24.1 | +6.8 | 96 % |
| 4.72 m, 0° | 24.6 | −6.6 | 100 % |

- The target at 4.72 m has no static return: nothing reflective stands there, but the motion shows there.
- The targets at 3.57 m and 4.72 m move together: the coherence of their band-passed signals has a median of
  0.83, against 0.24 for the same signals shifted by half a window. Pairs with the target at 2.51 m have 0.38
  against 0.20, so they are not clearly the same signal.
- The repeat rate (19.6 to 20.1 per minute) shows at the far targets, not at the nearest one. The capture of
  14 Dec showed the same: a repeating motion about 1 m behind the strongest target of one seated person.
- The spacing is 1.06 m and 1.15 m. No power is at 1.19 m, so the far targets are not range multiples of a
  near one. The path that makes them is not identified.

Rule (`mark_echoes`, `still_echo_deg` = 35°): going from near to far, a still target that has a nearer still
target within 35° of its direction is an `echo` of that body. An echo is shown, and it is not a person, not
a parked place and not a stay in the journal. When the body shows no repeat rate and its echo does, the body
carries it as `echo_repeat_per_min`.

On that recording the people estimate was 3 in 99 % of the updates without the rule and 1 in 100 % with it
(92 % at 30°). **Limits.** The angle was chosen on this one recording, and the test is on the same
recording. Two still people in one direction within 35° now count as one, and no recording with two people
exists to measure how often that happens. Whether the far targets are echoes of the person or objects
that move by themselves (a fan, a curtain) is not decided: an empty-room recording would decide it.

## Step 4: a repeating motion, from the cell's complex signal

The rate is the lag of the highest autocorrelation peak of the band-limited complex signal of the cell,
for lags between `rate_max_per_min` (40) and `rate_min_per_min` (6). A rate is reported when the peak is at
least `acf_min` (0.7).

The complex signal is used, not its projection onto one axis. At 60 GHz, a chest movement of more than a
quarter wavelength (1.25 mm) turns the signal more than a half circle. A projection folds that motion and
can show twice the true rate. The complex signal repeats with the true period.

The threshold of 0.7: band-limited noise also repeats a little. In the test capture, cells without a
target reached 0.49 to 0.67 at their 99th percentile.

A place that reports a rate keeps it while its peak stays at or above `acf_release` (0.55). Without this
hold band the label flips each second when the peak sits near 0.7.

**Measured: a repeating motion, behind the strongest target.** Three recordings of the same seated person:

| Recording | Strongest still target | Repeating motion |
|---|---|---|
| 36 s | about 2.3 m | 20.1 per minute at 3.35 m, peak 0.78 |
| 103 s | 2.34 to 2.38 m, peak 0.06 to 0.29 | none reached 0.7 |
| 362 s (1,808 frames, 0 lost) | 2.25 m, 35 dB, no rate in any of 350 updates | 21.0 to 22.6 per minute at 3.2 to 3.5 m (22 dB), in 61 % of 337 updates, peak 0.76 |

In the 362 s recording, the rate in 30 s blocks moved between 20.6 and 22.7 per minute. A rate that
drifts fits a breathing body better than a machine. The distance between the two targets, about 1 m, fits a
person who leans back on a couch with the knees toward the radar and the chest farther away. Both points
are reasoning. No breath count, no breath hold and no empty room back them, so the service reports "a
repeating motion" and the app says that it is not confirmed as breathing. The trace and the text follow
the target whose motion repeats best, because it was never the strongest one.

Why the strongest target shows no rate, by reasoning and not by measurement: one frame integrates about
3 ms, limbs move by more than a chest does, and one cell holds a large part of a body.

## Step 5: the angle of the cell, and machines

One range cell holds a static part and a moving part: z = c + a·exp(j·4π·d/λ). The samples lie on an arc
around c. `fit_circle` finds c, and the unwrapped angle around it is the displacement d in mm
(`displacement_mm`, λ = 4.82 mm in `presence_8hz`: 1 mm turns the signal 2.6 rad).

Two uses.

1. **A rate where the complex signal shows none.** `first_period_rate` takes the first autocorrelation
   maximum that reaches 80 % of the highest. A motion with period T has maxima at T, 2T and 3T, and the
   highest is often not the first: the study of 2026-12-16 got 7.0 and 10.5 per minute for a motion of 21.
2. **Machine or body** (`cycle_spread`, `Settings.regular_*`). The cycles of the last 60 s are cut one by one.
   A target is `regular` when the lengths vary by at most 3 % and the heights by at most 6 % of their median
   (1.4826 × MAD), over at least 5 cycles. A regular target is shown and is not a person. The antennas are
   combined with the weights that keep the most moving power (`moving_part`), not with the beam toward the
   target: that beam lost the period in 4 of 7 one-minute windows. A marked place keeps its mark for up to
   120 s without a new verdict, and loses it after 10 verdicts against it.

Measured on 2026-12-16 (7 archive segments, 2 h 10 min, 60 s windows, study
`notebooks/studies/2026-12-16-radar-vital-signs/` of the monad-knowledge repository):

| Motion | Rate per minute | Cycle lengths | Cycle heights | Shape of the IQ samples |
|---|---|---|---|---|
| Object at 1.98 m, near the boresight | 15.0 to 15.1 (period 3.97 s) | 0.6 to 2.3 % | 1 to 5 % | a line with two ends (minor/major axis 0.06 to 0.13) |
| One seated person, returns at 2.3, 3.1, 3.6, 4.1, 4.7 and 4.9 m | 19.4 to 24.0 | 2.3 to 11 % | 5 to 61 % | arcs (0.2 to 0.9) |

Replay of the same segments through the pipeline (7,739 updates): the object is marked in 965 of its 1,664
updates with a rate near 15, other still targets in 101 of 14,352. The people estimate was 2 or more in 25.2 %
of the updates without the rule and in 19.5 % with it. **Limits.** One object and one person, and the limits
were chosen on them. The object is a MacBook (stated by its owner). Which part of it changes state was not measured. The number of people was not recorded, so the
count is not checked against truth. Two movers at one range mix in the antenna weights.

**Heart rate: not detectable in this profile.** In 3,088 body windows of 30 s the highest point of the
phase-difference spectrum between 48 and 150 per minute was a multiple of the breathing rate in 38 %. In the
rest it was spread over the band as evenly as in 1,544 windows of cells without a body. No reference sensor
was used. Published heart rates from 60 GHz radar are from 20 frames/s or more and from 2 m or less.

## The scene

| Scene | Condition | Priority |
|---|---|---|
| `scan` | The running profile is not a classifying profile (`room_scan`) | first |
| `moving` | Step 2 | second |
| `still_breathing` | Step 3 and step 4 | third |
| `still_presence` | Step 3 only | fourth |
| `empty` | Nothing | last |

## The room model

| Layer | Method | Limit |
|---|---|---|
| Image | The heatmap averaged over all frames since the reset (a static return gains 10 log10(N) dB over noise). Per range bin, a Capon beamformer on forward-backward smoothed sub-arrays of 5 antennas, 5 % diagonal loading. | Range by azimuth only. Drawn at the radar's height. |
| Reflectors | Static points grouped by range bin and by angle cell (15° by 30°). A group seen in at least 30 % of the frames, and in at least 25 frames, is one reflector at the group's mean position. | Elevation errors of weak detections reach 2 m and more. |
| Ceiling candidate | A flat surface returns only where the beam meets it at a right angle. For a ceiling that is straight up, so its range is its height above the radar. The candidate is the strongest reflector seen in at least 90 % of the frames that points at least 45° up. | A lamp or a shelf above the radar gives the same return. The reported angle saturates near 60°. |
| Walked | Cells of 0.2 m that held at least 5 moving points. | Needs a person who walks. |
| Dwell | Floor cells of 0.2 m that held a still target for 10 s or more, with the total seconds. | Inherits the unknown false-alarm rate of the still-target rule. |

The model is kept on disk (`<recording dir>/_state/room-<profile>.npz`), one file per profile, because the
profiles detect with different thresholds and their frame shares do not mix.

Measured, 30 s static captures: cells of 10 cm seen in at least half of the frames were 2 at CFAR 15 dB, 12
at 10 dB, 21 at 6 dB and 28 at 6 dB with a second azimuth peak from 20 %. The image and the points agree on
direction within 3° at two strong returns.

Measured, two independent room-scan captures (130 s and 258 s):

- More time adds no reflectors: 54 after 30 s, 47 after 60 s, 48 after 130 s, 50 after 258 s.
- The model repeats. All 26 reflectors seen in at least 90 % of the frames of one capture have a partner
  within 0.15 m in the other (median distance 2.2 cm). Their detections spread 0.35° in azimuth and 0.65°
  in elevation (median standard deviation). This is precision, not accuracy: the angles are not calibrated.
- The ceiling candidate is 1.986 m above the radar in both (three returns between 1.94 and 2.03 m,
  17.5 dB). The other reading of that return, a surface 2 m below the shelf the radar stands on, is not
  possible, so this also supports "z positive is up". Not checked with a tape measure.
- Three of 50 reflectors lie more than 2 m above or below the radar: elevation errors of weak detections.
- Returns at 5.43 m and 7.32 m are close to twice the range of two strong reflectors. They are probably
  double reflections. The model stops at 5 m.

One fixed radar gives distance sharply (4.4 cm) and direction coarsely. The model shows where surfaces are
in distance. It does not show shapes.

## Radar configuration: what changes what

| Lever | Command | Effect | Status |
|---|---|---|---|
| Detection threshold | `cfarCfg ... <dB>` | More static points at a lower threshold, and more noise points | Used: 15 dB to classify, 6 dB to scan |
| Second azimuth peak | `multiObjBeamForming -1 1 <ratio>` | A second direction per range bin | Used in `room_scan` (0.2) |
| Firmware clutter removal | `clutterRemoval -1 <0/1>` | On: only movers, no leakage, heatmap all zeros | Off in both profiles |
| Frame period | `frameCfg ... <ms>` | One frame = chirps + processing + UART (92 kB/s) and must fit the period | A frame that does not fit halts the firmware (two cases) |
| Idle time | `profileCfg 0 60 <idle>` | Sets the highest speed, and with the loops the speed bin | 76 µs in the fine profiles: 0.126 m/s bins |
| Chirp loops | `frameCfg 0 2 <loops>` | Finer speed bins, more gain | 64 loops with 128 range bins (400 kB of the 768 kB cube memory). 64 loops with 256 bins do not fit |
| Samples and rate | `profileCfg ... <samples> <ksps>` | Half the samples at half the rate: the same range bin, half the reach, half the heatmap bytes | 128 at 6.25 Msps in the fine profiles |
| Bandwidth | `profileCfg` slope | Range resolution | 3.4 of 4 GHz is sampled. The designer lowers the slope for a longer reach |
| Range-Doppler heatmap | `guiMonitor` field 6 | The radar's range-speed map, 2 B per cell | `doppler_3hz` |
| Statistics | `guiMonitor` field 7 | Processing and UART time of each frame, and ten temperatures | On in every profile. The app shows them |
| Sub-frames | `advFrameCfg`, `dfeDataOutputMode 3` | Up to four chirp designs in one frame | Not used. The mode cannot change without a reboot of the radar (SDK user guide) |
| Calibration | `compRangeBiasAndRxChanPhase` | Range bias and the phase of each antenna | Identity. It needs a corner reflector at a known distance |
| Other firmware | TI Radar Toolbox | 3D people tracking with target height, vital signs | Needs a reflash with the SOP switches. Not done |
| Position of the radar | none | The only lever that adds cross-range detail (synthetic aperture) | Not available with a fixed radar |
