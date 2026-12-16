-- The tables that radarscope pushes its activity journal into (pgsink.py).
--
-- Needs PostgreSQL with PostGIS and MobilityDB, and the SRID that the floor's
-- geometries use (900010 in monad_gis: a local Cartesian frame in centimetres,
-- no projection). radarscope runs none of this: the owner of the database
-- applies it (in monad_gis: alembic revision c8d9e0f1a2b3, which holds the same
-- statements). Print this file with `radarscope db-schema`.
--
-- radar_event   every journal entry, as it is in the journal. The primary key
--               (source, seq) makes a push idempotent.
-- radar_path    one row per `path` entry: the walk as a tgeompoint.
-- radar_stay    one row per `stay_end` entry: the place and the time span.
--
-- The rows are detections of one radar. A path is a track of the tracker and
-- can be an echo. No row says who a body is.

CREATE SCHEMA IF NOT EXISTS trajectory;

CREATE TABLE trajectory.radar_event (
    source text NOT NULL,
    seq bigint NOT NULL CHECK (seq > 0),
    t timestamptz NOT NULL,
    kind text NOT NULL CHECK (kind IN ('occupied', 'vacant', 'room', 'path', 'stay_start', 'stay_end')),
    floor text,
    body jsonb NOT NULL,
    -- true: the typed row of this entry was refused by the database (the reason is in the service log)
    rejected boolean NOT NULL DEFAULT false,
    loaded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, seq)
);
CREATE INDEX radar_event_time ON trajectory.radar_event (source, t);

CREATE TABLE trajectory.radar_path (
    source text NOT NULL,
    seq bigint NOT NULL,
    floor text,
    track integer NOT NULL,
    started timestamptz NOT NULL,
    ended timestamptz NOT NULL,
    duration_s double precision NOT NULL,
    length_m double precision NOT NULL,
    mean_speed_ms double precision NOT NULL,
    rooms text[] NOT NULL,
    from_room text,
    from_piece text,
    to_room text,
    to_piece text,
    -- height span of the body's points against the radar, metres. Coarse: 58 degrees of elevation resolution.
    height_lo_m double precision,
    height_hi_m double precision,
    -- the radar's pose in the plan when the walk was written: needed to move the walk after a pose correction
    pose jsonb NOT NULL,
    trip tgeompoint NOT NULL,
    PRIMARY KEY (source, seq),
    FOREIGN KEY (source, seq) REFERENCES trajectory.radar_event (source, seq) ON DELETE CASCADE,
    CHECK (ended >= started),
    CHECK (ST_SRID(trajectory(trip)) = 900010)
);
CREATE INDEX radar_path_time ON trajectory.radar_path (floor, started);

CREATE TABLE trajectory.radar_stay (
    source text NOT NULL,
    seq bigint NOT NULL,
    floor text,
    period tstzspan NOT NULL,
    duration_s double precision NOT NULL,
    room text,
    piece text,
    label text,
    on_piece boolean NOT NULL,
    position geometry(Point, 900010) NOT NULL,
    arrived_by integer,
    -- median rate of the repeating slow motion. A candidate for breathing, not confirmed.
    repeat_per_min double precision,
    repeat_share double precision,
    strength_db double precision,
    pose jsonb NOT NULL,
    PRIMARY KEY (source, seq),
    FOREIGN KEY (source, seq) REFERENCES trajectory.radar_event (source, seq) ON DELETE CASCADE
);
CREATE INDEX radar_stay_time ON trajectory.radar_stay (floor, period);

COMMENT ON TABLE trajectory.radar_event IS 'radarscope activity journal, one row per entry. Detections of one radar, not identified persons.';
COMMENT ON TABLE trajectory.radar_path IS 'radarscope walks: one tgeompoint per tracker track, in the floor frame (SRID 900010, cm). A track can be an echo.';
COMMENT ON TABLE trajectory.radar_stay IS 'radarscope stays: a still target that held one place. Not a posture and not an activity.';
