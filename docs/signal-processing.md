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

Not measured: an empty room in this profile. The false-alarm rate of this rule is unknown. A second, weaker
still target appeared 0.7 to 1 m behind the seated person. Its cause is unknown.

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
| Frame period | `frameCfg ... <ms>` | Limited by the UART: 92 kB/s. A heatmap frame is about 8.7 kB | 200 ms. Under 33 ms halts the firmware |
| Chirp loops | `frameCfg 0 2 <loops>` | Finer speed bins, more gain | Not tried: 64 loops need 786 kB for the radar cube, the size of the L3 memory (by calculation) |
| Bandwidth | `profileCfg` slope and samples | Range resolution | 3.4 of 4 GHz is already sampled |
| Position of the radar | none | The only lever that adds cross-range detail (synthetic aperture) | Not available with a fixed radar |
