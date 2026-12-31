# PDF Occlusion

## Cards

| Setting | Default | What It Does |
|---------|---------|--------------|
| `occlusion_mode` | `"ao"` | `"ao"` is Hide All: every box is covered and one is asked. `"oa"` is Hide One: only the box being asked is covered. You can switch any slide with the buttons at its bottom left, or any box by right-clicking it and choosing Occlusion Mode. |
| `highlight_color` | `[131, 110, 170]` | Color of the box being asked, as red, green and blue from 0 to 255. |
| `mask_color` | `[120, 120, 120]` | Color of the other boxes. |
| `mask_opacity` | `255` | How solid the boxes are on cards, from 0 (invisible) to 255 (solid). Below 255, the answer can show through. |
| `render_dpi_scale` | `2.0` | How sharp the slides are on cards. Higher is sharper but uses more memory. |
| `default_deck` | `""` | The deck chosen when you open a PDF. Leave it empty for the deck you have selected in Anki. |
| `note_type_name` | `"PDF Occlusion"` | The note type used for the cards. It is created if it does not exist. |

## Window

| Setting | Default | What It Does |
|---------|---------|--------------|
| `default_zoom` | `"fit"` | Zoom when a PDF opens. `"fit"` shows the whole slide. A number sets a fixed zoom, such as `1.5` for 150%. |
| `editing_mask_opacity` | `150` | How solid the boxes are while you draw, from 0 to 255. At `255`, a box hides its text as soon as you draw it. Press `P` to see through the boxes at any time. This does not change your cards. |
| `close_after_creating` | `true` | Close the window after making cards. |
| `add_editor_button` | `true` | Show the PDF Occlusion button in Anki's card editor. |

## Reviewing

| Setting | Default | What It Does |
|---------|---------|--------------|
| `show_all_shortcut` | `"g"` | The key that shows every box once the answer is showing. Press it again to cover them. Use any key, such as `"h"` or `"Ctrl+Shift+H"`, or `""` for none. If Anki already uses the key while reviewing, this replaces it. |

## Notes and Slides Buttons on Your Phone

The Notes and Slides buttons on a card open PDFs on this computer. To make them work on your phone too, the PDFs have to be online. **Anyone with the link can open them, so only use PDFs you are allowed to share.**

These go inside `pdf_hosting`:

| Setting | Default | What It Does |
|---------|---------|--------------|
| `folder` | `""` | A folder that is published on the web, such as your copy of a GitHub Pages repository: `"~/Developer/me.github.io/pdfs"`. Leave it empty to keep this off. |
| `base_url` | `""` | The web address of that folder: `"https://me.github.io/pdfs/"`. |
| `git_push` | `true` | Publish new PDFs for you when you click Create, if the folder is a git repository you can already push to. Set it to `false` to publish them yourself. |

## Generate

`auto_occlude` remembers what you last chose in Generate. Change those choices in Generate itself.
