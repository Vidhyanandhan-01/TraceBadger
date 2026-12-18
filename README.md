# TraceBadger

ECE 453 Lab Tools v4.

A desktop app for the laser PC with the same UW-red design as the web page. The window is drawn with web technology through pywebview (Microsoft Edge WebView2, built into Windows 10 and 11). **All the processing is Python**: the same verified code as v3.

| Tab | What it does |
|---|---|
| **1 Gerber to 70 × 70 images** | Open the Altium Gerbers or a .zip. The preview shows the board as it sits in the machine (back at the top). Switch **Top/Bottom** and **Pass A/B** instantly, click the board to choose the laser area, then **Save images to folder…** for ComMarker Studio. |
| **2 Jig calibrator** | Password protected: ask the lab admin. It stays unlocked until the app is closed. Type the 12 vernier readings from calibration plate v4. You see the field centre, the checks, a drawing of the plate and the jig, and **Save jig STL…**. |
| **3 Laser** | Burn directly over USB. The steps are: check the connection, choose a test square or a board image, set the laser, then dry run, fire or abort. |

The v1 web page is still the verified fallback. v4 produces the same files: the 4 ViaGrid images match it apart from 2 edge pixels, and the jig STLs are byte-for-byte the v3 files.

## Install and start (Windows)

**Standalone build (no Python needed):** unzip `TraceBadger.zip` anywhere and double-click **`TraceBadger.exe`** inside it. Keep the `_internal` folder next to the exe. Windows asks for admin access each time the app starts; choose **Yes**. The laser still needs ComMarker's Cypress driver (see the Laser tab notes below). To rebuild after changing the code, double-click **`Build Lab Tools.bat`**; it writes `dist\TraceBadger\` and `dist\TraceBadger.zip`.

**Offline install on a fresh Windows 10/11 PC (no internet):**

1. On a PC with internet and Python 3.12 (64-bit), double-click **`Make Offline Installer.bat`**. It downloads the Python 3.12.10, WebView2 and Visual C++ runtime installers, copies ComMarker's Cypress driver installer, plus every library as a wheel (exact versions in `requirements-lock.txt`), into the `offline` folder. It checks that they install with no internet, then writes `dist\TraceBadger Offline Installer.zip` (about 400 MB).
2. Copy the zip to the fresh PC, unzip it and double-click **`Install Offline.bat`**. It installs whatever is missing (Python for this user; WebView2, the Visual C++ runtime and the Cypress laser driver ask for admin access), installs the libraries from `offline\wheels`, builds the app and puts an **TraceBadger** shortcut on the Desktop.

**From a git clone:** the repo already holds the `offline` folder except the WebView2 installer, which is too big for GitHub. Clone it and double-click **`Install Offline.bat`**. Windows 11 and up-to-date Windows 10 already have WebView2. If a PC doesn't, the installer says where to get it: the release zip includes it.

When the `offline` folder is present, `Build Lab Tools.bat` and `Start Lab Tools.bat` also take the libraries from it instead of the internet.

**App icon:** `packaging\icon.png` is the source. After changing it, run `py packaging\make_icon.py` to remake `ece453lab\ui\icon.ico`, which the build uses for the exe, its shortcuts and the window. Then rebuild.

**From source:**

1. Install **Python 3.12 (64-bit)** from python.org (3.11 and 3.13 also work). Tick **"Add python.exe to PATH"**.
2. Unzip this folder, for example to `C:\ECE453_LabTools_v4`.
3. Double-click **`Start Lab Tools.bat`**. The first start installs the libraries, which takes a minute or two. After that the window opens straight away.

Or from a Command Prompt in the folder:

```
py -m pip install -r requirements.txt
py -m ece453lab
```

## Notes

- **Preview orientation:** the preview shows the board as you see it in the machine: back (the column) at the top, front at the bottom. When **Rotate saved images 180°** is ticked, the saved files are turned 180° for ComMarker Studio, as before.
- **Bottom layer:** the bottom is always mirrored, because it is etched from above.
- **Solder mask:** include the mask Gerbers (`.GTS` / `.GBS`) and each copper image gets its own solder-mask image (`..._mask_...png`): black = mask removed, over the pads. It uses the copper's laser area, so the two line up. Tick **Solder mask: skip through-holes and vias** to open only the surface-mount pads (needs both copper files).
- **Speed:** opening files or changing a setting renders both layers once, in about 1–3 s. After that, switching layer or pass is instant.
- **Laser tab:** this takes the board images straight from tab 1, not rotated. **Burn with the Laser tab →** in tab 1 opens it with the first image selected.
  - **ComMarker Omni X (default controller).** The Omni X uses a BSL board (USB `04B4:1004`, shown as "SEA-LASER"), not a BJJCZ board. `ece453lab/bsl.py` talks to it directly through the **Cypress driver that ComMarker installs** (`CypressDriverInstaller.exe` in the ComMarker folder). No Zadig or driver swap is needed, and ComMarker keeps working. Only one program can use the laser at a time, so **close ComMarker Studio** before using this tab.
    - Set **Field lens** (Advanced) to the lens fitted: **A = 70 × 70** (the same setting as in ComMarker). Lens A uses ComMarker's exact scale and lens correction, measured from its 70 mm square. With Lens field = 70, millimetres match ComMarker's. Lens B (150 × 150) is approximate. The .cor setting is ignored.
    - Settings are speed, frequency and **pulse width** (µs). The Omni X has no power setting.
    - **Copper, then solder mask:** choose a copper image and keep **Copper** and **Solder mask** ticked in Laser settings (both are ticked each time the app starts). Untick one to leave that layer out. One Fire burns the copper with the **Copper** settings, then straight away the solder mask with the **Solder mask** settings, with no pause in between. If the copper is aborted, fails or the door opens, the mask does not start. A 40 × 100 board still needs turning by hand between pass A and B. To burn only the mask, choose the mask image.
    - **Preview** traces the job with the laser off: the test square itself, or the outline of a board image. Open the door to see it. **Abort** stops it.
    - A live run needs the **Fire** button in the confirmation box **and the door closed**. Opening the door mid-job aborts it.
    - **Door indicator:** the Laser tab's top bar and the Calibration tab's burn card show the door live (green = closed, red and pulsing = OPEN, "–" = unknown: laser off or unplugged, or ComMarker has it). Pressing Fire with the door open, opening it while the FIRE box is up, or opening it mid-job brings up a warning.
    - The Calibration tab's first card burns the plain **70 × 70 mm calibration square** (Preview / Fire) with fixed calibration settings, the same as ComMarker's: **2000 mm/s, 60 kHz, 1 µs pulse width, 1 pass**. The field lens and flips come from the Laser tab.
    - **Focus** (Calibration tab) does what ComMarker's Focus button does: the head's height sensor measures the distance to the material, the head moves to the focus distance (181.0 mm), and it re-measures and corrects until it is on target. It shows "Focused at … mm", or a **Height out of range** warning when the sensor sees nothing in range (nothing moves then). Command line: `py -m ece453lab.bsl height` (read-only) and `py -m ece453lab.bsl focus`.
    - Orientation is correct as is: board images from tab 1 go in unrotated, with **no flips ticked** (checked on the Omni X).
    - Burn the test square once and check the L. If it doesn't point right (long leg) and back (short leg), set the flips under Advanced.
    - Command line: `py -m ece453lab.bsl probe` (read-only check), `watch` (shows status changes, e.g. the door), `preview 20 5`, `mark 10 1000 40 1` (asks for FIRE). The protocol notes are in `captures/PROTOCOL_NOTES.md` next to the ComMarker folder.
  - **BJJCZ LMC boards** (Controller = LMC fiber/CO2) work as before, through galvoplotter:
  - **The laser tab needs its own calibration.** ComMarker sends its lens-correction file to the laser when it connects. Without a .cor file, this tab sends none, so ComMarker's 70 mm calibration doesn't apply here.
    1. Do a dry run.
    2. Burn a **70 mm test square** on cal plate v4. If the L doesn't point right (long leg) and back (short leg), set Flip X, Flip Y or Swap X/Y under **Advanced**.
    3. Measure the square with the vernier as in the calibration document. Set **Lens field** to the measured size, for example 70.22. Board images and test squares then come out at the correct size.
    4. Board images keep their true size from their DPI (a 70 × 70 mm image is 70 × 70 mm) and are centred on the field. They are never stretched to fit.
    5. Optional: select ComMarker's .cor file under Advanced to get the same lens-distortion correction. Check the square again afterwards.
    6. Check the field centre too, because it may differ slightly from the ComMarker calibration that the jigs are built for.
    - A live run needs the Fire button in the confirmation box. It is refused above Max power (50% by default).
    - Driver setup is as before: give the controller the WinUSB driver with Zadig. While that driver is installed, ComMarker Studio can't see the laser until you roll the driver back.
- **Do not change the laser height** (the up/down buttons).
- Readings and settings are saved in `%USERPROFILE%\.ece453lab.json`.

The command-line laser tool is still included:

```
py -m ece453lab.laser scan
py -m ece453lab.laser square --size 20
```

## Files

- `ece453lab/ui/index.html`: the window's interface. It is display only and calls the Python API.
- `ece453lab/api.py`: what the interface calls.
- `ece453lab/gerber.py`, `calib.py`, `laser.py`: the verified engines.
- `ece453lab/bsl.py`: the ComMarker Omni X USB driver (reverse-engineered; used by `laser.py`).
- `ece453lab/ui/fonts/`: Red Hat fonts (SIL Open Font License), so the app looks the same offline.
