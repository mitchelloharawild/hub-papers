#!/bin/sh
# Re-create the frozen results of the knitr fixture papers. Needs R with
# knitr and rmarkdown. Run from anywhere; only needed after editing a fixture
# document. Tests never run this: the hub never runs paper code.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
for dir in "$here"/papers/paper-a/v*/; do
  (
    cd "$dir"
    rm -rf _freeze
    quarto render
    rm -rf .quarto index.html index.pdf index.docx index_files
  )
done
