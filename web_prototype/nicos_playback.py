"""Dispatch one PyScriptMaker row at a time and track NICOS completion events."""
import json
import math
import time
from threading import Event, Lock, Thread
from uuid import uuid4

import zmq

from nicos_bridge import NicosError, nicos_session


def validate_rows(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Play needs at least one action row.")
    validated = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"Row {index} is invalid.")
        label, source, seconds = (row.get(key) for key in ("label", "source", "seconds"))
        if not isinstance(label, str) or not label.strip() or not isinstance(source, str) or not source.strip():
            raise ValueError(f"Row {index} needs a label and Python source.")
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"Row {index} needs a finite duration estimate.")
        try:
            compile(source, f"<PyScriptMaker row {index}>", "exec")
        except (SyntaxError, ValueError) as error:
            raise ValueError(f"Row {index} has invalid Python: {error}") from error
        validated.append((label, source, seconds))
    if not math.isfinite(sum(row[2] for row in validated)):
        raise ValueError("The plan duration is outside the supported range.")
    return validated


class Playback:
    def __init__(self, nicos_args):
        self.nicos_args = nicos_args
        self.lock = Lock()
        self.wake = Event()
        self.state = "ready"
        self.message = ""
        self.rows = []
        self.active = None
        self.worker = None
        self.daemon = None

    def control(self, command, rows=None):
        with self.lock:
            if command == "play" and self.state == "paused":
                self.state, self.message = "playing", "Resumed."
            elif command == "play" and self.state == "ready":
                run_id = uuid4().hex[:10]
                self.rows = [
                    dict(label=label, source=source, seconds=seconds, remaining=seconds,
                         name=f"PyScriptMaker {run_id} row {index}", state="waiting", id=None)
                    for index, (label, source, seconds) in enumerate(validate_rows(rows), 1)
                ]
                self.state, self.message = "playing", "Connecting to NICOS."
                self.worker = Thread(target=self.run, daemon=True)
                self.worker.start()
            elif command == "pause" and self.state == "playing":
                self.state = "pausing" if self.active is not None else "paused"
                self.message = "Pausing after the dispatched row." if self.active is not None else "Paused."
            elif command == "stop" and self.state in ("playing", "pausing", "paused"):
                self.state = "stopping" if self.active is not None else "stopped"
                self.message = "Stopping after the dispatched row." if self.active is not None else "Stopped."
                self.cancel_waiting()
            elif command == "rewind" and self.state in ("complete", "stopped", "failed", "unconfirmed"):
                if self.worker is not None and self.worker.is_alive():
                    raise ValueError("Wait for the NICOS session to close before rewinding.")
                if self.state == "unconfirmed":
                    try:
                        with nicos_session(*self.nicos_args) as (request, _, _):
                            status = request("getstatus")
                    except NicosError as error:
                        raise ValueError("Could not verify that NICOS is idle before rewinding.") from error
                    if not isinstance(status, dict) or status.get("status") != [-1, -1] or status.get("requests") != []:
                        raise ValueError("NICOS must be idle with an empty queue before rewinding an unconfirmed run.")
                self.rows, self.active, self.daemon = [], None, None
                self.state, self.message = "ready", "Rewound. Play will start from row 1."
            else:
                raise ValueError("That control is unavailable in the current playback state.")
        self.wake.set()

    def cancel_waiting(self):
        for row in self.rows:
            if row["state"] == "waiting":
                row["state"] = "cancelled"

    def snapshot(self):
        with self.lock:
            rows = [{key: row[key] for key in ("label", "seconds", "state", "id")} for row in self.rows]
            remaining = sum(row["remaining"] for row in self.rows
                            if row["state"] in ("waiting", "sending", "queued", "running"))
            busy = self.worker is not None and self.worker.is_alive()
            return {"state": self.state, "message": self.message, "rows": rows,
                    "remaining_seconds": remaining, "daemon": self.daemon,
                    "session_open": busy,
                    "can_rewind": self.state in ("complete", "stopped", "failed", "unconfirmed") and not busy}

    def run(self):
        try:
            with zmq.Context() as context, context.socket(zmq.SUB) as events:
                events.linger = 0
                events.maxmsgsize = 16 * 1024 * 1024
                events.setsockopt(zmq.SUBSCRIBE, b"ALL")
                events.connect(f"tcp://127.0.0.1:{self.nicos_args[0] + 1}")
                with nicos_session(*self.nicos_args) as (request, _, _):
                    # Let the subscription settle before submitting rows that may finish immediately.
                    time.sleep(0.25)
                    self.monitor(request, events)
        except (NicosError, zmq.ZMQError, ValueError) as error:
            with self.lock:
                if self.active is not None:
                    self.active["state"] = "unconfirmed"
                    self.state = "unconfirmed"
                    self.message = f"{error} Check {self.active['name']} in IBEX. No further rows will be sent."
                else:
                    self.state, self.message = "failed", str(error)
                self.cancel_waiting()

    def handle_events(self, events):
        for _ in range(256):
            try:
                frames = events.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                return
            if len(frames) < 3 or frames[1] not in (b"processing", b"done"):
                continue
            try:
                payload = json.loads(frames[2])
            except ValueError:
                continue
            with self.lock:
                row = self.active
                if row is None or not isinstance(payload, dict) or payload.get("reqid") != row["id"]:
                    continue
                if frames[1] == b"processing":
                    row["state"] = "running"
                elif type(payload.get("success")) is bool:
                    row["state"] = "complete" if payload["success"] else "failed"
                    self.active = None
                    if not payload["success"]:
                        self.state, self.message = "failed", f"NICOS reported failure for {row['name']}."
                        self.cancel_waiting()
                    elif self.state == "pausing":
                        self.state, self.message = "paused", "Paused after the dispatched row."
                    elif self.state == "stopping":
                        self.state, self.message = "stopped", "Stopped after the dispatched row."

    def read_status(self, request, now):
        status = request("getstatus")
        if not isinstance(status, dict) or not isinstance(status.get("requests"), list):
            raise NicosError("NICOS did not return the queue status.")
        codes = status.get("status")
        if not isinstance(codes, list) or not codes or type(codes[0]) is not int:
            raise NicosError("NICOS returned an invalid execution state.")
        code = codes[0]
        current = status.get("scriptname", "")
        pending = status["requests"]
        with self.lock:
            self.daemon = dict(code=code, current=current if isinstance(current, str) else "", pending=len(pending))
            row = self.active
            if row is not None:
                if code >= 0 and current == row["name"]:
                    row["state"], row["missing_since"] = "running", None
                    row.setdefault("observed_running", now)
                    eta = status.get("eta")
                    if (isinstance(eta, list) and len(eta) == 2 and eta[0] == 3 and
                            type(eta[1]) in (int, float) and math.isfinite(eta[1]) and eta[1] > 0):
                        row["remaining"] = max(0, eta[1] - time.time())
                    elif code == 0:
                        row["remaining"] = max(0, row["seconds"] - (now - row["observed_running"]))
                elif any(isinstance(item, dict) and item.get("reqid") == row["id"] for item in pending):
                    row["state"], row["missing_since"] = "queued", None
                else:
                    if row.get("missing_since") is None:
                        row["missing_since"] = now
                    elif now - row["missing_since"] > 3:
                        raise NicosError("NICOS did not confirm the dispatched row's outcome.")
            return code == -1 and not pending

    def monitor(self, request, events):
        idle = False
        next_poll = 0
        while True:
            self.handle_events(events)
            now = time.monotonic()
            if now >= next_poll:
                idle = self.read_status(request, now)
                next_poll = now + 0.75
            row = None
            with self.lock:
                if self.state in ("stopped", "failed"):
                    return
                if self.state == "playing" and self.active is None:
                    waiting = next((item for item in self.rows if item["state"] == "waiting"), None)
                    if waiting is None:
                        self.state, self.message = "complete", "All rows completed."
                        return
                    if idle:
                        row = self.active = waiting
                        row["state"] = "sending"
                        self.message = f"Dispatching {row['label']}."
                    else:
                        self.message = "Waiting for NICOS and its queue to become idle."
            if row is not None:
                request_id = request("queue", [row["name"], row["source"]])
                if not isinstance(request_id, str) or not request_id:
                    raise NicosError("NICOS did not return a request ID.")
                with self.lock:
                    row["id"], row["state"] = request_id, "queued"
                    if self.state == "playing":
                        self.message = f"Dispatched {row['label']}."
                idle, next_poll = False, 0
            self.wake.wait(0.1)
            self.wake.clear()
