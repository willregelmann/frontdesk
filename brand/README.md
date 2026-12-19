# Front Desk logo

A desk bell that is also a person behind a desk: whoever you need, person or agent, is reached the same way.

## Which file

| For | Use |
|---|---|
| Most places, light background | `svg/front-desk-horizontal-color.svg` |
| Dark background | `svg/front-desk-horizontal-color-on-dark.svg` |
| Narrow or square spaces | `svg/front-desk-stacked-*.svg` |
| Where the name is already nearby | `svg/front-desk-symbol-*.svg` |
| Profile pictures (GitHub, Slack) | `png/front-desk-avatar.png` |
| One-colour printing, engraving, stamps | any `-green`, `-black` or `-white` file |
| Browser tabs and home screens | `web/`, with the tags in `web/head.html` |
| Print | `pdf/` (vector, but RGB: ask the printer to convert) |

`png/` has the same files at 1024 or 1600 px wide, with transparent backgrounds except the app icon and avatar.

## Space and size

- Keep clear space around the logo equal to the width of the brass button. The files include less than that.
- Smallest sizes: horizontal 96 px or 25 mm wide, stacked 72 px or 20 mm wide, symbol 24 px or 7 mm.
- Below 24 px use `web/favicon.svg`. It is drawn separately so its edges land on whole pixels at 16 px.

## Colour

| Name | HEX | RGB | CMYK (approximate) | Use |
|---|---|---|---|---|
| Bottle green | `#12463B` | 18 70 59 | 74 0 16 73 | Bell, desk, name, icon tiles |
| Brass | `#C08216` | 192 130 22 | 0 32 89 25 | The button, on light backgrounds |
| Light brass | `#E5A93C` | 229 169 60 | 0 26 74 10 | The button, on green or near-black |
| White | `#FFFFFF` | 255 255 255 | 0 0 0 0 | Bell, desk and name on dark |

Brass is for the button, not for text: on white its contrast is about 3.3:1, too low for small type. CMYK values are
calculated, not proofed. Choose any Pantone match from a printed swatch book.

## Type

The name is set in Figtree SemiBold and converted to outlines, so nothing needs the font installed. Figtree is free to
use under the SIL Open Font License (`Figtree-OFL.txt`).

## Please don't

- Retype the name, or change the size or position of the symbol beside it.
- Stretch, rotate, outline or add shadows or gradients.
- Use the light-background colours on dark, or the other way round.
- Put it on a busy photo without a plain area or a green tile behind it.

## Changing it

`build.py` holds the shapes and colours and regenerates every logo file, including the copies the desk serves from
`src/frontdesk/logo/`; the command is at its top.

No trademark search has been done.
