# Test the INTER Script Server connection

The test reads NICOS status and the number of pending requests. It never queues a script. Start IBEX Script Server on NDXINTER first. NICOS should be available there on IPv4 loopback port 1301.

## Local test from the NDXINTER desktop

Start the IBEX Script Server, then open PowerShell in the folder containing all four program files. Use the full path to the Python interpreter from PyDev if Python is missing from the PowerShell PATH. That environment needs `pyzmq`.

Set `PYSCRIPTMAKER_NICOS_USER` and `PYSCRIPTMAKER_NICOS_PASSWORD` in that PowerShell session using the credentials from the earlier local connection test. Then run:

```powershell
& $python -B .\server.py --port 8765 --nicos-local
```

Open `http://127.0.0.1:8765` in the browser on the NDXINTER desktop and click **Test NICOS connection**. This mode uses loopback for both the editor and NICOS and requires neither a bridge token nor PEM files. Keep `nicos_bridge.py` beside `server.py`; the editor imports its NICOS client locally.

After connecting, click **Queue two test messages** to submit two print-only requests. Check the IBEX Script Server output for the matching test ID and the messages marked 1/2 and 2/2. This test does not alter instrument settings.

## Run a plan from NDXINTER

Keep `nicos_playback.py` beside the other program files. Start with `--nicos-local` to enable the buttons in **NICOS playback**. The local NICOS event port immediately follows its command port (normally TCP 1302 if the command port is 1301).

- **Play** submits the current plan as separate named NICOS requests, one per action row. A SampleLoop stays in a single request. NICOS can keep running accepted rows after PyScriptMaker exits.
- **Run rows** shows each request's state and ID. PyScriptMaker keeps a local journal under `~/.pyscriptmaker`, keyed by the NICOS command port. On restart it queries NICOS for running and pending rows, and checks its recent log for completion markers. Rows with insufficient evidence show **Unknown**.
- To change pending rows, edit the NR Script and click **Apply queue changes**. Keep the running and completed prefix unchanged. PyScriptMaker retains the unchanged queue prefix, removes the affected pending tail by request ID, and appends the replacement in order. Other operators' requests stay in the queue and may run before the replacement. If a row starts during the edit or a request is unconfirmed, check IBEX before retrying.
- **Pause** dequeues this plan's pending rows and holds them locally. The running row can finish. **Play (resume)** submits the held rows again. **Stop** cancels this plan's pending rows while letting the running row finish. **Rewind** clears the run display so Play can submit a new plan from row 1.

Each generated request checks that its predecessor returned normally before executing instrument commands. A pump started with `wait=False` can still be running after its script returns. The existing workflow timing checks still apply. The journal stores one run per NICOS command port and does not resubmit anything on restart. A partially acknowledged submission needs review in IBEX.

## Remote test from NDLINTER1

## NDXINTER

1. Use an approved Python installation with `pyzmq`. The bridge uses a TLS certificate with the hostname that NDLINTER1 will connect to, such as NDXINTER or its full DNS name.
2. In the bridge process environment, set `PYSCRIPTMAKER_NICOS_USER` and `PYSCRIPTMAKER_NICOS_PASSWORD` to the approved NICOS credentials. Set `PYSCRIPTMAKER_BRIDGE_TOKEN` to a shared, randomly generated URL-safe token of at least 32 characters. Use a trusted channel to provision the token on NDLINTER1.
3. Run the command from the folder containing the downloaded files. Replace the binding address and certificate paths. The bridge defaults to loopback when you omit `--host`.

```powershell
python -B nicos_bridge.py --host "<NDXINTER interface IPv4>" --port 8767 --cert "C:\path\bridge-cert.pem" --key "C:\path\bridge-key.pem"
```

Allow NDLINTER1 to reach TCP 8767 through the approved firewall configuration. NICOS ports 1301 and 1302 stay on loopback.

## NDLINTER1

Set `PYSCRIPTMAKER_BRIDGE_TOKEN` in the editor server's environment to the same token. The NICOS credentials and TLS private key stay on NDXINTER. Run the editor from the downloaded folder:

```powershell
python -B server.py --port 8765 --nicos-bridge "https://NDXINTER:8767" --nicos-ca "C:\path\issuer-ca.pem"
```

Use the hostname from the bridge certificate. Omit `--nicos-ca` if the certificate chain is already trusted by the Python installation on NDLINTER1.

Open `http://127.0.0.1:8765` on NDLINTER1 and click **Test NICOS connection**. Compare the reported mode and pending count with the IBEX Script Server view on NDXINTER. An idle, empty queue should read **Idle · 0 pending**. The editor reports distinct errors for an untrusted certificate, a rejected bridge token, and an unresponsive or incompatible NICOS daemon.

The bridge expects the protocol 23 JSON banner and the loopback login method observed in the INTER test. It returns status, version, mode, and pending count. A successful connection test verifies the queue connection. Instrument control is a separate test.

## Build a plan from Conditions

1. Open **Conditions** and set any known initial contrast in **Starting solvents**.
2. Add measurement conditions in run order. A blank contrast keeps the last planned solvent. A blank bath field leaves the setpoint unchanged. For each angle, choose seconds or µAh; use the expandable fields for exchange flow, volume, wait, and options.
3. Use **Copy conditions to other samples** to append the same group of conditions for selected samples.
4. Click **Preview action sequence** to review the generated actions and timing. When you click **Replace action list**, it replaces the editable NR Script rows. Conditions stay in the plan and are saved in the draft and JSON.

The generator adds an exchange when the requested contrast differs from the planned contrast, including when the starting solvent is unknown. It adds a Julabo setpoint action when the requested bath temperature changes. The time estimate excludes bath stabilisation.

On INTER, **Overlap exchanges with other samples** allows the preview to alternate between samples by pairing a ready measurement with another sample’s non-waiting exchange. The measurement goes immediately after the exchange when it is estimated to last strictly longer than the pump time (volume ÷ flow). The optimiser preserves the order of measurements for each sample, requires independent valve numbers, and never crosses a bath setpoint change. Where a suitable measurement is unavailable, the exchange waits. The preview shows both estimates. Charge-based counts use the selected beam current, and the generated sequence relies on those estimates without checking pump readback.

## Build a graphical workflow

Open **Workflow** and add actions to each sample lane. The cards run left to right within their lane. Drag a card by its handle or use its arrow buttons to change the order. Use a new phase to create a hard boundary before shared setup and sample actions. Shared setup runs before the sample lanes in its phase.

Use **InjectProtein** for a solution delivered through Syringe 1 or 2. The label describes the contents in the workflow and the syringe selection is passed to IBEX. Set flow and volume for the installed syringe and sample. The injection waits for completion. Use **Incubate** for a timed hold, and add **ContrastChange** and measurement cards for as many contrasts as required. Incubation adds its full duration to the plan.

On INTER, opt in to exchange overlap to schedule a contrast pump from **Inject** or **ContrastChange** during a longer **RunAngles** measurement on another valve. **Preview schedule** shows the action order, timing and estimated time saved compared with sequential execution. **Replace action list** copies the reviewed sequence into **NR Script**. The diagram is saved with the plan. **Import saved conditions** copies older Conditions plans into the diagram, and the legacy editor is available below it.

## Capture sample alignment on INTER

After manually aligning the sample and letting the axes settle, click **Read alignment** in the matching Sample table row. Start the editor on NDXINTER with `--nicos-local` and wait for an idle, empty NICOS queue. The button reads `HEIGHT`, `PSI`, `PHI`, and `THETA` without moving any axes. It fills Height and Psi offset from their readbacks and Phi offset as `PHI - THETA`. The row selection identifies where to store the result. Verify that the selected sample is physically in the aligned position before reading.

You can also enter a Phi offset directly or as a difference, such as `0.723-0.7`.
