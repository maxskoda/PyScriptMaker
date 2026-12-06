"""Local reflectometry editor. Run with python -B web_prototype/server.py."""
import argparse
import json
import math
import os
import re
import ssl
import stat
import tempfile
from html import escape
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
FIELDS = ("translation", "height_offset", "phi_offset", "psi_offset",
          "footprint", "resolution", "height2_offset", "valve")
DEFAULTS = (400, 0, 0, 0, 60, 0.03, 0, 1)
INSTRUMENTS = {"INTER": 40, "SURF": 180, "PolRef": 40, "OffSpec": 40, "CRISP": 180}


def number(value, label):
    try:
        if isinstance(value, bool):
            raise ValueError
        result = float(value)
        if math.isfinite(result):
            return result
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError(f"{label} must be a finite number")



_DECIMAL = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_PHI_DIFFERENCE = re.compile(rf"({_DECIMAL})\s*-\s*({_DECIMAL})")


def sample_setting(field, value, label):
    if field == "phi_offset" and isinstance(value, str):
        match = _PHI_DIFFERENCE.fullmatch(value.strip())
        if match:
            return number(number(match[1], label) - number(match[2], label), label)
    return number(value, label)

def import_legacy(plan):
    samples = []
    for row in plan["Samples"]:
        if row[0].strip():
            samples.append(dict(zip(("title", *FIELDS), row)))
    actions = []
    for index, entry in enumerate(plan["Action"], 1):
        if set(entry) != {"RunAngles"}:
            raise ValueError(f"Action {index} is unsupported. This prototype imports RunAngles only.")
        fields = {item["label"]: item["value"] for item in entry["RunAngles"]}
        if any(option not in ("", "''") for option in fields.get("Options", [])):
            raise ValueError(f"Action {index} uses RunAngles options this prototype does not support.")
        angles, charges = fields["Angles"], fields["uAmps"]
        if len(angles) != len(charges):
            raise ValueError(f"Action {index} has different numbers of angles and charges.")
        actions.append(dict(sample=fields["Sample"], subtitle=fields["Subtitle"],
                            runs=[dict(angle=a, charge=q) for a, q in zip(angles, charges)]))
    return dict(version=1, instrument="INTER", current="", samples=samples, actions=actions)


def check_shape(plan):
    if plan.get("version") != 1:
        raise ValueError("Unsupported plan version")
    if plan.get("instrument") not in INSTRUMENTS:
        raise ValueError("Choose a supported instrument")
    if not isinstance(plan["samples"], list) or not isinstance(plan["actions"], list):
        raise ValueError("Samples and actions must be lists")
    for sample in plan["samples"]:
        if not isinstance(sample["title"], str):
            raise ValueError("Sample titles must be text")
    for action in plan["actions"]:
        if not isinstance(action["sample"], str) or not isinstance(action["subtitle"], str):
            raise ValueError("Action sample and subtitle must be text")
        if not isinstance(action["runs"], list):
            raise ValueError("Angle and charge pairs must be a list")
        for pair in action["runs"]:
            if not isinstance(pair, dict) or not {"angle", "charge"} <= pair.keys():
                raise ValueError("Each pair needs an angle and charge")


def inspect_plan(plan):
    check_shape(plan)
    rate = INSTRUMENTS[plan["instrument"]]
    if plan.get("current", "") != "":
        rate = number(plan["current"], "Beam current")
    if rate <= 0:
        raise ValueError("Beam current must be positive")
    samples, actions = plan["samples"], plan["actions"]
    if not samples or not actions:
        raise ValueError("Add at least one sample and one action")
    lines = [
        "import sys",
        "",
        r"sys.path.insert(0, r'C:\Instrument\scripts')",
        "from technique.reflectometry import DryRun, SampleGenerator, run_angle",
        "",
        "",
        "def runscript(dry_run=False):",
        "    DryRun.dry_run = dry_run",
        "    samples = SampleGenerator(translation=400.0, height2_offset=0.0,",
        "                              phi_offset=0.0, psi_offset=0.0, height_offset=0.0,",
        "                              resolution=0.03, footprint=60, valve=1,",
        "                              hgaps={'S1HG': 50.0, 'S2HG': 30.0, 'S3HG': 60.0},",
        "                              sample_length=80)",
        "",
    ]
    names = {}
    for index, sample in enumerate(samples, 1):
        title = sample["title"].strip()
        if not title or title in names:
            raise ValueError(f"Sample {index} needs a unique, non-empty title")
        name = names[title] = f"sample_{index}"
        settings = ", ".join(
            f"{field}={sample_setting(field, sample.get(field, default), f'Sample {index} {field}')!r}"
            for field, default in zip(FIELDS, DEFAULTS)
        )
        lines.append(f"    {name} = samples.new_sample(title={title!r}, {settings})")
    durations = []
    for index, action in enumerate(actions, 1):
        name = names.get(action["sample"].strip())
        if name is None:
            raise ValueError(f"Action {index} needs a sample from the table")
        if not action["runs"]:
            raise ValueError(f"Action {index} needs at least one angle and charge")
        lines.extend(["", f"    {name}.subtitle = {action['subtitle']!r}"])
        minutes = 0
        for run in action["runs"]:
            angle = number(run["angle"], f"Action {index} angle")
            charge = number(run["charge"], f"Action {index} charge")
            if not 0 < angle <= 5 or charge <= 0:
                raise ValueError(f"Action {index} needs angles above 0° and at most 5° and positive charges")
            minutes += charge / rate * 60
            lines.append(f"    run_angle({name}, {angle!r}, count_uamps={charge!r})")
        durations.append(minutes)
    lines.extend(["", "    if dry_run:", "        return DryRun.run_time", ""])
    source = "\n".join(lines)
    compile(source, "<export>", "exec")
    total = sum(durations)
    if not math.isfinite(total):
        raise ValueError("Beam current and charges produce an estimate outside the supported range")
    return dict(source=source, durations=durations, minutes=total, rate=rate)


def replace_script(path, source):
    # Compile to check syntax. The editor never executes the script.
    compile(source, str(path), "exec")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pyscriptmaker-",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def script_path(value):
    if not isinstance(value, (str, Path)) or not value or "\0" in str(value):
        raise ValueError("Enter an absolute .py path on this computer.")
    path = Path(value).expanduser()
    if not path.is_absolute() or path.suffix.lower() != ".py":
        raise ValueError("Enter an absolute .py path on this computer.")
    path = path.resolve()
    if path.suffix.lower() != ".py" or not path.parent.is_dir() or (path.exists() and not path.is_file()):
        raise ValueError("Choose a .py file in an existing directory.")
    return path


class Handler(BaseHTTPRequestHandler):
    ibex_script = None
    bridge = None
    local_nicos = None
    playback = None
    queue_test_lock = Lock()

    def send_data(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/":
            page = (ROOT / "index.html").read_bytes()
            if self.local_editor():
                if self.local_nicos is not None:
                    page = page.replace(b' id="queue-nicos-test" hidden', b' id="queue-nicos-test"')
                    page = page.replace(b' id="sample-alignment-status" role="status" hidden',
                                        b' id="sample-alignment-status" role="status"')
                page = page.replace(b' id="ibex-controls" hidden', b' id="ibex-controls"')
                if self.ibex_script is not None:
                    default = escape(str(self.ibex_script), quote=True).encode("utf-8")
                    page = page.replace(b' id="ibex-path" value=""', b' id="ibex-path" value="' + default + b'"')
            self.send_data(200, page, "text/html; charset=utf-8")
        elif route == "/nicos-status":
            self.read_nicos_status()
        elif route == "/nicos-playback":
            self.playback_request()
        else:
            self.send_error(404)

    def read_nicos_status(self):
        if not self.local_editor():
            self.send_data(403, b'{"error":"Open the editor at its loopback address to test NICOS."}',
                           "application/json")
            return
        if self.local_nicos is not None:
            from nicos_bridge import NicosError, nicos_status

            with self.queue_test_lock:
                if self.playback.snapshot()["session_open"]:
                    status, result = 409, {"error": "Use the playback status while a plan is active."}
                else:
                    try:
                        status, result = 200, nicos_status(*self.local_nicos)
                    except NicosError as error:
                        status, result = 502, {"error": str(error)}
            self.send_data(status, json.dumps(result).encode("utf-8"), "application/json")
            return
        if self.bridge is None:
            self.send_data(404, b'{"error":"Start server.py with --nicos-local on NDXINTER, or with --nicos-bridge on NDLINTER1."}',
                           "application/json")
            return
        host, port, token, context = self.bridge
        connection = HTTPSConnection(host, port, context=context, timeout=10)
        try:
            connection.request("GET", "/status", headers={"Authorization": "Bearer " + token})
            response = connection.getresponse()
            payload = json.loads(response.read(65537))
            if not isinstance(payload, dict):
                raise ValueError("Unexpected bridge response")
            if response.status == 200 and type(payload.get("pending_count")) is int:
                status, result = 200, payload
            elif response.status == 401:
                status, result = 502, {"error": "NDXINTER rejected the bridge token."}
            elif response.status == 502 and isinstance(payload.get("error"), str):
                status, result = 502, {"error": payload["error"]}
            else:
                status, result = 502, {"error": "NDXINTER returned an unexpected bridge response."}
        except ssl.SSLCertVerificationError:
            status, result = 502, {"error": "The NDXINTER bridge certificate could not be verified."}
        except (OSError, HTTPException, ValueError):
            status, result = 502, {"error": "Could not retrieve status from the NDXINTER bridge."}
        finally:
            connection.close()
        self.send_data(status, json.dumps(result).encode("utf-8"), "application/json")

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path == "/nicos-queue-test":
            self.queue_nicos_test()
            return
        if url.path == "/nicos-alignment":
            self.read_nicos_alignment()
            return
        if url.path == "/nicos-playback":
            self.playback_request()
            return
        if url.path == "/save-ibex":
            self.save_ibex_script()
            return
        operations = parse_qs(url.query).get("operation", [])
        operation = operations[0] if url.path == "/" and len(operations) == 1 else url.path.lstrip("/")
        if operation not in ("inspect", "import"):
            self.send_data(404, b'{"error":"Unknown operation"}', "application/json")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1_000_000:
                raise ValueError("Plan must be under 1 MB")
            plan = json.loads(self.rfile.read(size), parse_constant=reject_constant)
            if not isinstance(plan, dict):
                raise ValueError("A plan must be a JSON object")
            if operation == "import":
                plan = import_legacy(plan) if "Samples" in plan else plan
                check_shape(plan)
                result = {"plan": plan}
            else:
                result = inspect_plan(plan)
            status = 200
        except ValueError as error:
            status, result = 400, {"error": str(error)}
        except (KeyError, TypeError, AttributeError, IndexError):
            status, result = 400, {"error": "The plan has missing or malformed fields."}
        self.send_data(status, json.dumps(result, allow_nan=False).encode(), "application/json")

    def local_editor(self):
        local_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if self.server.server_port == 80:
            local_hosts.update(("localhost", "127.0.0.1"))
        return self.server.server_address[0] == "127.0.0.1" and self.headers.get("Host") in local_hosts

    def read_nicos_alignment(self):
        host = self.headers.get("Host")
        if not self.local_editor() or self.headers.get("Origin") != f"http://{host}":
            status, result = 403, {"error": "Open the local PyScriptMaker editor on NDXINTER."}
        elif self.local_nicos is None:
            status, result = 404, {"error": "Start server.py with --nicos-local on NDXINTER."}
        elif not self.queue_test_lock.acquire(blocking=False):
            status, result = 409, {"error": "A NICOS queue operation is in progress. Try again when it finishes."}
        else:
            from nicos_bridge import NicosError, nicos_alignment

            try:
                status, result = 200, nicos_alignment(*self.local_nicos)
            except NicosError as error:
                status, result = 502, {"error": str(error)}
            finally:
                self.queue_test_lock.release()
        self.send_data(status, json.dumps(result, allow_nan=False).encode("utf-8"), "application/json")

    def queue_nicos_test(self):
        host = self.headers.get("Host")
        if not self.local_editor() or self.headers.get("Origin") != f"http://{host}":
            status, result = 403, {"error": "Open the editor at its loopback address on NDXINTER."}
        elif self.local_nicos is None:
            status, result = 404, {"error": "Start server.py with --nicos-local on NDXINTER."}
        elif not self.queue_test_lock.acquire(blocking=False):
            status, result = 409, {"error": "A queue test is already in progress."}
        else:
            from nicos_bridge import NicosError, queue_print_test

            try:
                if self.playback.snapshot()["session_open"]:
                    status, result = 409, {"error": "Finish playback before sending the print-only test."}
                else:
                    status, result = 200, queue_print_test(*self.local_nicos)
            except NicosError as error:
                status, result = 502, {"error": str(error)}
            finally:
                self.queue_test_lock.release()
        self.send_data(status, json.dumps(result).encode("utf-8"), "application/json")

    def playback_request(self):
        host = self.headers.get("Host")
        if not self.local_editor() or (self.command == "POST" and self.headers.get("Origin") != f"http://{host}"):
            status, result = 403, {"error": "Open the local PyScriptMaker editor on NDXINTER."}
        elif self.playback is None:
            status, result = 404, {"error": "Start server.py with --nicos-local."}
        else:
            try:
                if self.command == "POST":
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError("Expected a JSON playback command.")
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 1_000_000:
                        raise ValueError("The playback request must be under 1 MB.")
                    body = json.loads(self.rfile.read(size), parse_constant=reject_constant)
                    if not isinstance(body, dict):
                        raise ValueError("Expected a playback command.")
                    with self.queue_test_lock:
                        self.playback.control(body.get("command"), body.get("rows"))
                status, result = 200, self.playback.snapshot()
            except (ValueError, OverflowError) as error:
                status, result = 400, {"error": str(error)}
        self.send_data(status, json.dumps(result, allow_nan=False).encode("utf-8"), "application/json")

    def save_ibex_script(self):
        host = self.headers.get("Host")
        content_type = self.headers.get_content_type()
        if not self.local_editor() or self.headers.get("Origin") != f"http://{host}":
            status, result = 403, {"error": "Open the editor at its local address to save the IBEX script."}
        elif content_type not in ("application/json", "text/x-python"):
            status, result = 415, {"error": "Expected a generated Python script."}
        else:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1_000_000:
                    raise ValueError
                body = self.rfile.read(size)
                if len(body) != size:
                    raise ValueError
            except ValueError:
                status, result = 400, {"error": "Send a complete Python script up to 1 MB."}
            else:
                try:
                    if content_type == "application/json":
                        data = json.loads(body)
                        if not isinstance(data, dict) or not isinstance(data.get("source"), str) or not data["source"]:
                            raise ValueError("Send a generated Python script and its destination.")
                        path = script_path(data.get("path"))
                        source = data["source"].encode("utf-8")
                    elif self.ibex_script is not None:
                        path, source = self.ibex_script, body
                    else:
                        raise ValueError("Enter a destination in the IBEX script path field.")
                    replace_script(path, source)
                    status, result = 200, {"path": str(path)}
                except SyntaxError:
                    status, result = 400, {"error": "The generated Python has a syntax error."}
                except (json.JSONDecodeError, UnicodeError):
                    status, result = 400, {"error": "Send a valid UTF-8 script and destination."}
                except (ValueError, RuntimeError) as error:
                    status, result = 400, {"error": str(error)}
                except OSError as error:
                    status, result = 500, {"error": f"Could not replace the IBEX script. {error.strerror}."}
        self.send_data(status, json.dumps(result).encode(), "application/json")


def reject_constant(value):
    raise ValueError(f"Invalid JSON number: {value}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--ibex-script", type=Path, help="Optional default path for Save to IBEX script")
    nicos = parser.add_mutually_exclusive_group()
    nicos.add_argument("--nicos-bridge", help="HTTPS origin of the read-only bridge on NDXINTER")
    nicos.add_argument("--nicos-local", action="store_true", help="Test NICOS directly on NDXINTER loopback")
    parser.add_argument("--nicos-port", type=int, default=1301, help="Local NICOS command port")
    parser.add_argument("--nicos-ca", help="Optional PEM CA certificate for the bridge")
    args = parser.parse_args()
    if args.nicos_local:
        if args.host not in ("127.0.0.1", "localhost"):
            parser.error("--nicos-local requires a loopback editor address")
        if not 1 <= args.nicos_port <= 65534:
            parser.error("--nicos-port must leave room for the event port directly after it")
        try:
            import nicos_bridge
        except ModuleNotFoundError as error:
            if error.name == "zmq":
                parser.error("--nicos-local requires pyzmq in this Python environment")
            if error.name == "nicos_bridge":
                parser.error("Keep nicos_bridge.py beside server.py to use --nicos-local")
            raise
        user = os.environ.get("PYSCRIPTMAKER_NICOS_USER", "")
        password = os.environ.get("PYSCRIPTMAKER_NICOS_PASSWORD")
        if not user or password is None:
            parser.error("Set PYSCRIPTMAKER_NICOS_USER and PYSCRIPTMAKER_NICOS_PASSWORD.")
        Handler.local_nicos = (args.nicos_port, user, password)
        try:
            from nicos_playback import Playback
        except ModuleNotFoundError as error:
            if error.name == "nicos_playback":
                parser.error("Keep the updated nicos_playback.py beside server.py to use --nicos-local")
            raise

        try:
            Handler.playback = Playback(Handler.local_nicos)
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(f"Cannot open the NICOS playback journal: {error}")
    if args.nicos_bridge:
        if args.host not in ("127.0.0.1", "localhost"):
            parser.error("--nicos-bridge requires a loopback editor address")
        token = os.environ.get("PYSCRIPTMAKER_BRIDGE_TOKEN", "")
        if len(token) < 32 or not token.isascii() or any(not ch.isalnum() and ch not in "-_" for ch in token):
            parser.error("Set the same PYSCRIPTMAKER_BRIDGE_TOKEN used on NDXINTER.")
        try:
            bridge = urlsplit(args.nicos_bridge)
            if (bridge.scheme != "https" or not bridge.hostname or bridge.username is not None
                    or bridge.path not in ("", "/") or bridge.query or bridge.fragment):
                raise ValueError("--nicos-bridge must be an HTTPS origin, such as https://NDXINTER:8767")
            context = ssl.create_default_context(cafile=args.nicos_ca)
            Handler.bridge = (bridge.hostname, bridge.port or 443, token, context)
        except (ValueError, OSError) as error:
            parser.error(str(error))
    if args.ibex_script is not None:
        if args.host not in ("127.0.0.1", "localhost"):
            parser.error("--ibex-script requires a loopback host (127.0.0.1 or localhost)")
        try:
            Handler.ibex_script = script_path(args.ibex_script.expanduser().absolute())
        except (ValueError, RuntimeError, OSError) as error:
            parser.error(str(error))
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        print(f"PyScriptMaker listening on {args.host}:{args.port}", flush=True)
        server.serve_forever()
