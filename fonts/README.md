# Caption fonts

Static TTFs, one file per weight, from Google Fonts. Google's variable fonts
will not do: libass renders a variable font at its default instance
(wght=400), so a style asking for Black or ExtraBold would silently get
Regular.

The Dockerfile installs every `*.ttf` here and refuses to build if one of the
families `workflow/ass-generator.js` names is missing, because libass replaces
a family it cannot find with a fallback, without an error.

| File | Family libass sees | Used by |
|---|---|---|
| Montserrat-ExtraBold.ttf | Montserrat ExtraBold | Classic, Highlight box, Karaoke |
| Montserrat-Black.ttf | Montserrat Black | One word |
| Poppins-SemiBold.ttf | Poppins SemiBold | Clean, Subtitle bar |
| BebasNeue-Regular.ttf | Bebas Neue | Neon |
| Bangers-Regular.ttf | Bangers | Comic |
| PlayfairDisplay-SemiBoldItalic.ttf | Playfair Display SemiBold (italic) | Elegant |
| Anton-Regular.ttf | Anton | Build-up |

All are under the SIL Open Font License 1.1 (https://openfontlicense.org).
Copyright, as each file's name table gives it:

- Copyright 2011 The Montserrat Project Authors (https://github.com/JulietaUla/Montserrat)
- Copyright 2020 The Poppins Project Authors (https://github.com/itfoundry/Poppins)
- Copyright 2019 The Bebas Neue Project Authors (https://github.com/dharmatype/Bebas-Neue)
- Copyright 2010 The Bangers Project Authors (https://github.com/googlefonts/bangers)
- Copyright 2017 The Playfair Display Project Authors (https://github.com/clauseggers/Playfair-Display), with Reserved Font Name "Playfair Display"
- Copyright 2020 The Anton Project Authors (https://github.com/googlefonts/AntonFont.git)

To add a font: download the static TTF of the weight you want (the
`fonts.googleapis.com/css2?family=…:wght@…` stylesheet serves plain TTFs to a
`Wget` user agent), check it covers ăâîșț and the French, Italian and Spanish
accents, add its family to the Dockerfile check, then name it in a preset.
