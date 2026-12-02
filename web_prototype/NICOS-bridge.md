# Test the INTER Script Server connection

The queue display refreshes automatically and shows execution status, the current script and the pending count. **Test NICOS connection** refreshes it on demand. Start IBEX Script Server on NDXINTER first. NICOS should be available there on IPv4 loopback port 1301.

## Local test from the NDXINTER desktop

Start the IBEX Script Server, then open PowerShell in the folder containing all four program files. Use the full path to the Python interpreter from PyDev if Python is missing from the PowerShell PATH. That environment needs `pyzmq`.

Set `PYSCRIPTMAKER_NICOS_USER` and `PYSCRIPTMAKER_NICOS_PASSWORD` in that PowerShell session using the credentials from the earlier local connection test. Then run:

```powershell
& $python -B .\server.py --port 8765 --nicos-local
```

Open `http://127.0.0.1:8765` in the browser on the NDXINTER desktop and click **Test NICOS connection**. This mode uses loopback for both the editor and NICOS and requires neither a bridge token nor PEM files. Keep `nicos_bridge.py` beside `server.py`; the editor imports its NICOS client locally.

## Run a plan from NDXINTER

When running with a simulator or when instrument execution is authorised, start the local editor with queue writes explicitly enabled.

```powershell
& $python -B .\server.py --port 8765 --nicos-local --enable-nicos-queue
```

The command and event ports are normally TCP 1301 and 1302 on loopback. Use the editor from the trusted NDXINTER desktop session. The browser sends generated Python to the local editor, which compiles each row and submits it using the authenticated NICOS protocol-23 connection. Treat the editor and imported plans as you would any IBEX script, including reviewing Python in Options. The NDLINTER1 bridge provides live status over HTTPS.

- **Queue Action rows** snapshots the current INTER plan and sends each action as a named Python request. The next row is held until NICOS confirms completion of the dispatched row and has an idle, empty queue. A SampleLoop stays in a single request. NICOS may start processing as soon as it accepts a row.
- **Pause** lets the dispatched row finish, then holds the remaining rows. **Resume** continues the same snapshot.
- **Stop** lets the dispatched row finish and cancels rows held by PyScriptMaker. It does not send the global NICOS stop command.
- **Rewind** clears the run display after playback ends. Queue Action rows then starts the current editor plan from row 1.
- **Run rows** shows the snapshot, row state and NICOS request IDs. Remaining time combines the active row's NICOS estimate when available with estimates for later rows.

A non-waiting exchange can continue pumping after its script completes. Pause and Stop govern NICOS requests and leave ongoing pump activity under IBEX control.

Playback advances only after the NICOS completion event. A failed or unconfirmed row stops further dispatch. Check IBEX output before deciding to rewind and run again. Refreshing the browser retains playback while the Python server is running. Closing or restarting that server stops further dispatch; a row already accepted by NICOS can still execute.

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
