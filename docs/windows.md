# Windows

ToneWatch runs on 64-bit Windows as a background service. You don't need Docker or
Python.

## Install

1. From the [latest release](https://github.com/JustBeanie/tonewatch/releases/latest),
   download `tonewatch-vX.Y.Z-windows-x64.zip` and `SHA256SUMS.txt`.
2. Optional: check the download. Run this in the download folder and compare the
   result with the matching line in `SHA256SUMS.txt`:

    ```powershell
    Get-FileHash -Algorithm SHA256 .\tonewatch-vX.Y.Z-windows-x64.zip
    ```

3. Extract the zip to a folder such as `C:\Program Files\ToneWatch`. Keep all the
   files together, because `tonewatch.exe` needs them.
4. Open PowerShell **as administrator** in that folder and check that it runs:

    ```powershell
    .\tonewatch.exe --version
    ```

## Set a password and start

In the same window, choose a password for the web page, then install and start the
service:

```powershell
[Environment]::SetEnvironmentVariable("TONEWATCH_UI_PASSWORD", "choose-a-long-password", "Machine")
.\tonewatch.exe service install
.\tonewatch.exe service start
```

Open <http://localhost:8099> and sign in with that password. If it isn't accepted,
restart Windows so that the service sees the new setting.

ToneWatch stores a hash of the password. Once you've signed in, remove the readable
copy:

```powershell
[Environment]::SetEnvironmentVariable("TONEWATCH_UI_PASSWORD", $null, "Machine")
```

Next, follow [Get started](start.md#3-add-a-source).

## Add a sound card

!!! note "Use the command line for this in 0.7.0"
    In version 0.7.0 the **Sources** form can't save a sound card.

List your inputs, then add one by its name or number:

```powershell
.\tonewatch.exe devices
$token = (.\tonewatch.exe token show).Trim()
$source = @{ id = "scanner"; name = "Scanner"; type = "soundcard"; device = 1; channel = "mix" }
Invoke-RestMethod http://localhost:8099/api/sources -Method Post `
  -Headers @{ Authorization = "Bearer $token" } `
  -ContentType "application/json" -Body ($source | ConvertTo-Json)
```

## Everyday commands

| To | Run |
| --- | --- |
| Check the service | `.\tonewatch.exe service status` |
| Stop or start it | `.\tonewatch.exe service stop`, `.\tonewatch.exe service start` |
| Show the API token | `.\tonewatch.exe token show` |
| Replace the API token | `.\tonewatch.exe token rotate` |

## Where your data is

Settings, the database, recordings and logs are in `%PROGRAMDATA%\tonewatch`. To use
another folder, set `TONEWATCH_DATA_DIR` before you install the service.

## Open it from another device

ToneWatch only answers on the PC itself by default. To reach it from your network,
set the machine environment variable `TONEWATCH_BIND_HOST` to `0.0.0.0`, restart
Windows, and allow TCP port 8099 in Windows Firewall only for the networks that need
it.

## Secure streams

ToneWatch checks `https` and `rtsps` streams against the Windows certificate store.
If a stream uses a private certificate, add its issuer to that store.

## Uninstall

1. Copy any recordings you want to keep.
2. Run `.\tonewatch.exe service stop`, then `.\tonewatch.exe service uninstall`.
3. Delete the ToneWatch folder. Delete `%PROGRAMDATA%\tonewatch` too if you no longer
   need its settings and recordings.
