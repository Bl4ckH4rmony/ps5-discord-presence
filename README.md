# PS5 Rich Presence

Shows whatever you're playing on a **jailbroken PS5** as your **Discord Rich Presence**
— game name plus cover art. By default, it clears the activity on the home screen.

It runs quietly in the system tray, finds your console on your network, and sends the
**ps5debug-NG** payload for you if it isn't loaded yet. No editing files, no terminal.

---

## For users (just want it working)

**You need:** a jailbroken PS5 on the same Wi-Fi/LAN as your Windows PC, an ELF loader
running on the console, and the Discord desktop app open on the PC. The PC app reads
the current game and publishes the Discord activity; PS5-only operation is not
supported by the current Discord RPC connection.

1. Run **`PS5RichPresence.exe`**.
2. The first time, a small window appears. Type your PS5's IP address — or press
   **Find my PS5** and let it scan — then **Save**.

   *(Your PS5's IP: **Settings → Network → View Connection Status**.)*
3. That's it. It starts with Windows from then on, and the tray icon (bottom-right)
   shows what it's doing.

If Windows Firewall asks, **allow it on private networks** so it can reach the console.

### Tray menu

| Item | What it does |
| --- | --- |
| Status | What Discord is currently showing |
| Change PS5 address… | Re-open the setup window |
| Find my PS5 on the network | Scan the LAN and save the result |
| Diagnostics… | Show paths, payload status and whether the console answers |
| Open log / settings / data folder | Jump straight to those files |
| Start with Windows | Turn the auto-start on or off |
| Quit | Exit (and clear your Discord status) |

### Where things are kept

Nothing is written next to the exe. Everything lives in one folder:

```
%LOCALAPPDATA%\PS5 Rich Presence\
    config.json    your settings
    games.json     cached game names and cover art (safe to delete)
    ps5-titles.tsv cached community title list (downloaded only when needed)
    ps5rpc.log     what the app has been doing
    payloads\      optional — see below
```

### Customising

Edit **`config.json`** from the tray menu (no reinstall needed):

| Key | Default | Meaning |
| --- | --- | --- |
| `console_ip` | `""` | PS5 address. Empty = try to find it automatically. |
| `idle_mode` | `"clear"` | `"clear"` hides the status on the home screen; `"home"` shows a clean home-screen activity. |
| `upload_icons` | `false` | As a fallback, upload the console's `icon0.png` to Catbox if no online cover is available. |
| `poll_seconds` | `5` | How often the console is checked (valid values: 2–300 seconds). |
| `elf_path` | `""` | Force a specific `.elf` payload file. |
| `client_id` | shared | The Discord app the status is posted under. |
| `autostart` | `true` | Start with Windows. Also toggleable from the tray. |

**Newer payload?** Drop the `.elf` into `%LOCALAPPDATA%\PS5 Rich Presence\payloads\`
and it will be used instead of the built-in one.

Invalid `console_ip`, `poll_seconds`, or `autostart` values in `config.json` are
replaced in memory with safe defaults and described in `ps5rpc.log`. The tray's
**Start with Windows** toggle also saves the setting to `config.json`, so the
next launch will not undo the choice.

### Game names and privacy

The app gets the game's official name and cover art from PlayStation's public catalog
using its title ID. It falls back to PlayStation Store metadata, the game's own
`param.json` on the console, the cached public PS5 title list, and an exact Steam title
match if needed. The title list is downloaded from
[andshrew/PlayStation-Titles](https://github.com/andshrew/PlayStation-Titles) only when
a game is still unnamed, cached locally, and refreshed monthly. The title list is MIT
licensed. This download does not send your console's title ID.

Successful names and artwork are cached in `games.json`. If a title still cannot be
identified, Discord shows **“A game”** instead of exposing a title ID. If no cover can
be resolved, Discord uses the configured fallback image. A temporary lookup failure
is retried while the game remains open.

You can add or correct a name in `games.json` from the data folder:

```json
{
  "PPSA12345": {
    "name": "Game name",
    "image": null
  }
}
```

The game's title ID is sent to PlayStation's public catalog to resolve its name and
cover. PlayStation Store and Steam lookups are also online requests. By default,
console artwork stays on your network; turning on `upload_icons` may send the game's
`icon0.png` to Catbox as a fallback if other cover sources fail.

This is a custom Discord Rich Presence, not PlayStation's native Discord integration.
It can approximate the native game's name, cover, PlayStation label, and timer, but
cannot place PlayStation's native platform badge beside the activity name, provide its
**Play** action, or launch the game on the console.

---

## For developers

### Run from source

```bat
pip install -r requirements.txt
python ps5rpc.py
```

Useful flags:

| Flag | Effect |
| --- | --- |
| `--configure` | Open the setup window, then exit |
| `--ip 192.168.0.156` | Use this address once, without saving it |
| `--no-tray` | Run in the foreground without the tray icon (debugging) |
| `--selftest` | Print diagnostics and exit |

### Build the standalone exe

```bat
build.bat
```

That installs the dependencies into a throwaway virtualenv under `%TEMP%`, so your
global Python stays clean, and leaves exactly one artifact:

```
dist\PS5RichPresence.exe
```

The executable runs by itself; recipients need no Python or pip. The bundled
debug payload has separate licensing and source obligations for redistribution;
see [Third-party payload license and source](#third-party-payload-license-and-source).

### Third-party payload license and source

The executable bundles `payloads/ps5debug-NG_v1.3.2.elf`, a PS5 debug payload
licensed under **GNU GPL version 3.0**. Its upstream project and release/source
history are available at [Pharaoh2k/ps5debug-NG](https://github.com/Pharaoh2k/ps5debug-NG)
and [its releases](https://github.com/Pharaoh2k/ps5debug-NG/releases). A copy of
the GPL-3.0 license text is included at [LICENSES/GPL-3.0.txt](./LICENSES/GPL-3.0.txt);
the payload-specific notice and source links are in `payloads/ps5debug-NG-NOTICE.txt`.

This local test build remains a single executable. If you redistribute an
executable containing this payload, accompany it with the included GPL-3.0
license text and provide the complete corresponding source code or another
source offer that complies with GPL-3.0. Do not treat the standalone test
executable as a redistribution package by itself.

### Layout

```
ps5rpc.py               the whole app
payloads/*.elf          payload(s) baked into the exe
assets/icon.ico         exe + installer icon
PS5RichPresence.spec    PyInstaller build definition
build.bat               one-click build
requirements.txt        runtime dependencies
```

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Tray icon says **Console off** | Console asleep/off, wrong IP, or Windows Firewall blocking the app on private networks. |
| **Nothing found** when scanning | The console needs an ELF loader running to be detectable. Start it, then scan again. |
| Shows **A game** instead of a title | The app could not resolve a readable name yet. Check the log for Store/FTP lookup errors, then add a title mapping to `games.json` if needed. The Discord activity will not show the raw title ID. |
| Discord shows nothing | Discord must be running on the same PC. Check the log from the tray menu. |
| Two copies seem to fight | Only one instance can run — quit via the tray menu first. |

The app talks to the console on **TCP 9021** (payload loader) and **TCP 744** (ps5debug-NG),
and reads game metadata over the console's FTP. Nothing is sent anywhere except Discord
and, when `upload_icons` is on, [catbox.moe](https://catbox.moe) for cover art.
