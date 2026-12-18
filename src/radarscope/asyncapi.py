# ruff: noqa: E501  (a data document: one schema property per line reads better than wrapped dicts)
"""The AsyncAPI 3.0 description of the event stream, served at /api/v1/asyncapi.json.

The control API has its OpenAPI description at /openapi.json (FastAPI writes it). This module
is the same thing for the stream: which channels exist and what each event carries.
"""

from __future__ import annotations

from . import __version__
from .pipeline import SCENES

_NUM = {"type": "number"}
_TRACK = {
    "type": "object",
    "description": "One moving body, followed over frames. Coordinates in metres: x sideways, y away from the radar, z up, origin at the radar.",
    "properties": {
        "id": {"type": "integer", "description": "Stable while the body keeps moving. A body that stops and walks again gets a new id."},
        "x": _NUM, "y": _NUM, "z": _NUM, "vx": _NUM, "vy": _NUM,
        "speed_ms": _NUM, "radial_ms": {**_NUM, "description": "Median radial speed of the body's points. Positive is away from the radar."},
        "range_m": _NUM, "azimuth_deg": _NUM, "z_lo": _NUM, "z_hi": _NUM,
        "points": {"type": "integer"}, "age_s": _NUM,
        "coasting": {"type": "boolean", "description": "True while the track is predicted without a measurement."},
    },
}
_ROTOR_POSE = {
    "type": "object",
    "description": "Present only when the service has a rotor. The pose of the pan rotor at this frame.",
    "properties": {
        "deg": {"type": ["number", "null"], "description": "The firmware's angle; 0 is the hall edge and the pose stored in the scene. Null before homing."},
        "turn_deg": {"type": ["number", "null"], "description": "Turn of the radar counter-clockwise seen from above (sign x deg). Rotate the radar's frame by it before placing points on the plan."},
        "moving": {"type": "boolean", "description": "True from the command until the firmware reports done. Moving frames smear: do not accumulate them."},
        "settled": {"type": "boolean", "description": "Still for at least settle_s after the last move."},
        "home": {"type": "boolean", "description": "Settled at 0 deg. Only these frames feed the room model and the activity journal."},
        "dwell_id": {"type": "integer", "description": "Grows by one at each arrival. A new value starts a new pipeline window, so tracks and still targets restart."},
        "homed": {"type": "boolean"}, "phase": {"enum": ["idle", "homing", "moving", "dwell", "hold", "rest", "paused", "error"]},
    },
}
_DATA = {
    "config": {
        "type": "object",
        "description": "The configuration every later event was made with. Sent at each stream start and first to every new subscriber.",
        "properties": {
            "id": {"type": "string", "description": "Content hash of the radar commands. Events carry it as config_id."},
            "name": {"type": "string"}, "origin": {"enum": ["packaged", "designed", "raw"]},
            "cfg": {"type": "string", "description": "The commands sent to the radar."},
            "derived": {"type": "object", "description": "Range bin, speed bin, frame rate, outputs, labels available, frame-time budget."},
            "mode": {"enum": ["live", "replay"]}, "source": {"type": "string"},
        },
    },
    "frame": {
        "type": "object",
        "description": "One radar frame. High rate: subscribe only when you need the points.",
        "properties": {
            "t": {**_NUM, "description": "Unix time (radar host clock) when the last byte of the frame arrived."},
            "frame_number": {"type": "integer"}, "config_id": {"type": "string"}, "scene": {"enum": list(SCENES)},
            "people": {"type": "integer"},
            "points": {"type": "array", "description": "[x, y, z, radial speed, SNR dB, moving 0|1] per detection.", "items": {"type": "array", "items": _NUM}},
            "tracks": {"type": "array", "items": _TRACK},
            "doppler": {"type": "array", "description": "Per speed bin, summed SNR (dB) of the moving points. Bin k is (k - n/2) x speed_bin_ms.", "items": {"type": "integer"}},
            "service_ms": {"type": ["number", "null"], "description": "Delay inside the service for this frame."},
            "rotor": _ROTOR_POSE,
        },
    },
    "labels": {
        "type": "object",
        "description": "The scene once per second: the event for a consumer that wants labels and not data.",
        "properties": {
            "t": _NUM, "frame_number": {"type": "integer"}, "config_id": {"type": "string"}, "mode": {"enum": ["live", "replay"]},
            "ready": {"type": "boolean", "description": "False in the first seconds of a stream: no still-target decision yet."},
            "scene": {"enum": list(SCENES)},
            "people": {"type": "integer", "description": "Confirmed tracks plus still targets that no track is near. Not validated against a head count."},
            "tracks": {"type": "array", "items": _TRACK},
            "still": {"type": "array", "items": {"type": "object", "properties": {
                "x": _NUM, "y": _NUM, "range_m": _NUM, "azimuth_deg": _NUM, "strength_db": _NUM, "dwell_s": {"type": ["number", "null"]},
                "repeat_per_min": {"type": ["number", "null"], "description": "Rate of a repeating slow motion. A candidate for breathing, not confirmed."},
                "repeat_score": {"type": ["number", "null"]}}}},
            "quality": {"type": "object", "description": "Frame rate, lost frames, the radar's timing and temperature, the service delay."},
            "rotor": _ROTOR_POSE,
        },
    },
    "activity": {
        "type": "object",
        "description": "One entry of the activity journal: a change that the service derived from the frames. "
                       "It describes detections, not identified persons, postures or activities.",
        "properties": {
            "seq": {"type": "integer", "description": "Number of the entry in the journal. It continues across a restart."},
            "t": _NUM, "kind": {"enum": ["occupied", "vacant", "room", "path", "stay_start", "stay_end"]},
            "track": {"type": "integer"}, "room": {"type": ["string", "null"]},
            "came_from": {"description": "path: the place where the track started. room: the room it left."},
            "to": {"type": "object", "description": "path: the place where the track ended (room, piece, label, on, xy)."},
            "at": {"type": "object", "description": "stay: the place (room, piece, label, on, xy in the plan's frame)."},
            "duration_s": _NUM, "length_m": _NUM, "mean_speed_ms": _NUM,
            "line": {"type": "array", "description": "path: [x, y, seconds from its start] in the plan's frame.", "items": {"type": "array", "items": _NUM}},
            "repeat_per_min": {"type": ["number", "null"], "description": "stay_end: median rate of the repeating slow motion. A candidate for breathing."},
            "pose": {"type": "object", "description": "The radar's pose in the plan when the entry was written."},
        },
    },
    "rotor": {
        "type": "object",
        "description": "A change of the pan rotor: connected, boot, start, done, dwell, rest, paused, error, schedule. Opt-in: ask for types=rotor.",
        "properties": {
            **_ROTOR_POSE["properties"],
            "reason": {"type": "string"}, "target_deg": {"type": ["number", "null"]}, "cmd": {"type": ["string", "null"]},
            "mode": {"enum": ["manual", "sectors"]}, "tours": {"type": "integer"},
            "next_move_t": {"type": ["number", "null"], "description": "Unix time of the next planned move, or null."},
            "connected": {"type": "boolean"}, "error": {"type": ["string", "null"]},
        },
    },
    "status": {"type": "object", "description": "Stream state, sent when a stream ends or fails.",
               "properties": {"up": {"type": "boolean"}, "mode": {"type": "string"}, "profile": {"type": "string"}, "error": {"type": ["string", "null"]}}},
}


def document() -> dict:
    messages = {}
    for kind, data in _DATA.items():
        messages[kind] = {
            "name": f"dev.radarscope.{kind}.v1", "title": kind, "summary": data["description"], "contentType": "application/cloudevents+json",
            "payload": {"type": "object", "required": ["specversion", "id", "sequence", "source", "type", "time", "data"], "properties": {
                "specversion": {"const": "1.0"}, "id": {"type": "string"},
                "sequence": {"type": "string", "description": "Grows by one per event. A gap means lost events."},
                "source": {"type": "string"}, "type": {"const": f"dev.radarscope.{kind}.v1"},
                "time": {"type": "string", "format": "date-time"}, "datacontenttype": {"const": "application/json"}, "data": data}},
        }
    return {
        "asyncapi": "3.0.0",
        "info": {"title": "radarscope event stream", "version": __version__,
                 "description": "CloudEvents 1.0 (structured JSON) from one TI IWR6843 radar. The same events on two transports: "
                                "Server-Sent Events and WebSocket. Query `types` selects event types (default: config, labels, status, activity; frame and rotor only on request). "
                                "Reconnect with the last sequence (`Last-Event-ID` header, or `after` on the WebSocket) to get what was missed."},
        "servers": {"sse": {"host": "{host}:8765", "protocol": "http", "variables": {"host": {"default": "monad-radar01.local"}}},
                    "ws": {"host": "{host}:8765", "protocol": "ws", "variables": {"host": {"default": "monad-radar01.local"}}}},
        "channels": {
            "sse": {"address": "/api/v1/events", "servers": [{"$ref": "#/servers/sse"}], "messages": {k: {"$ref": f"#/components/messages/{k}"} for k in _DATA}},
            "ws": {"address": "/api/v1/ws", "servers": [{"$ref": "#/servers/ws"}], "messages": {k: {"$ref": f"#/components/messages/{k}"} for k in _DATA}},
        },
        "operations": {
            "receiveSse": {"action": "receive", "channel": {"$ref": "#/channels/sse"}, "messages": [{"$ref": f"#/channels/sse/messages/{k}"} for k in _DATA]},
            "receiveWs": {"action": "receive", "channel": {"$ref": "#/channels/ws"}, "messages": [{"$ref": f"#/channels/ws/messages/{k}"} for k in _DATA]},
        },
        "components": {"messages": messages},
    }
