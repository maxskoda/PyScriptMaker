"""Submit independent NICOS requests and reconcile them with a local journal."""
import json
import math
import os
from pathlib import Path
import tempfile
import time
from threading import Lock, Thread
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



IN_FLIGHT = {"sending", "queued", "running"}
LOCKED = {"sending", "running", "complete", "failed", "unknown"}


def guarded_source(row, predecessor, run_id):
    """Keep later rows from operating the instrument after a raised failure."""
    key = "_pyscriptmaker_" + run_id
    return (
        f"if globals().get({key!r}) != {predecessor!r}:\n"
        "    raise RuntimeError('Previous PyScriptMaker row did not finish successfully')\n"
        + row["source"].rstrip("\n") + "\n"
        + f"print({('PSM_COMPLETE ' + row['name'])!r})\n"
        + f"globals()[{key!r}] = {row['name']!r}\n"
    )


class Playback:
    def __init__(self, nicos_args, journal=None, *, monitor=True):
        self.nicos_args = nicos_args
        self.path = journal or Path.home() / ".pyscriptmaker" / f"nicos-{nicos_args[0]}.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lease = self.path.with_suffix(".lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.lease.seek(0)
                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.lease.close()
            raise ValueError("Another PyScriptMaker server is using the NICOS queue journal.") from error
        self.lock = Lock()
        self.daemon = None
        self.active_eta = None
        self.online = False
        self.message = ""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.mode, self.run_id, self.rows = (data[key] for key in ("mode", "run_id", "rows"))
        except FileNotFoundError:
            self.mode, self.run_id, self.rows = "ready", None, []
        if monitor:
            Thread(target=self.monitor, daemon=True).start()

    def save(self):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(dict(mode=self.mode, run_id=self.run_id, rows=self.rows), stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def new_rows(self, values):
        return [dict(label=label, source=source, seconds=seconds, name=None, id=None, state="held")
                for label, source, seconds in values]

    def queue_held(self, request):
        for index, row in enumerate(self.rows):
            if row["state"] != "held":
                continue
            previous = self.rows[index - 1]["name"] if index else None
            row.update(state="sending", name=f"PyScriptMaker {self.run_id} {index + 1}-{uuid4().hex[:10]}", id=None)
            self.save()
            request_id = request("queue", [row["name"], guarded_source(row, previous, self.run_id)])
            if not isinstance(request_id, str) or not request_id:
                raise NicosError("NICOS did not acknowledge the request ID.")
            row.update(id=request_id, state="queued")
            self.save()

    def read_queue(self, request):
        data = request("getstatus")
        if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
            raise NicosError("NICOS did not return the queue status.")
        codes = data.get("status")
        if not isinstance(codes, list) or not codes or type(codes[0]) is not int:
            raise NicosError("NICOS returned an invalid execution state.")
        self.daemon = dict(code=codes[0], current=data.get("scriptname") or "", pending=len(data["requests"]))
        eta = data.get("eta")
        self.active_eta = (eta[1] if isinstance(eta, list) and len(eta) == 2 and eta[0] == 3
                           and type(eta[1]) in (int, float) and math.isfinite(eta[1]) and eta[1] > 0 else None)
        pending = {item["name"]: item["reqid"] for item in data["requests"] if isinstance(item, dict)
                   and isinstance(item.get("name"), str) and isinstance(item.get("reqid"), str)}
        return pending

    def record_marker(self, message):
        if not isinstance(message, list) or len(message) < 6 or not isinstance(message[3], str):
            return False
        kind, _, name = message[3].strip().partition(" ")
        if kind != "PSM_COMPLETE":
            return False
        for row in self.rows:
            if (row["name"] == name and message[5] and (row["id"] in (None, message[5]))
                    and row["state"] in IN_FLIGHT | {"unknown"}):
                row.update(state="complete", id=message[5])
                return True
        return False

    def reconcile(self, request):
        pending = self.read_queue(request)
        old = [(row["state"], row["id"]) for row in self.rows]
        missing = []
        for row in self.rows:
            if row["state"] not in IN_FLIGHT | {"unknown"}:
                continue
            if self.daemon["code"] >= 0 and self.daemon["current"] == row["name"]:
                row["state"] = "running"
            elif row["name"] in pending:
                row.update(state="queued", id=pending[row["name"]])
            else:
                missing.append(row)
        if missing:
            messages = request("getmessages", [2000])
            if not isinstance(messages, list):
                raise NicosError("NICOS did not return its recent log.")
            for message in messages:
                self.record_marker(message)
            for row in missing:
                if row["state"] in IN_FLIGHT:
                    row["state"] = "unknown"
        if old != [(row["state"], row["id"]) for row in self.rows]:
            self.save()
        self.online = True
        return pending

    def drain_events(self, events):
        changed = False
        for _ in range(256):
            try:
                frames = events.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                break
            if len(frames) < 3 or frames[1] not in (b"processing", b"done", b"blocked"):
                continue
            try:
                payload = json.loads(frames[2])
            except (ValueError, UnicodeError):
                continue
            for row in self.rows:
                if row["state"] not in IN_FLIGHT | {"unknown", "complete"}:
                    continue
                if frames[1] == b"blocked":
                    if isinstance(payload, list) and row["id"] and row["id"] in payload and row["state"] != "complete":
                        row["state"], changed = "cancelled", True
                    continue
                if not isinstance(payload, dict) or payload.get("name") != row["name"]:
                    continue
                request_id = payload.get("reqid")
                if not isinstance(request_id, str) or row["id"] not in (None, request_id):
                    continue
                if frames[1] == b"done" and type(payload.get("success")) is bool:
                    row.update(state="complete" if payload["success"] else "failed", id=request_id)
                    changed = True
                elif frames[1] == b"processing" and row["state"] in IN_FLIGHT | {"unknown"}:
                    row.update(state="running", id=request_id)
                    changed = True
        if changed:
            self.save()

    def monitor(self):
        while True:
            try:
                with zmq.Context() as context, context.socket(zmq.SUB) as events:
                    events.linger = 0
                    events.maxmsgsize = 16 * 1024 * 1024
                    events.setsockopt(zmq.SUBSCRIBE, b"ALL")
                    events.connect(f"tcp://127.0.0.1:{self.nicos_args[0] + 1}")
                    while True:
                        with self.lock:
                            self.drain_events(events)
                            poll = self.needs_status()
                        if poll:
                            try:
                                with nicos_session(*self.nicos_args) as (request, _, _):
                                    while True:
                                        with self.lock:
                                            self.drain_events(events)
                                            if not self.needs_status():
                                                break
                                            self.reconcile(request)
                                        time.sleep(0.75)
                            except NicosError:
                                with self.lock:
                                    self.online = False
                        time.sleep(0.75)
            except (OSError, zmq.ZMQError) as error:
                with self.lock:
                    self.online = False
                    self.message = f"Queue monitor unavailable: {error}"
                time.sleep(2)

    def needs_status(self):
        return bool(self.rows) and (not self.online or any(row["state"] in IN_FLIGHT for row in self.rows))

    def remove_pending(self, request, rows, state):
        # Remove the tail first so no surviving row can bypass its predecessor.
        for row in reversed(rows):
            if row["state"] == "queued":
                pending = self.read_queue(request)
                if pending.get(row["name"]) != row["id"]:
                    raise NicosError("A pending row changed before it could be dequeued.")
                request("unqueue", [row["id"]])
                row["state"] = state
                self.save()
            elif row["state"] == "held" and state == "cancelled":
                row["state"] = state
                self.save()

    def apply(self, request, values):
        comparable = [(row["label"], row["source"], row["seconds"]) for row in self.rows]
        prefix = 0
        for old, new in zip(comparable, values):
            if old != new or self.rows[prefix]["state"] == "cancelled":
                break
            prefix += 1
        tail = self.rows[prefix:]
        if any(row["state"] in LOCKED for row in tail):
            raise ValueError("Keep completed and running rows unchanged. Edit only the pending tail.")
        if any(row["state"] in {"failed", "unknown"} for row in self.rows):
            raise ValueError("Resolve the failed or unknown row in IBEX before replacing the pending tail.")
        if prefix == len(values) == len(comparable):
            self.message = "The queued plan already matches the editor."
            return
        self.remove_pending(request, tail, "cancelled")
        self.rows[prefix:] = self.new_rows(values[prefix:])
        self.save()
        if self.mode == "active":
            self.queue_held(request)
        self.message = "Applied pending changes." if self.mode == "active" else "Updated held rows."

    def control(self, command, rows=None):
        with self.lock:
            state = self.state()
            if command in ("play", "apply") and (command == "apply" or state == "ready"):
                values = validate_rows(rows)
            try:
                with nicos_session(*self.nicos_args) as (request, _, _):
                    self.reconcile(request)
                    state = self.state()
                    self.message = ""
                    if command == "play" and state == "ready":
                        self.mode, self.run_id, self.rows = "active", uuid4().hex, self.new_rows(values)
                        self.save()
                        self.queue_held(request)
                        self.message = "Plan submitted to NICOS."
                    elif command == "play" and state == "paused":
                        self.mode = "active"
                        self.save()
                        self.queue_held(request)
                        self.message = "Held rows submitted to NICOS."
                    elif command in ("pause", "stop") and state in ("playing", "paused", "pausing", "interrupted"):
                        self.mode = "paused" if command == "pause" else "stopped"
                        self.save()
                        self.remove_pending(request, self.rows, "held" if command == "pause" else "cancelled")
                        self.message = "Pending rows held." if command == "pause" else "Pending rows cancelled."
                    elif command == "apply" and state in ("playing", "paused", "pausing"):
                        self.apply(request, values)
                    elif command == "rewind" and state in ("complete", "stopped", "failed", "unconfirmed"):
                        if any(row["state"] in {"queued", "running", "sending"} for row in self.rows):
                            raise ValueError("Some rows are still active in NICOS.")
                        if state == "unconfirmed" and (self.daemon["code"] != -1 or self.daemon["pending"]):
                            raise ValueError("Check the unknown outcomes in IBEX and wait for an idle, empty queue.")
                        self.mode, self.run_id, self.rows = "ready", None, []
                        self.save()
                        self.message = "Rewound. Play will start a new run."
                    else:
                        raise ValueError("That control is unavailable in the current playback state.")
            except (NicosError, OSError) as error:
                self.online = False
                if self.rows:
                    self.mode = "interrupted"
                    try:
                        self.save()
                    except OSError:
                        pass
                self.message = f"{error} Check the NICOS queue before retrying. No automatic resubmission."
                raise ValueError(self.message) from error

    def state(self):
        states = {row["state"] for row in self.rows}
        if states & IN_FLIGHT:
            if self.mode in ("paused", "stopped") and not states & {"queued", "sending"}:
                return "pausing" if self.mode == "paused" else "stopping"
            return "interrupted" if self.mode == "interrupted" else "playing"
        if "unknown" in states:
            return "unconfirmed"
        if "failed" in states:
            return "failed"
        if self.mode == "paused":
            return "paused"
        if self.mode == "interrupted":
            return "interrupted" if "held" in states else "stopped"
        if self.mode == "stopped" or "cancelled" in states:
            return "stopped"
        if "held" in states:
            return "interrupted"
        return "complete" if states else "ready"

    def snapshot(self):
        with self.lock:
            state = self.state()
            messages = {
                "playing": "NICOS owns the submitted rows.",
                "ready": "Ready to submit the plan.",
                "pausing": "Waiting for the running row before pausing.",
                "paused": "Pending rows are held locally.",
                "stopping": "Waiting for the running row to finish.",
                "complete": "All rows completed.",
                "failed": "A row failed. Check the IBEX output.",
                "unconfirmed": "A row outcome is unknown. Check the IBEX output before starting another run.",
                "interrupted": "Queue change interrupted. Review the run rows and NICOS queue.",
                "stopped": "Run stopped.",
            }
            message = messages[state]
            if self.message and state != "complete":
                message += " " + self.message
            if self.rows and not self.online:
                message += " NICOS status is unconfirmed."
            rows = [{key: row[key] for key in ("label", "seconds", "state", "id")} for row in self.rows]
            remaining = sum(
                max(0, self.active_eta - time.time())
                if (self.online and self.active_eta is not None and row["state"] == "running"
                    and row["name"] == self.daemon["current"])
                else row["seconds"]
                for row in self.rows if row["state"] in IN_FLIGHT | {"held"}
            )
            return dict(state=state, message=message, rows=rows, remaining_seconds=remaining, daemon=self.daemon,
                        online=self.online, session_open=state not in ("ready", "complete", "stopped"),
                        can_rewind=self.online and state in ("complete", "stopped", "failed", "unconfirmed"))
