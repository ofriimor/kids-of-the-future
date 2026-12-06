# BN Oria font

Put your licensed BN Oria font file(s) in this folder. Any of these formats work:
`.woff2` (best), `.woff`, `.ttf`, `.otf`.

The exact file name does not matter, as long as it contains "oria":

* regular weight: e.g. `BNOria-Regular.woff2`, `BN Oria.otf`
* bold weight (optional): a name that also contains "bold", "black" or "heavy",
  e.g. `BNOria-Bold.woff2`

Restart the server, then check http://localhost:8000/health: `"font_installed": true`.
If no file is present, the site falls back to Rubik / Secular One.

License: BN Oria is a commercial font. Check that your license covers web
embedding (`@font-face`). If your repository is ever made public, make sure the
license allows the font files to be published there too; otherwise add
`static/fonts/*.woff2` etc. to `.gitignore`.
