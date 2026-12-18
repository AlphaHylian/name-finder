# Name Finder

A small desktop app that finds **Minecraft usernames nobody owns yet**. Pick what kind of name you want and how long, and it checks candidates against Mojang's servers and lists the free ones.

<p align="center"><img src="assets/icon.png" width="128" alt="Name Finder icon"></p>

## What it can search for

- **Real words**: everyday English words or the full dictionary (~370k words), optionally the most common ones first.
- **Made-up but sayable**: invented names built from syllables and filtered for pronounceability, skipping real words.
- **Random**: any letters, optionally with numbers and underscores.
- **Every candidate**: check *every* possible name for a length and character set, e.g. all 1,874,161 four-character names.

Filters for exact length or a range, starts with / contains / ends with, and how many names to find.

## Features

- **Runs in the background.** The search runs in the app itself, not the window, so it keeps going when the window is covered or minimised. It keeps your Mac awake while it runs (closing the lid still pauses it).
- **Pause and resume, even after quitting or a crash.** Progress is saved after every batch. Resuming continues from the exact same name, with nothing skipped or checked twice.
- **Speed graph and finish prediction.** Live speed, average, time left and an estimated finish time, with a progress chart projected to the end.
- **Handles huge result lists.** Results show 240 at a time, newest first, with search, so hundreds of thousands of names stay fast.
- **Export** to a text file or a CSV spreadsheet, or copy as one line. Star names to keep them in a Saved list.
- **Use it from your phone** (optional, off by default): shows a QR code so a phone on the same Wi-Fi can open it while it runs on your Mac.
- **Respects Mojang's rate limit.** It paces itself at about one lookup a second (10 names each), just under Mojang's published limit, and eases off if Mojang pushes back.

## Install

You need **Python 3.8+** (macOS: [python.org](https://www.python.org/downloads/macos/) or Homebrew).

```sh
git clone https://github.com/AlphaHylian/name-finder.git
cd name-finder
```

**Mac app**

```sh
python3 build.py --install
```

This builds `Name Finder.app` and puts it in `~/Applications`, so it appears in Launchpad and Spotlight. On first launch it installs [pywebview](https://pywebview.flowrl.com/) (about a minute) to give the app its own window. If that's not possible it opens in your browser instead.

**Any platform (in your browser)**

```sh
python3 build.py
python3 dist/name_finder.py
```

It opens at `http://127.0.0.1:8765`. Keep the terminal open while you use it.

## How long does a full search take?

Mojang's lookup accepts 10 names per request and allows about 600 requests per 10 minutes, so roughly **10 names a second**:

| Search | Names | Time |
|---|---:|---:|
| 4 characters, letters only | 456,976 | ~13 hours |
| 4 characters, letters + numbers + `_` | 1,874,161 | ~2 days |
| 5 letters starting with a chosen letter | 456,976 | ~13 hours |

Starts-with and ends-with filters shrink a full search a lot. Paused time doesn't count, so you can spread it over several sessions.

## Good to know

- **"Available" means no account owns the name.** Mojang can still refuse some: filtered words, or names in their 37-day cooldown after someone changed away from them. Double-check on [NameMC](https://namemc.com) before getting attached.
- An optional setting skips names that a public tracker ([mcprofiles.me](https://mcprofiles.me)) lists as in their cooldown. It only knows about some names.
- Word lists come from [dwyl/english-words](https://github.com/dwyl/english-words) and [first20hours/google-10000-english](https://github.com/first20hours/google-10000-english), downloaded on first use.

## Your data

Everything stays on your computer, in `~/.mcnames/`:

- `state.json`: your settings, starred names and where the current search is up to
- `found.txt`: the free names the current search has found
- `words_*.txt`: cached word lists

No account or sign-in is involved. The app only contacts Mojang (the names being checked), GitHub (the word lists, once), Google Fonts and cdnjs (the interface's font and QR-code library), and mcprofiles.me if you turn on cooldown skipping.

## How it works

- `src/app.py`: a small local web server (Python standard library only) plus the search engine. Candidates come from seeded generators, so a saved position can be resumed exactly. Lookups go to `api.minecraftservices.com/minecraft/profile/lookup/bulk/byname`.
- `src/ui.html`: the interface. `build.py` embeds it into one runnable file.
- `macos/`: the app bundle's launcher, `Info.plist` and icon.

## Disclaimer

Not affiliated with or endorsed by Mojang Studios or Microsoft. Minecraft is a trademark of Mojang Synergies AB.

## License

[MIT](LICENSE)
