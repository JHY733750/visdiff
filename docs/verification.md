# Verification of the document review workflow

This record describes the finishing review on 2026-12-16.
It applies to `visdiff.py` with this file hash:

```text
a09636ee6b12a230d72e4ed557aa5c1bd791c60879f93c71415707ffd6724aac
```

## Behavior checked

The agent first obtains the list of changed places.
It supplies a reason or `unknown` for every place, then generates one report for the person reviewing the document.
The report keeps visual evidence above the agent's claim.
Headings, labels, and claims are searchable, including Korean text.

The tests use real converters for every supported document, slide, and PostScript extension.
They check source preservation, input identification, conversion failures, separate temporary outputs, and time limits.
They also check that report output cannot replace an input or its explanation file.

## Table corrections

Changes in line wrapping previously caused false word movements in compact tables.
The correction separates table cells using repeated column positions and clear gaps.
It accepts short captions and captions above or below the table.
Continuation lines remain part of their cells, while surrounding prose keeps its reading order.

Linux exposed a separate caption fault with mixed English and Korean fonts.
Their different text heights caused the caption words to be read in the wrong order.
Caption detection now reads the first line from left to right.

Three saved renderings reproduce the failures without requiring the original fonts.
Disabling compact cell separation makes all three tests fail on false word movements.
Restoring the old caption ordering makes the Linux rendering test fail.
Additional controls require no reported edit when only wrapping changes.
They also require complete trailing cells and unchanged nearby prose.

## Measured environments

| Component | macOS | Isolated Ubuntu 24.04 |
| --- | --- | --- |
| Python | 3.11.9 | 3.12.3 |
| Pillow | 12.0.0 | 13.0.0 |
| Poppler | 26.08.0 | 24.02.0 |
| LibreOffice | 26.2.4.2 | 24.2.7.2 |
| Ghostscript | 10.03.0 | 10.02.1 |
| Complete test suite | 162 passed | 162 passed |

The Linux container ran with network access disabled.
The commands in [the testing instructions](../README.md#tests) reproduce that environment without GitHub.

A saved comparison check covered 391 records from 181 distinct input pairs.
Every expected change list and place count remained unchanged.
These historical comparisons supplement the repository tests; they are not part of the distributed test suite.

## Rendered review

Fresh reports covered Word tables, slide text and image changes, Korean claims, and the supplied document example.
The reviewer inspected compact cells, lower captions, long conditions, wrapped headings, units, and continuation pages.
The inspected reports retained complete context and showed each real replacement once.
A long claim retained all 550 test words once and in order, including its final Korean sentence.

## Scope

Converter output can differ from the original editing program because of fonts and layout rules.
Wordless vector changes still require manual boxes.
Source document crops remain images; only report text has the added searchable layer.
Standalone images and Hangul word processor files remain outside the supported input formats.
Generating a report does not establish that a person reviewed it.
