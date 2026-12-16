# visdiff

visdiff shows a person every change between two versions of a document that a normal diff viewer
cannot show. It puts each change in one PDF report, as before-and-after crops of the printed page.

![A report page: each place has a heading that says what the tool found, the marked before and after crops, and the agent's claim under them](examples/report-page.png)

visdiff is a tool for people who write documents with an AI agent. The agent edits the document. The
person can then check each change on the page, without reading the source or the diff.

- **Fixed code does the work.** The comparison, the marks, the crops and the layout use no AI. This
  keeps the AI usage of a review small.
- **The agent only runs the tool and gives the reasons.** It reads the short list that visdiff prints,
  and writes one line for each place with `--explain`. It does not need to open the report.
- **The agent that runs visdiff can be another agent.** It does not always know why a change was made.
  When it does not know, it writes that the reason is unknown. It must not guess.
- **The picture is the evidence.** A reason is a claim. The person checks the claim against the marked
  page.

## Input files

| Input | Status |
| --- | --- |
| PDF (`.pdf`) | Supported directly. |
| Word documents (`.docx`, `.doc`, `.odt`, `.rtf`) | Supported through LibreOffice. |
| Slides (`.pptx`, `.ppt`, `.odp`) | Supported through LibreOffice. |
| PostScript (`.eps`, `.ps`) | Supported through Ghostscript. |

A converted file looks as its converter renders it. Fonts, page breaks, and slide layout may differ
from the editing program. The report shows each source name, time, and hash. For converted files, it
also shows the converter and rendered PDF hash.
Standalone images and Hangul word processor files (`.hwp`, `.hwpx`) are not supported.

## What it reads

- It reads two-column layouts, Roman and Arabic page numbers, running heads and tables.
- Text that only flowed to another column or page is not reported as a change. A paragraph that moved
  is one move, not a removal and an addition.
- It reads Korean text and other scripts that poppler can extract from a supported file.
- A report is not written until each place has a line: a reason, or `unknown`.

## Install

visdiff is one Python file. It needs:

- Python 3.10 or later, with Pillow (`pip install -r requirements.txt`);
- poppler: `pdfinfo`, `pdftotext`, `pdftoppm` and `pdftohtml` (macOS: `brew install poppler`;
  Debian and Ubuntu: `apt install poppler-utils`);
- LibreOffice (`soffice` or `libreoffice`), to compare Word documents and slides;
- Ghostscript (`gs`), to compare PostScript files;
- git, for the `REV:PATH` form of an input;
- `open` (macOS) or `xdg-open` (Linux), for `--open`.

```sh
git clone https://github.com/JHY733750/visdiff.git
cd visdiff
pip install -r requirements.txt
ln -s "$PWD/visdiff" ~/.local/bin/visdiff     # any folder on PATH; the link is followed back here
```

The tool finds each program on PATH, and then in `/opt/homebrew/bin` and `/usr/local/bin`. It also
checks the standard macOS application path for LibreOffice. A process that an editor starts can have
only the system folders on PATH.

Labels in the report use Apple SD Gothic Neo (macOS) or Noto Sans CJK (Linux), so that Korean file names
can be drawn. Without either font, Pillow's default font is used, and file names are written in ASCII.

## Use

Work in two runs. Try it on the example pair in `examples/`:

```sh
visdiff examples/before.pdf examples/after.pdf                               # 1: prints the numbered places
visdiff examples/before.pdf examples/after.pdf --explain examples/why.txt --open   # 2: writes the report
```

1. For this example, the first run prints the numbered places. It writes no report and exits with status 2.
2. Write one line per place into a text file, and run again with `--explain FILE`.

```text
# PLACE: reason. PLACE is a number, a range 4-9, or a list 3,5,7-9. Lines that start with # are skipped.
1: One more sensor was installed in row 5 after the first count.
3: The path is grass. The first draft said gravel by mistake.
4-5: unknown
```

Every place needs a line, also a place where the words only moved. Write `unknown` when you do not
know why a change was made. The report then says "Reason unknown" for that place. The place numbers
stay the same while the rendered inputs stay the same. Keep converter versions and fonts unchanged
between both runs. A missing line, a malformed line or a place given
twice, or a line for a place that does not exist, stops the run. visdiff names the problem, writes no
report, and exits with status 2.

Each input is a file path or `REV:PATH`, a file at a git revision. The path is relative to the current
folder:

```sh
visdiff HEAD~1:paper/main.pdf paper/main.pdf --explain why.txt
```

A build overwrites its PDF. To keep a "before" side, copy the file before the edit, or commit it.

## Workflow for document edits

- Keep the version from before the editing request. A finished build can overwrite the old file.
- When the requested edit is complete, compare that saved version with the revised document. Run
  visdiff once to get the place list. Give every place a reason or `unknown`, then run it again to
  make the report. The agent running visdiff may ask the editing agent for a reason, but must not guess.
- If either input changes, print the place list again and write new reasons. Save each review round
  to a separate report file with `-o FILE.pdf`.
- Give the person the revised document, the report path, and a short explanation of what changed.
  Point out any places marked `unknown` and any changes the tool cannot compare.
- The person checks the marked pages and the agent's claims in the report. A generated report does
  not mean that a person has checked it.
- If the person requests a correction, compare the next revision with the version they last saw.
  Keep both versions available until that review is complete.

If there are no reported places, visdiff can still write a report for changed page count or other
unmarked differences. Byte-identical inputs produce no report. Read the printed result before
promising a report path.

| Option | Effect |
| --- | --- |
| `--explain FILE` | One line per reported place (`PLACE: reason` or `PLACE: unknown`). The report shows it as the agent's claim under the evidence. `--note` can supply a line instead. |
| `--note PLACE TEXT` | The same for one place. |
| `-o FILE.pdf` | Write the report to `FILE.pdf`. A path that does not end in `.pdf` is a folder, and the report is `visdiff.pdf` in it. Without `-o`, a new file is made in the temporary folder, and its path is printed. |
| `--open` | Open the report in the default viewer. |
| `--box LABEL BPAGE:x0,y0,x1,y1 APAGE:x0,y0,x1,y1` | Mark a known change by hand, for a drawing that has no change in its words. Points from the top left corner of the page, pages from 1, as `pdftotext -bbox` gives them. A box is a place, but not a change for the exit status. |
| `--version` | Print the versions of visdiff, poppler and Pillow. |

Exit status: `0` no detected change; `1` detected changes, and a report was written; `2` error. An
error is a missing or incomplete file, a missing program, or a reported place without a reason or
`unknown`. Identical files give "the inputs are identical", exit status 0 and no report.

## The report

The report is one PDF for the person who checks the changes. Its page images are 2800 × 1980 pixels at
200 pixels per inch.

The report's headings, labels, and agent claims have a searchable text layer. The source document
crops remain images, so their words are not searchable through that layer.

1. **The summary page.** The two files (name, time, page count, hash), the number of places of each
   kind, where the claims come from and how many are unknown, the key to the marks, and an index. Each
   index row gives what the tool found, the printed pages, and a link to the report page of the place.
   The first page overview fills the rest of the page.
2. **One block per place, in page order.** First, a heading that says what the tool found, in fixed
   words: "“36” became “37”", "Words removed and words added", "Same words, different position",
   "Image changed". The agent's text never goes into the heading. Then the marked crops of the before
   page and the after page, at the full width of the page. They are side by side when the words stay
   10 pt or larger, and one above the other when not. A crop has whole lines. The crop of a table row
   also has the column headings and the caption. When the table is too long for one crop, they come as
   a separate crop above it, with a grey strip that says "rows of the table not shown". Then, under the
   crops, the agent's claim, or "Reason unknown". Each block has a link back to the summary. A block
   taller than a page goes on onto the next page. It is never made smaller than 10 pt. Before and after
   side by side each break between two of their own lines, because their lines are not always at the
   same height. The next page repeats the heading, the before and after labels and the link.
3. **Page overviews.** One page for each pair of pages with a changed place, also the second page of a
   place that crosses a page break. Both pages are faded, and each place is at full contrast, boxed and
   numbered. Under it, links to the places.

The viewer also lists each place as a bookmark.

The list is printed first, before the report is made, for the agent that runs the tool. It has one
line per place, with tabs between the fields. The example pair gives:

```text
before	examples/before.pdf	3 pages
after	examples/after.pdf	3 pages
place	before page	after page	change	before text	after text
1	i (1)	i (1)	replaced	36	37
2	i (1)	i (1)	replaced	여섯	일곱
3	1 (2)	1 (2)	replaced	gravel	grass
4	1 (2)	1 (2)	removed and added	old logger is kept in the shed as a spare. The	A second gateway was installed in May to reach…
5	1 (2)	1 (2)	replaced	22.4	23.0
6	1 (2)	1 (2)	moved	The readings of the sensors at forty…	The readings of the sensors at forty…
7	1 (2)	1 (2)	image changed
not marked: 0 spacing-only runs, 6 page numbers, 0 running-head rows, 0 leader dots (both documents)
not compared: changes in drawings that have no words
```

- A page is its printed number with its index in brackets, `i (1)`, or the index alone.
- The change is one of: `replaced`, `removed`, `added`, `removed and added`, `spacing changed`,
  `moved`, `resized`, `image changed`, `image added`, `image removed`, `marked by hand`.
- A text field has at most 48 characters. `…` marks the place where words were left out.
- When the report is written, two more lines follow: `report: PATH` and `reasons: N given, M unknown`.
  Progress messages go to the error output.

Each mark has its own shape, so that it can be read without colour:

| Kind | Meaning | Before side | After side |
| --- | --- | --- | --- |
| removed | words on the before side only | red tint, struck through | red caret where they were |
| added | words on the after side only | green caret where they go | green tint, underlined |
| replaced | both | red tint, struck through | green tint, underlined |
| moved | the same words, without spaces, at another place | blue outline round each line | blue outline round each line |
| resized | the same words, more than 8 % taller or shorter | blue outline | blue outline |
| image | an embedded image whose content changed, was removed or was added | thick orange frame round the area that differs | thick orange frame round the area that differs |
| box | `--box` | blue outline and label | blue outline and label |

Place numbers, borders and the before and after labels are dark grey.

## What it does not see

- **Drawings without words.** A change in the lines of a vector drawing is not found. Only the words in
  the drawing are compared. Use `--box`. An embedded image is compared as a whole, and the report frames
  the area where its pixels differ strongly in any colour. "Only the framed area differs" is said only
  when every pixel outside the frame is the same. Otherwise the report gives the largest difference
  outside the frame, for example "by up to 8 of 255".
- **Why a change was made.** The tool shows what changed. The reason comes from `--explain`, and it is
  only as good as the agent that wrote it.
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

1. LibreOffice or Ghostscript converts supported source files to PDF when needed.
   `pdftotext -bbox-layout` gives each word with its box. `pdfinfo` checks each PDF. A PDF without `%%EOF` at
   its end may still be writing.
2. **Reading order.** Each page is cut recursively, at the level of words. A region is split at the
   gap between two columns of running text, and the columns are read from left to right. Such a gap
   is a strip at least 0.6 word heights wide with no word in it, and it counts only when lines before
   it (3, or one less than the region has when it is shorter) and one line or more after it have 4
   words or more that are not numbers. So a table whose cells hold sentences is read cell by cell, and
   a sentence that wraps at another word in its cell is no change. The gaps
   between table columns do not count, because table cells are numbers and short words, so the rows
   of a table stay whole. A region without such a gap is split into bands at empty strips at least 0.8
   word heights high: a title, a table across both columns, a footnote. Bands next to each other with
   the same column gap are joined again, and so is a band that lies in one column (the rest of a long
   column beside a short one), so that the columns are read in order. Each part is cut again. This
   works on words, because pdftotext joins the lines of two columns when their baselines agree, and
   it gives each cell of a wide table as a line of its own. All pages make one sequence, so text pushed
   into the next column or onto the next page is no change. A move whose words all have the same text, page and
   place on both pages is not reported: only the reading order changed (a footnote beside text that
   flows into the next column).
   Compact tables can occupy one band. A caption on its own row, repeated column starts, and clear gaps identify their cells.
   The caption can be short and can sit above or below the table.
   These cells stay separate when a word wraps onto another line.
3. Hyphenated words at a line end are joined. In a row of several numbers (a table row), a number
   carries its rough place, so that of three equal cells the one that went is marked. In running text,
   this would make each reflow a change, so it applies only to table rows. A row with one number next
   to a row of several is a table row too, so that a cell that says "Not measured" and becomes "212"
   does not mark the unchanged number beside it. A row whose words are split into cells by 2 gaps or
   more of at least 1.5 word heights is a table row for the crop (step 7), also without numbers, and
   so are rows with one such gap next to each other (a label and one value), and the lines of cells.
   A place that is in a table on one side is in a table on both sides (a removed row).
4. `difflib.SequenceMatcher` aligns the two sequences in one pass.
5. A second pass finds moves: one to four removed runs and one to four added runs with the same text
   without spaces. A move of fewer than three words counts only within 30 words of its old place, so
   that two separate edits of a common word do not become one move.
6. `pdftohtml -xml` extracts each embedded image with its box. The images are compared by content hash,
   so an image that only moved is no change. A gone image and a new image at most three pages apart are
   one image replaced, nearest first.
7. Changes in one column less than three word heights apart make one place. Its crop is grown to whole
   rows, as wide as its rows, so that a short last line does not cut the line above it. When bands
   that are all short share a column gap, each band is a table row and its parts are cells: a crop
   with one cell takes the whole table row (the condition beside an edited action). For a table row, the crop also takes the rows near it, across gaps of up to 1.8 word heights and
   up to 5 word heights away, and stops after a caption ("Table 1:", "Fig. 2.", "표 1.", "그림 1:"). A
   caption has punctuation or the end of the line after its number, so "Table 1 gives …" is a sentence.
   It can be up to 5.4 word heights from the table. When rows of the table with numbers are past those
   5 word heights, a separate crop shows the far end of the table. Above: the caption (also with
   numbers, such as "at 25 and 50 percent load"), the first two rows of the table whatever they hold
   (headings, also in two rows or as years; with one heading row, the first row of data too), and then
   rows without numbers. Below: rows without numbers (notes). When no row of data is past those 5 word
   heights and the far end is a caption, the crop itself grows to the caption. A caption under a table
   that has 2 rows with several numbers among the 3 rows right under it is the caption of the next
   table, and it is left out (one such row can be a note, such as "means of 25 runs at 50 percent").
   A caption line that does not end with a full stop or a colon goes on in the next line, up to 3 lines.
   All lines of a caption are taken together, also when the caption is set a little apart.
   A nearby table caption above or below identifies longer cells when each band has text on both sides of the shared column gap.
   The crop then includes both complete cells, without a line-count limit.
   A caption that introduces a following table is excluded.
   Wrapped headings can cross the wider gap above the data when the table has a caption at either end.
   Each heading cell must fit within one data column. Boundaries lie halfway between adjacent data cells.
   At least two columns must contain headings. The complete heading block is retained for left, center, and right alignment.
   `pdftoppm` renders only the changed pages, at a resolution where words are about 30 px high. Pillow
   draws the marks.
8. **Words that only moved.** A paragraph that the text flow moves past a table comes out as a removed
   run in one place and an added run in another, often with a new sentence in the same run, so step 5
   finds no move. A run of 5 words and 15 characters or more that a removed run and an added run share
   is marked as moved. So are gaps of 3 words or fewer between two such runs, a table read in another
   order (10 shared words or more, and 70 % of the smaller run), and the rest of a replaced run that is
   the same text without spaces.
9. **Explanation.** For each place: a heading from what the tool found, one line on what changed when
   the heading does not say it, and the claim from `--explain`.
   A character that the first font cannot draw (Greek, math) is drawn in a fallback font. Math letters
   (`𝜌`, `𝑘`) are written as plain letters.
10. **The PDF.** The report pages are drawn with Pillow, reduced to 256 colours by median cut, and
    written as PNG data with the PNG predictors (FlateDecode), so the text in them stays sharp. Pillow's
    own PDF writer stores pages as JPEG, which blurs text. The index rows, the links back to the summary
    and the page overviews are PDF links, and each place is a bookmark. The file is written under
    another name and then renamed, so a reader never sees half of it.

## Tests

```sh
pip install -r requirements-dev.txt
python -m pytest
```

The tests never skip. They need poppler, Pillow, LibreOffice, and Ghostscript.
The tests also use `pdfimages`, which comes with poppler.

To run the complete suite in an isolated Linux container, use Docker from the repository folder:

```sh
docker build -f tests/Dockerfile -t visdiff-tests .
docker run --rm --network none visdiff-tests
```

The container includes the document converters and Korean fonts. It needs no GitHub connection.
The [verification record](docs/verification.md) describes the tested environments, failure controls, and rendered review.

- `tests/test_converters.py` converts every supported source format with real converters.
  It checks source preservation, separate outputs, revision inputs, and clear conversion failures.
  A compact Word table checks that both crops retain the caption, condition, and complete action.
- `tests/test_compact_tables.py` uses fixed renderings that previously reported false word movements after wrapping changed.
  These tests fail when compact cell separation is disabled.
  `tests/test_compact_table_controls.py` checks complete trailing cells and preserves the order of nearby prose.
  Short captions and captions below the table must preserve real edits without reporting unchanged words as moved.
- `tests/test_report_text.py` extracts Korean claims and long claims from the report.
  It fails if a claim word is missing, repeated, or out of order.
- `tests/test_output_safety.py` checks input protection, unrelated output files, and distinct report names.
  `tests/test_workflow.py` rejects reasons for places that do not exist.

- `tests/test_synthetic.py` writes small PDFs with `tests/pdfgen.py`, each with one planted change, and
  checks the kind and the place of the result. Each rule was switched off in turn, and its test failed:
  the move rule, the number place, the page-number band, the resize limit, the column gap, the
  running-head rule, the moved words, the colour reduction, the PNG predictor, the rule that
  `--explain` is required, the rule that moved text needs a line too, the `unknown` line, the list
  printed before the report is made, the heading that does not take the claim, the overviews of every
  page of a place, the frame round the area of an image that differs (also a change in one colour),
  the sentence about faint differences outside the frame, the caption and headings of a long table,
  the page break between two lines with the repeated heading and link, the page break of each side at
  its own lines, the 10 pt minimum, headings that are numbers or in two rows, a caption with numbers,
  the caption of the next table (also after a wider gap), a short table whose caption is far from
  the change, a table alone on its page with wide columns, a note with numbers under the caption, and
  captions in two lines above and under the table, also set apart from the headings.
- `tests/data/` has pairs made with reportlab in independent reviews. Two columns of text with a long
  table in one column, and with a table across both columns: the after text is set 7 pt narrower, and
  one table value changed. The tests check that only that value is reported, and that the crop of the
  table across both columns has its row label and headings. Three more pairs have no changed word: a
  numbered list with a short last column, a footnote, and references that end near the bottom of the
  first column. The tests check that nothing is reported. From the seventh review: a table across both
  columns with labels of four words, a missing value that is filled, and a table of words across both
  columns, with and without an edit. From the eighth review: tables with sentences in their cells,
  set narrower, with and without an edit; a table of a label and one number in each row; and a
  paragraph whose short last line changed.
  The resumed review added long prose cells with and without an edit, plus a numeric table with a wrapped heading.
  These pairs check complete conditions, actions, captions, measurement names, and units on both sides.
  Generated controls check longer headings and keep ordinary parallel paragraphs in separate crops.
  Further pairs cover captions below long cells and wrapped headings with centered or right-aligned text.
  A control rejects the caption of a following table when the changed text consists of ordinary parallel paragraphs.
  Wrapped captions also have first-row and last-row edits, plus an unchanged reflow control.
  Three-column tables check all heading lines, including units, with centered and right-aligned text.
  A short-column fixture checks that separating captions does not change the reading order beside ordinary text.
- `tests/test_fixtures.py` uses the example pair in `examples/`, a two-column note built with XeLaTeX.
  `examples/expected.txt` lists the planted edits, written from the source. The test checks both
  directions: each planted edit is found on its printed page, and each change that visdiff reports is
  a planted edit. The test fails on the old reading order (lines of two columns joined), with the two
  PDFs swapped, with any one edit taken out of the list, and with a wrong page in the list. Two more
  tests check the table crop on both sides (it fails without the table rule, without the stop at
  the caption, with an extra crop of the text above the table, and with the body text above the table
  in the crop) and the links and bookmarks of the report.
- `tests/test_separation.py` runs a copy of `visdiff.py` in another folder with `python -I`, and runs
  the `visdiff` wrapper.

To change the example, edit `examples/source/example.tex` and run `examples/build.sh`. The build needs
XeLaTeX, the NanumBarunGothic font, and Python with Pillow. Then update `examples/expected.txt` from the
source, not from the output of visdiff.

## License

MIT. See [LICENSE](LICENSE).
