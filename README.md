# War Thunder 3rd Person HUD

A customisable, see-through HUD for flying in War Thunder. It puts your key flight information near the centre of the screen, so you don't have to look into the corner for it.

It shows:

- Air speed (IAS)
- Altitude (ALT)
- Height above ground (AGL), in planes with a radar altimeter
- Flaps, landing gear and air brake
- Throttle, as a number and a vertical bar
- An artificial horizon ball

Flaps, gear and air brake change colour when they are out, and the throttle changes colour above 100% (WEP).

## What you need

- Windows
- Python 3.9 or newer (no extra packages)
- War Thunder in **Borderless** or **Windowed** mode. The HUD will not show over Fullscreen.

## Install

1. If you don't have Python, open PowerShell and run:

   ```powershell
   winget install -e --id Python.Python.3.13
   ```

2. On this page, click **Code > Download ZIP**.
3. Extract the ZIP. Keep all the files together in the same folder.

## Use

1. Set War Thunder to **Borderless** or **Windowed** mode.
2. Double-click `Start_HUD.bat`. Leave the window it opens running.
3. Start a flight. The HUD appears by itself, and hides when you are not flying.

To stop the HUD, close its window or press `Ctrl+C` in it.

To see it without the game, open PowerShell in the folder and run:

```powershell
python warthunder_hud.py --demo
```

This shows made-up numbers.

## Controls

| Keys | What they do |
| --- | --- |
| `Ctrl+Shift+'` | Hide or show the HUD |
| `Ctrl+Shift+;` | Open customise mode, or save and close it |
| Hold `M` or `Tab` | Hide the HUD while you look at the map or scores |

## Customise

Press `Ctrl+Shift+;`, then:

- **Move:** drag anything on the screen. For small changes, click it and use the arrow keys. Hold `Shift` for bigger steps.
- **Resize:** use the sliders, or scroll the mouse wheel over an item.
- **Show or hide:** use the tick boxes.
- **Change the look:** set the text alignment, main colour and warning colour.
- **Change the units:** switch between km/h and metres, or knots and feet.
- **Fix the horizon ball:** flip it if it tilts the wrong way, or swaps climbing and diving.

Choose **Save and close** to keep your changes, **Cancel** to undo them, or **Reset everything** to go back to the standard layout.

Your layout is saved in `hud_settings.json`, in the same folder as the script. Deleting that file also restores the standard layout.

## Command-line options

Add these after `python warthunder_hud.py`, or after `set OPTIONS=` in `Start_HUD.bat`.

| Option | What it does |
| --- | --- |
| `--demo` | Show made-up numbers, no game needed |
| `--edit` | Start in customise mode |
| `--stats` | Print how well the HUD is keeping up |
| `--url ADDRESS` | Read from a different address (standard: `http://127.0.0.1:8111`) |

These set the standard layout. **They have no effect while a `hud_settings.json` file exists**, because the saved layout replaces them.

| Option | What it does |
| --- | --- |
| `--size 1.2` | Text size (1 is normal) |
| `--gap 315` | Distance from the centre to each side |
| `--down 50` | Move down (a negative number moves up) |
| `--units imperial` | Use knots and feet |
| `--no-ball` | Hide the horizon ball |
| `--ball-size 1.5` | Horizon ball size (1 is normal) |
| `--ball-right 150` | Move the ball right |
| `--ball-up 100` | Move the ball up (a negative number moves down) |
| `--flip-roll` | Use if the ball tilts the wrong way |
| `--flip-pitch` | Use if climbing and diving are swapped |

## Troubleshooting

**The HUD doesn't appear**

- Check that the game is in Borderless or Windowed mode.
- Check that you are in a flight. The HUD stays hidden in the hangar.
- Press `Ctrl+Shift+'` in case it is switched off.
- Look at the HUD's own window, which says why it is hidden.
- During a flight, open `http://127.0.0.1:8111` in a browser. If nothing loads, the game is not sending out its data. Close the tab afterwards, as it can slow the HUD down.

**Something shows `--`**

The plane does not report that number, or the signal has been lost for a few seconds. AGL only works in planes with a radar altimeter dial.

**AGL looks wrong**

In customise mode, set **Radar altimeter dial reads in** to Metres or Feet.

**The horizon ball shows N/A**

The game is not reporting roll and pitch for that plane.

**"The HUD is already running"**

Close the other HUD window first. Only one copy can run at a time.

**A keyboard shortcut doesn't work**

Another program may be using it. The HUD's window tells you if so. You can still customise the HUD by starting it with `--edit`.

**It is slow or jumpy**

Close any browser tabs showing the game's map, then run it with `--stats` to see how well it is keeping up.

## How it works

While it runs, War Thunder shares flight data with your own computer at `http://127.0.0.1:8111`. The HUD reads that data and draws it in see-through windows that mouse clicks pass through.

It does not read the game's memory, capture the screen or press any keys. It does check whether `M` or `Tab` is held down, so it knows when to hide.

## Disclaimer

This is an unofficial fan project. It is not made, endorsed or supported by Gaijin Entertainment. Use it at your own risk.
