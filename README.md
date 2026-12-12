# visdiff

visdiff compares two PDFs and explains, in one PDF report, what changed on the printed page and why.

![A report page: each changed place shows the before page and the after page side by side, with the changes marked, and beside it the reason for the change](examples/report-page-2.png)

A source diff shows the changes in the source of a document. It does not show what the changes did to
the built pages: a paragraph that moved to the next column, a number in a table, a figure that was
replaced. visdiff reads the two built PDFs, finds each changed place, and marks it on the page images.
The person or agent who made the changes gives the reason for each place with `--explain`. A reader can
then open the report and follow every change without help.

- It reads two-column layouts, Roman and Arabic page numbers, running heads and tables.
- Text that only flowed to another column or page is not reported as a change. A paragraph that moved
  is one move, not a removal and an addition.
- It works with Korean (Hangul) and other scripts that poppler can extract.
- A report is not written until each changed place has a reason.

## Install

visdiff is one Python file. It needs:

- Python 3.10 or later, with Pillow (`pip install -r requirements.txt`);
- poppler: `pdfinfo`, `pdftotext`, `pdftoppm` and `pdftohtml` (macOS: `brew install poppler`;
  Debian and Ubuntu: `apt install poppler-utils`);
- git, for the `REV:PATH` form of an input;
- `open` (macOS) or `xdg-open` (Linux), for `--open`.

```sh
git clone https://github.com/JHY733750/visdiff.git
cd visdiff
pip install -r requirements.txt
ln -s "$PWD/visdiff" ~/.local/bin/visdiff     # any folder on PATH; the link is followed back here
```

The tool finds each program on PATH, and then in `/opt/homebrew/bin` and `/usr/local/bin`. A process
that an editor starts can have only the system folders on PATH.

Labels in the report use Apple SD Gothic Neo (macOS) or Noto Sans CJK (Linux), so that Korean file names
can be drawn. Without either font, Pillow's default font is used, and file names are written in ASCII.

## Use

Work in two runs. Try it on the example pair in `examples/`:

```sh
visdiff examples/before.pdf examples/after.pdf                               # 1: prints the numbered places
visdiff examples/before.pdf examples/after.pdf --explain examples/why.txt --open   # 2: writes the report
```

1. The first run prints the numbered places. It writes no report and exits with status 2.
2. Write one line per place into a text file, and run again with `--explain FILE`.

```text
# PLACE: why. PLACE is a number, a range 4-9, or a list 3,5,7-9. Lines that start with # are skipped.
1: One more sensor was installed in row 5 after the first count.
3: The path is grass. The first draft said gravel by mistake.
```

The place numbers stay the same while the two PDFs stay the same. Each place with changed words, a
changed figure or a box needs a line. Layout-only places do not need one. A missing line, a malformed
line or a place given twice stops the run: visdiff names the problem, writes no report, and exits with
status 2.

Each input is a file path or `REV:PATH`, a file at a git revision. The path is relative to the current
folder:

```sh
visdiff HEAD~1:paper/main.pdf paper/main.pdf --explain why.txt
```

A build overwrites its PDF. To keep a "before" side, copy the file before the edit, or commit it.

| Option | Effect |
| --- | --- |
| `--explain FILE` | **Required when the PDFs differ.** The reason for each place, one line per place (`PLACE: text`). It is the **Why** of the place and its line in the index. |
| `--note PLACE TEXT` | The same for one place. |
| `-o FILE.pdf` | Write the report to `FILE.pdf`. A path that does not end in `.pdf` is a folder, and the report is `visdiff.pdf` in it. Without `-o`, a new file is made in the temporary folder, and its path is printed. |
| `--open` | Open the report in the default viewer. |
| `--box LABEL BPAGE:x0,y0,x1,y1 APAGE:x0,y0,x1,y1` | Mark a known change by hand, for a drawing that has no change in its words. Points from the top left corner of the page, pages from 1, as `pdftotext -bbox` gives them. A box is a place, but not a change for the exit status. |
| `--version` | Print the versions of visdiff, poppler and Pillow. |

Exit status: `0` no change; `1` changes, and a report was written; `2` error. An error is a missing or
incomplete file, a missing program, no `--explain` for PDFs that differ, or a changed place without a
line. Identical files give "the inputs are identical", exit status 0 and no report.

## The report

The report is one PDF. Its pages are images, 2800 × 1980 px at 200 px per inch:

1. **The summary page.** The two files (name, time, page count, hash), the number of places of each
   kind, the colour key, and an index: each place with its pages, its kind and its reason.
2. **Changed words and figures.** One row per place, in page order. On the left: the before page and
   the after page side by side, with the changes marked. On the right:
   - the kind: *Words changed*, *Figure changed*, *Size changed* or *Marked by hand*;
   - **Why:** the reason, from `--explain`;
   - **What changed:** one grey line, for example "“36” became “37”.", "A number changed: “22.4”
     became “23.0”." or "2 changes: 1 addition and 1 removal.";
   - for a figure image that changed: both images with the area that differs boxed and enlarged.
3. **Layout only.** Places where no word changed, for example a paragraph that moved past a table.
   Their images are smaller. A reader can skip them.
4. **Page overviews.** One image per changed page pair. Both pages are faded, and each place is at
   full contrast, boxed and numbered.

The list of changes is also printed, for a terminal or an agent. The example pair gives:

```text
visdiff 0.2 · poppler 26.08.0 · Pillow 12.0.0
before  examples/before.pdf   sha256 c4aace1f4374  2026-12-12 12:07:17  3 pages
after   examples/after.pdf   sha256 a124c496ae59  2026-12-12 12:07:19  3 pages
7 places, 8 changes: added 1, image 1, moved 1, removed 1, replaced 4

  1  replaced  p.i (1) → p.i (1)   rows of trees, and [-36-]{+37+} sensors were placed at
  2  replaced  p.i (1) → p.i (1)   설명한다. 측정값은 매일 아침 [-여섯-]{+일곱+} 시에 모 아서 표로
  3  replaced  p.1 (2) → p.1 (2)   week in summer. A [-gravel-]{+grass+} path runs along the
  4  removed   p.1 (2) → p.1 (2)   of the season. The [-old logger is kept in the shed as a spare. The-] sen- sors send their readings
  4  added     p.1 (2) → p.1 (2)   on a memory card. {+A second gateway was installed in May to reach the far end of the rows.+} Two sensors failed in
  5  replaced  p.1 (2) → p.1 (2)   17.2 4–6 (middle) 26.3 [-22.4-]{+23.0+} 20.9 7–8 (path) 27.0
  6  moved     p.1 (2) → p.1 (2)   "The readings of the sensors at forty centimetres changed slowly and lagged behind those at fifteen cen- timetres by about two days after each irrigation." (24 words)
  7  image     p.1 (2) → p.1 (2)   an embedded image replaced

not marked: 0 spacing-only runs, 6 page numbers, 0 running-head rows, 0 leader dots (both documents)
not compared: changes in drawings that have no words
```

- The input lines give the hash, time and page count of each file. Compare the time with the time of
  the edit: the tool does not check if a file is out of date.
- Each change line gives the place number, the kind, the pages (before → after) and the text, in the
  form of `git diff --word-diff`: up to four words of context, `[-removed-]` and `{+added+}`. A page is
  its printed number with its index in brackets, `p.i (1)`, or the index alone.

| Kind | Meaning | Before side | After side |
| --- | --- | --- | --- |
| removed | words on the before side only | red | red caret where they were |
| added | words on the after side only | green caret where they go | green |
| replaced | both | red | green |
| moved | the same words, without spaces, at another place | blue | blue |
| resized | the same words, more than 8 % taller or shorter | blue outline | blue outline |
| image | an embedded image whose content changed, was removed or was added | orange outline | orange outline |
| box | `--box` | blue outline and label | blue outline and label |

## What it does not see

- **Drawings without words.** A change in the lines of a vector drawing is not found. Only the words in
  the drawing are compared. Use `--box`. An embedded image is compared as a whole, and the report shows
  where its pixels differ.
- **Why a change was made.** The tool shows what changed. The reason comes from `--explain`.
- The tool leaves out the following, and the summary page and the printed list give the count of each:
  - **Spacing only:** a changed run whose two sides are the same when all spaces are taken out. The
    text extractor can split words in different ways in two builds.
  - **Page numbers:** a number or Roman numeral, also as `- 11 -`, alone on a row in the top or bottom
    8 % of a page. It becomes the printed label of that page.
  - **Running heads:** a line in the top or bottom 8 % of a page whose words, without digits, are on 3
    pages or more (a journal name, the authors, a short title). A change of a running head is therefore
    not found. A title change is found on the title page.
  - **Leader dots:** the dots of a table of contents. Their count changes with the length of the entry.

## How it works

1. `pdftotext -bbox-layout` gives each word with its box. `pdfinfo` checks each file. A file without
   `%%EOF` at its end is a build that is still writing it.
2. **Reading order.** On each page, a column gap is an interval of x where the words of the whole page
   cover little height. The gaps come from word boxes, not line boxes: pdftotext joins the lines of two
   columns into one line when their baselines agree, and such a line would hide the gap. A joined line
   is cut where its space spans a column gap. A line across a gap (a title) closes a segment, and in each
   segment the columns are read from left to right. All pages make one sequence, so text pushed into the
   next column or onto the next page is no change.
3. Hyphenated words at a line end are joined. In a row of several numbers (a table row), a number
   carries its rough place, so that of three equal cells the one that went is marked. In running text,
   this would make each reflow a change, so it applies only to table rows.
4. `difflib.SequenceMatcher` aligns the two sequences in one pass.
5. A second pass finds moves: one to four removed runs and one to four added runs with the same text
   without spaces. A move of fewer than three words counts only within 30 words of its old place, so
   that two separate edits of a common word do not become one move.
6. `pdftohtml -xml` extracts each embedded image with its box. The images are compared by content hash,
   so an image that only moved is no change. A gone image and a new image at most three pages apart are
   one image replaced, nearest first.
7. Changes in one column less than three word heights apart make one place. `pdftoppm` renders only the
   changed pages, at a resolution where words are about 26 px high. Pillow draws the marks.
8. **Words that only moved.** A paragraph that the text flow moves past a table comes out as a removed
   run in one place and an added run in another, often with a new sentence in the same run, so step 5
   finds no move. A run of 5 words and 15 characters or more that a removed run and an added run share
   is marked as moved. So are gaps of 3 words or fewer between two such runs, a table read in another
   order (10 shared words or more, and 70 % of the smaller run), and the rest of a replaced run that is
   the same text without spaces.
9. **Explanation.** For each place: the kind, the reason from `--explain`, and one line on what changed.
   A character that the first font cannot draw (Greek, math) is drawn in a fallback font. Math letters
   (`𝜌`, `𝑘`) are written as plain letters.
10. **The PDF.** The report pages are drawn with Pillow, reduced to 256 colours by median cut, and
    written as PNG data with the PNG predictors (FlateDecode), so the text in them stays sharp. Pillow's
    own PDF writer stores pages as JPEG, which blurs text. The file is written under another name and
    then renamed, so a reader never sees half of it.

## Tests

```sh
pip install -r requirements-dev.txt
python -m pytest
```

The tests never skip. They need poppler and Pillow, and the tests also use `pdfimages`.

- `tests/test_synthetic.py` writes small PDFs with `tests/pdfgen.py`, each with one planted change, and
  checks the kind and the place of the result. Each rule was switched off in turn, and its test failed:
  the move rule, the number place, the page-number band, the resize limit, the column gap, the
  running-head rule, the moved words, the colour reduction, the PNG predictor, and the rule that
  `--explain` is required.
- `tests/test_fixtures.py` uses the example pair in `examples/`, a two-column note built with XeLaTeX.
  `examples/expected.txt` lists the planted edits, written from the source. The test checks both
  directions: each planted edit is found on its printed page, and each change that visdiff reports is
  a planted edit. The test fails on the old reading order (lines of two columns joined), with the two
  PDFs swapped, with any one edit taken out of the list, and with a wrong page in the list.
- `tests/test_separation.py` runs a copy of `visdiff.py` in another folder with `python -I`, and runs
  the `visdiff` wrapper.

To change the example, edit `examples/source/example.tex` and run `examples/build.sh`. The build needs
XeLaTeX, the NanumBarunGothic font, and Python with Pillow. Then update `examples/expected.txt` from the
source, not from the output of visdiff.

## License

MIT. See [LICENSE](LICENSE).
