# <img alt="PDF Occlusion logo" src="logo.svg" height="60" align="absmiddle"> ‎ ‎ ‎PDF Occlusion

[![Anki](https://img.shields.io/badge/Anki-23.10%2B-836EAA?style=flat-square)](https://apps.ankiweb.net)
[![Platform](https://img.shields.io/badge/platform-macOS%2C%20Windows%2C%20Linux-836EAA?style=flat-square)](https://ankiweb.net/shared/info/783821131)
[![License](https://img.shields.io/badge/license-MIT-836EAA?style=flat-square)](LICENSE)
[![Website](https://img.shields.io/badge/website-pdf--occlusion.com-836EAA?style=flat-square)](https://pdf-occlusion.com)

**PDF Occlusion** is an Anki add-on that turns lecture PDFs into flashcards. Open a PDF, draw boxes over what you want to learn, and make the cards for a whole lecture at once.

![PDF Occlusion](screenshots/demo.gif)

## Install

1. In Anki, open `Tools > Add-ons > Get Add-ons`.
2. Paste the code `783821131`.
3. Restart Anki.

## Make Cards

1. Open `Tools > PDF Occlusion`.
2. Click **Open PDF** and choose one or more PDFs.
3. Drag boxes over what you want to hide. Or press `F` and drag over an area to have its text boxed for you.
4. Click the lecture title to choose a deck.
5. Click **Create**.

Your boxes are saved with each PDF. To change them later, open the PDF again from the folder button, edit, and click **Create** to update the cards.

**Hide All** covers every box and asks for one. **Hide One** covers only the box being asked. Switch between them at the bottom left of each slide.

## Text Cards

Press `Ctrl+Shift+V` to make cloze or front and back cards from the words on a slide.

## Generate

Click **Generate** to have boxes, text cards or a practice quiz made for you. You can try it on a few slides without an account. After that, sign in with Google for free credits. See [pricing](https://pdf-occlusion.com/pricing/).

Everything else in the add-on is free and needs no account.

## Review a Whole Slide

On a deck with PDF Occlusion cards due, click **Whole Slide** to review a slide at a time. Uncover each box and grade it. Every box is still its own card, on its own schedule.

## On the Web

[PDF Occlusion Web](https://pdf-occlusion.com/make/) works in a browser, including on a tablet or phone. Send your cards to Anki by signing in to the add-on with the same Google account, or download them as a deck.

## Shortcuts

On a Mac, use `Cmd` in place of `Ctrl`.

### Tools

| Key | Action |
|-----|--------|
| `D` | Draw |
| `V` | Select |
| `T` | Text |
| `F` | Detect: drag over an area to box its text |
| `P` | See through the boxes |
| `Ctrl+Shift+V` | Text cards |
| `Ctrl+O` | Open a PDF |

### Boxes

| Key | Action |
|-----|--------|
| `G`, `U` | Group, ungroup |
| `N` | Add a note |
| `Delete` | Remove |
| `Arrow keys` | Nudge the selected boxes |
| `Shift`+draw | Add the new box to the selected box's group |
| `Ctrl+A` | Select all on the slide |
| `Ctrl+C`, `Ctrl+V` | Copy, paste (works across slides) |
| `Ctrl+Z`, `Ctrl+Shift+Z` | Undo, redo |

### Moving Around

| Key | Action |
|-----|--------|
| `Left`, `Right` | Previous, next slide |
| `Ctrl+=`, `Ctrl+-` | Zoom in, out |
| `Ctrl+0` | Fit the slide |

### Reviewing

| Key | Action |
|-----|--------|
| `G` | Show every box, after the answer is shown |
| `Space` | Whole Slide: uncover the next box, then again for Good |
| `1` `2` `3` `4` | Whole Slide: Again, Hard, Good, Easy |

## Settings

Open `Tools > Add-ons`, select PDF Occlusion and click **Config**. The main settings:

| Setting | What It Does |
|---------|--------------|
| `occlusion_mode` | `"ao"` for Hide All, `"oa"` for Hide One |
| `default_deck` | The deck chosen when you open a PDF |
| `highlight_color` | Color of the box being asked |
| `mask_color` | Color of the other boxes |
| `show_all_shortcut` | The key that shows every box while reviewing |
| `close_after_creating` | Whether the window closes after making cards |

## Contact

support@pdf-occlusion.com

## License

[MIT](LICENSE)
