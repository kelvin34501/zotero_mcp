# Zotero MCP paper reading and illustrated notes

## Task and writing style

Read the user's selected paper through the connected `zotero_mcp` library. Complete the full reading first, then present **five-minute essentials → expanded explanation → technical details → sources**. Five minutes is the reading target for the opening section; preparation covers the paper's actual length.

Open with what the researchers studied, what they compared, and what they found. Describe observable actions in ordinary language. Write “the left arm aligns the plug with the socket.” Avoid metaphors, analogies, rhetorical openings, and lead-ins such as “the question the authors are asking is.” Introduce a technical term when the reader needs the distinction it makes. Write model parameter counts with an M or B suffix, such as 350M, 7B, or 552B.

Headings, paragraphs, lists, and captions must omit assistant-style commentary. The following rules apply to equivalent phrasing as well.

- Cut lead-ins such as “Let’s unpack this” and “The key takeaway is.” Start with the explanation or finding. Keep sequencing words when they describe steps in the method.
- Omit reassurances such as “Don’t let the equation intimidate you.” Explain the symbol or calculation the reader needs.
- Replace hype such as “effortlessly handles” with the observed action. For a single demonstration, write “The arm caught the ball.” For repeated trials, give the success rate and conditions if the paper reports them.
- Drop stock contrasts such as “It’s not about X. It’s about Y.” State the supported claim directly. When the paper tests competing explanations, give their predictions and the evidence that distinguishes them.

Use short noun phrases that name the subject, method, or experiment, such as “Success rate by demonstration count.” Put findings in the paragraph and avoid questions or conversational summaries as headings. Use the opening for the finding that matters most, then use the figure or experiment to explain it in more depth. Put each model next to its result, with the relevant denominator or test conditions. On rereading, cut phrases that only announce, reassure, or add emphasis. If the remaining claim is vague, supply an action, condition, or measurement from the paper. Revise any comparison that makes the reader look back to match a list of numbers to a list of names. Keep operational checks, permissions, and tool status in the working record.

Select details from the current paper and the user's research goal. Casual examples from earlier conversation help interpret those earlier questions; they are not a permanent checklist for subsequent papers.

Use headings, connected paragraphs, and useful lists, without tables. Use the ASCII hyphen `-` for dashes, ranges, and unordered Markdown list markers. Preserve arrows such as `→` for sequence or direction. Define essential terms briefly on first use. Omit AI-generation labels, comprehension exercises, and generic defensive disclaimers. Express limitations that materially affect a conclusion as concise, specific conditions of applicability.

## Step one: locate and read the complete paper

1. Identify the paper, version, and parent item with `zotero_search_items` and `zotero_get_item`. Find PDFs, appendices, and supplementary material with `zotero_get_children`, following `next_start` as needed. Read indexed text with the attachment key through `zotero_get_fulltext`, following `next_offset`.
2. Compare `indexed_pages`, `total_pages`, the contents list, and the text ending. If indexing is incomplete, proactively read the existing original PDF. Start with the attachment's local file link, filename, and key, then locate `storage/<attachment-key>/<filename>` in the mounted Zotero data directory. For differing path mappings, search known mounts by attachment key. Complete local discovery first and reuse the existing file.
3. Confirm the candidate's title, version, and page count, and compare its hash with the attachment MD5 when available. Treat storage files as read-only sources; keep extracted text, rendered pages, figure crops, and progress records in the project's ignored work directory. Perform Zotero library changes through its APIs.
4. Use `pdf_inspect` and `pdf_extract_text` for PDFs within configured roots. When the host provides local filesystem and Python access, PyMuPDF can also read the located storage file directly. MCP tools retain their configured root restrictions; host-local reading is a separate capability. Handle pagination and within-page truncation to obtain complete page content.
5. Read sequentially through the main text, appendices, and accompanying supplementary material. Include equations, figures, tables, footnotes, and the reference list in coverage. Use the reference list to understand source relationships; consult cited works further as the research question requires. Render image-dominated pages and important figures, and inspect captions, axes, legends, and the surrounding explanation. Resolve scrambled table or equation extraction against the rendered page.
6. Apply OCR to scanned pages or pages with insufficient extracted text, reusing existing results where possible. Use `pdf_list_jobs`, `pdf_job_status`, and `pdf_ocr_result` for saved work, and `pdf_start_ocr` for necessary pages. Check equations, numbers, and figure labels against the original page.
7. Maintain a reading record in the work directory with file identity, total pages, per-page extraction status, per-page reading status, visual checks, and supplementary-material completion. Track extraction separately from actual reading. Read long papers in chapter or page batches, saving section findings and detail locations after each batch, and continue through the end.

**Completion gate:** every main-text and appendix page has been read, accompanying supplementary material has been processed, key equations and figures have been checked, and each contents entry has a corresponding reading record. Produce and save the finished reading note after meeting this gate. If the original file is genuinely inaccessible, briefly identify the required path or capability, preserve completed preparation, and finish reading once access is available.

## Step two: build the explanation

Connect the method and evidence to the research question:

- Research motivation. Identify the observation, difficulty, or open question that prompted the study. Explain why resolving it matters, then introduce the objective and contribution.
- Whenever the paper presents a concrete method, specify what it takes and returns. Give the meaning and data type of each input and output. For tensors or arrays, give the shape, define each axis, and identify fixed and variable dimensions. For text, graphs, or sets, describe their elements and structure. Distinguish inference conditions and predictions from training-only supervision. When explaining a key module, connect its inputs and outputs to the overall method. Cite the supporting section, equation, figure, or implementation. Label derived dimensions and identify any dimensions or numeric precision (dtype) the source leaves unspecified.
- Method design rationale. For each key choice, identify the difficulty or constraint it addresses and explain why the chosen mechanism could address it. Connect essential equations to the implementation.
- Group experiments by the question they answer or the design choice they test. Prioritize the two or three groups most relevant to the central claim. Give each group a heading that names the comparison, such as “Success rate by demonstration count.” Cover all four elements within that group and explain why the comparison answers the question and how far the findings support the claim.
  - **Setting.** Identify the methods or conditions compared, what varied, and relevant controls such as trial counts or deployment settings.
  - **Dataset or benchmark.** Name the dataset or benchmark and the split, tasks, or subset actually evaluated. For a custom evaluation, describe how the authors obtained and selected the test samples or scenarios.
  - **Metric.** Explain what the metric measures. Give its denominator, units, aggregation, or direction of improvement when these affect interpretation.
  - **Result.** Pair each method and baseline with its outcome on the corresponding benchmark, metric, and condition. Cite the source figure, table, or section. For a qualitative study, describe what was examined, the assessment criteria, and what the authors observed. Identify important conditions or values the paper leaves unreported within the group.

Ground the research, method, and experimental rationales in the paper. When the authors leave a reason implicit, label a supported inference as analysis. If the evidence is insufficient, say the paper leaves the reason unspecified. Keep the explanation centered on mechanisms and findings, collecting detailed source information at the end.

## Step three: select paper-specific technical details

Choose implementation details that matter in this paper: data preparation and splits, input representations, module structure and tensor relationships, objectives, training settings, inference steps, control interfaces, experimental protocols, and ablations. Allocate detail according to its value for understanding and reproduction.

Give the key settings for each selected detail with a compact reference marker. When the paper explains why the authors chose a setting or what it does in the method, summarize what it says in a sentence or two alongside that detail. Technical categories are internal reading aids; each presented entry should be grounded in the current paper. Collect the few unresolved questions that materially affect reproduction at the end of the technical section, with concrete verification locations.

When official code is needed, inspect it through the host's actual browsing or code-reading capabilities and record the version, file, and symbol. Use settings corresponding to this paper and experiment, preserving substantive differences between versions.

## Step four: place figures beside the explanation

Select original figures that clarify the architecture, a key mechanism, or a central result, and place them beside the relevant expanded explanation. Render and crop the original PDF with PyMuPDF, retaining necessary axes, legends, panel labels, and readable text. Inspect each crop for figure identity, boundaries, orientation, and resolution. Save figures in an appropriate reading format such as PNG.

Give each figure its original number, a concise caption in the output language, and a sentence explaining what to observe. Use a source marker that maps to the paper location in the final sources section.

For a requested illustrated note or a repair, identify the paper and caption locations. Create the target note under the paper or read the existing note and its version. Keep its note key. The following sequence has been verified with the local Zotero API. The MCP tool `zotero_import_attachment` handles PDFs. A host with this package and an existing server-bound write grant can use `zotero_mcp.local_api.LocalAPI` for the image operations.

1. **Check existing images.** Read the note HTML and paginate its child attachments. Reuse an `embedded_image` key when the parent note, MIME type, and PNG content hash match. When repairing a note, insert only missing references at the corresponding captions.
2. **Upload a new figure.** Keep a stable request ID and attachment key per figure. Use `LibraryService.create(..., item_type="attachment", attachment=True)` to create an `imported_file` under the paper. Set `parentItem`, `title`, `filename`, and `contentType="image/png"`. Omit `collections` on child attachments. Authorize the new file at `/api/users/0/items/<image-key>/file` with its MD5, filename, byte count, millisecond mtime, and MIME type. Upload the PNG to the fixed local upload endpoint, register it, and read back the stored MD5. Use `If-None-Match: *` for authorization and registration and keep upload tokens private. The current local file endpoint accepts imported attachments, so keep the image in `imported_file` mode through registration.
3. **Convert the uploaded attachment.** Read its current version. In one PATCH set both `parentItem=<note-key>` and `linkMode="embedded_image"`, supplying that `version` and `If-Unmodified-Since-Version`. After an interruption or conflict, read the original key and check parent, mode, filename, and hash. Reuse a verified upload, skip a completed conversion, and stop writes to that figure on an unexpected change.
4. **Insert the figures.** Once all images are ready, reread the note. Preserve current content, captions, links, and its existing schema wrapper. Insert `<p><img data-attachment-key="actual-image-key" width="display-width" height="display-height" alt="figure description"></p>` before each caption, preserving aspect ratio. A new note can use `<div data-schema-version="9">…</div>`. Save all insertions in one versioned note update. On conflict, merge missing figures into the latest text. Continue to use the PDF attachment key for source-page links.
5. **Verify delivery.** Read back the HTML references and each attachment's parent note, link mode, and saved image content. When storage is readable, compare the stored bytes' hash with the source PNG. Reopen the note or render a preview that resolves the real attachment keys and check figure count, placement, proportions, and captions. If only text/PDF tools are available and the host also lacks an authorized local image-write path, retain the prepared draft and identify the missing capability.

See the [official file upload protocol](https://www.zotero.org/support/dev/web_api/v3/file_upload) for authorization, transfer, and registration, and [Zotero’s handleFileWrite implementation](https://github.com/zotero/zotero/blob/main/chrome/content/zotero/xpcom/server/server_localAPI.js) for the attachment mode check.

## Final presentation order

### 1. Five-minute essentials

Open with the observation or question that prompted the study and explain why it matters. Connect it to the core design and the reason for choosing it. Use the most informative experiment to explain why the authors tested the idea that way and what contribution the result supports. Keep this section readable in about five minutes so that the reader can form an overall understanding.

### 2. Expanded explanation

Explain each key method choice alongside its rationale and mechanism. Present each experiment group in its own subsection, keeping the setting, dataset, metric, and results together. Insert figures where they best connect concepts, modules, and findings.

### 3. Technical details

Organize important implementation settings, equations, data, and experimental protocols by topic. Use this section for deeper understanding and reproduction, collecting substantive follow-up questions at its end.

### 4. Sources

Finish with the full paper reference, Zotero item and PDF links, the section/equation/figure/table/page locations corresponding to reference markers, and any supplementary materials or code versions actually used. After checking page numbers, use `zotero://open-pdf/library/items/<attachment-key>?page=<PDF-page>` for navigation; distinguish PDF and printed page numbers. If useful, add a single brief coverage record here.

Deliver in the conversation by default. For a request to add or update a Zotero Note, save illustrated HTML in this order and read back the text and images. Report completion after full reading and illustrated delivery have finished.
