#!/bin/sh
# Build examples/before.pdf and examples/after.pdf from examples/source/example.tex.
# Needs XeLaTeX (TeX Live), the NanumBarunGothic font, and Python 3 with Pillow ($PYTHON, else python3).
# The tests use the committed PDFs, so only a change of the example needs this script.
set -e
here=$(cd "$(dirname "$0")" && pwd)
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
cp "$here/source/example.tex" "$build/"
"${PYTHON:-python3}" "$here/source/make_figure.py" "$build"
for side in before after; do
  if [ "$side" = after ]; then printf '%s\n' '\aftertrue' > "$build/switch.tex"; else : > "$build/switch.tex"; fi
  (cd "$build" && xelatex -interaction=nonstopmode -halt-on-error example.tex > /dev/null \
               && xelatex -interaction=nonstopmode -halt-on-error example.tex > /dev/null)
  cp "$build/example.pdf" "$here/$side.pdf"
  echo "wrote $here/$side.pdf"
done
