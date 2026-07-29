# Whiskey Mike's Farmin Trap

Windows-only offline Pokémon farming assistant.

## Start

Double-click `RUN_FARMIN_TRAP.bat`.

The first launch creates a private Python environment, installs the required packages, and starts the program. Later launches reuse the same environment.

## First-time setup

1. Open the offline game and enter a wild battle.
2. Open the **Calibration** tab.
3. Select these screen areas:
   - Battle menu
   - Opponent name
   - Shiny marker/name area
   - Opponent HP bar
   - Battle message
4. Open the **Controls** tab and set the correct keys for your game.
5. Return to **Farm**, choose the Pokémon and movement steps, then start.

## Controls

- Overworld movement uses the keyboard arrow keys.
- Battle actions use calibrated mouse clicks.
- Emergency stop: `F12`

In the Calibration tab, select the center of Fight, Run, False Swipe, Items, and the Poké Ball item while those menus are visible.

## Important behavior

- The bot uses OCR to read battle text and names.
- Target matching uses fuzzy text matching.
- “Catch any shiny” overrides the selected target.
- The HP bar is estimated by colored pixels.
- False Swipe repeats while the opponent is at 25% HP or higher. Once HP drops below 25%, the bot switches to Poké Balls.
- Screenshots of shiny encounters are saved in `screenshots`.

## Troubleshooting

If the program cannot detect a battle:
- Recalibrate the battle menu area tightly around the word `Fight`.
- Make sure the game is not scaled differently after calibration.
- Keep the game resolution and window position unchanged.

If OCR reads the wrong Pokémon:
- Tighten the opponent-name region.
- Avoid including HP bars, levels, or background graphics.
- Increase or lower `ocr_match_threshold` inside `config.json`.

If the ball selection is wrong:
- Change the Bag and Ball slot keys in the Controls tab.
- The exact menu sequence differs between offline builds.

Use only with an offline copy where automation is permitted.

## Poké Ball breakouts

If the Pokémon breaks out of a Poké Ball, the bot returns to the Items menu and throws another one. It continues until the caught message is detected, the battle ends, F12 is pressed, or Stop is clicked.

## Fullscreen setup

Fullscreen is supported. Keep the game at the same resolution after calibration. If the resolution changes, run the screen-region and mouse-point calibration again.

## Menu scrolling

The Farm, Calibration, and Controls pages support vertical mouse-wheel scrolling. A purple scrollbar appears along the right side of each tab when its content is taller than the available window.
