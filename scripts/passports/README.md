# Program passports

The Provost office keeps each program's passport as a scanned PDF: the passport (goal and learning outcomes), the
achievability matrix (which discipline serves which outcome) and the discipline catalog.

1. `read.py <folder> var/passports.json`: reads every PDF under the folder into one bundle. The matrix is read from
   the grid with no model. The goal and outcomes are read with `OCR_MODEL`, about $0.005 a passport. A passport
   already in the output file keeps its outcomes, so a rerun costs nothing. `--no-outcomes` reads only the matrices.
2. `python -m app.cli import-passports var/passports.json [--dry-run]`: creates or replaces the passports (by code
   and year) and links each matrix row to the discipline the site lists for the program.
3. `regress.py <folder>`: the matrix pages checked by eye. Run it after any change to `matrix_grid.py`.

December 2026, 60 passports: 2,696 matrix rows. On the 52 programs the site lists, 85% of rows match a site
discipline by name. Outcome counts equal matrix widths for all 60. The site's outcomes differ from the passports'
for several programs, so it is still undecided which set is authoritative.
