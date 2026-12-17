# PowerPoint templates

Admins can upload PowerPoint templates. When a user exports a chat as a presentation and picks a template, the converter (`amplify-lambda/converters/docconverter.py`) runs

```
pandoc input.md --reference-doc <template>.pptx -o output.pptx
```

The template supplies the theme, fonts, colours, backgrounds and slide layouts. Pandoc supplies the slides. This page says what a template must contain so pandoc can use it, how to build or adapt one, and what happens when it does not fit.

## How a template gets from upload to use

1. The admin interface asks the admin service for a presigned S3 URL (`generate_presigned_url_for_upload` in `amplify-lambda-admin/service/core.py`). That function only checks that the file name ends in `.pptx`. The browser then uploads the file straight to `powerPointTemplates/<file name>` in the consolidation bucket, so the file is not inspected at that point.
2. The upload raises an S3 `ObjectCreated` event for the `powerPointTemplates/` prefix (`.pptx` suffix). `handlePptxUpload` (`amplify-lambda/powerpoints/core.py`) adds the template to the list stored in the admin DynamoDB table (`config_id = powerPointTemplates`) with its availability and groups. It also checks the template (see "Validation" below).
3. At export time the converter downloads the chosen template and runs pandoc with it.

## What pandoc needs from a template

Pandoc picks one slide layout per slide, based on what is on the slide.

| Layout name | Pandoc uses it for | Placeholders pandoc looks for |
|---|---|---|
| Title Slide | The first slide, built from the document `title`, `author` and `date` | Title (`ctrTitle`), Subtitle (`subTitle`), Date |
| Title and Content | Any slide that does not match another layout (the normal bullet slide) | Title, one Content placeholder |
| Section Header | A heading above the slide level, which becomes a divider slide | Title |
| Two Content | A two-column slide (a `columns` div with two `column` divs) | Title, two Content placeholders |
| Comparison | A two-column slide where a column has text followed by an image or table | Title, two Text placeholders, two Content placeholders |
| Content with Caption | A slide with text followed by an image or table | Title, one Text placeholder, one Content placeholder |
| Blank | A slide with no content, for example only speaker notes | none |

In PowerPoint's slide master view, "Content" is the generic placeholder (`Click to add text` with the small icons for a table, chart or picture). In the file it is a placeholder with no `type` attribute. "Text" is a placeholder of type `body`. A layout has to use these placeholder kinds for pandoc to find them.

The details of the layout choice are in the pandoc manual, section "PowerPoint layout choice", and under `--reference-doc`.

### Two behaviours, depending on the pandoc version

How strictly pandoc checks this depends on its version. The pandoc binary in this repository (`misc_deployment_files/pandoc_layer.zip`) is **pandoc 2.7.2**. The deployed Lambda layer comes from the SSM parameter `/amplify/<stage>/PANDOC_LAMBDA_LAYER_ARN`, and which version it holds could not be checked from this repository. Build templates that satisfy both rules:

* **Pandoc 2.7.2** ignores layout names and uses the **first four layouts** of the template, by position: 1 Title Slide, 2 Title and Content, 3 Section Header, 4 Two Content. Its own documentation says the template "should begin with" these. If layout 2 has no Content placeholder the conversion fails with `Could not find shape for Powerpoint content`.
* **Current pandoc** (checked with 3.14) looks the seven layouts up **by name**, case-insensitively, and uses the first layout found with each name. A layout that is missing is not an error: pandoc warns (`Couldn't find layout named "..." in provided reference doc. Falling back to the default included with pandoc.`) and uses its own layout for those slides, so they do not get the template's styling. A layout that exists but lacks the Content placeholder it needs fails the conversion with `Could not find a 0th placeholder of type obj (or nothing)`.

So a template is safe when:

1. The first four layouts, in order, are named exactly `Title Slide`, `Title and Content`, `Section Header`, `Two Content`.
2. Layouts named `Comparison`, `Content with Caption` and `Blank` also exist.
3. Each layout has the placeholders in the table above.

Other layouts (for example `Title Only` or `Picture with Caption`) are allowed and ignored. If a conversion with the template fails, the converter retries without the template and the user gets a deck in the default style. If it fails even then, the converter writes the error text next to the output (`conversion/output/<email>/<id>.error`) for the client to pick up.

## Building or adapting a template

The seven templates in `misc_deployment_files/templates/` (`celestial`, `frame`, `gallery`, `integral`, `ion`, `parcel`, `vapor`) all meet the rules above and are the reference. They are plain `.pptx` files. No script in this repository deploys them; upload them through the admin interface like any other template.

To make your own:

* **From a PowerPoint theme.** Pandoc's documentation says templates that ship with Microsoft PowerPoint, and most templates derived from them, already have these layouts. Check the order yourself. Open **View > Slide Master** and check the layout names and their order in the left pane. Rename or reorder layouts if needed, and keep the Content placeholders. Do not delete the Content placeholder from a layout; restyle it instead.
* **From pandoc's default.** `pandoc -o custom-reference.pptx --print-default-data-file reference.pptx` writes pandoc's own reference document. Edit its slide master and layouts in PowerPoint (colours, fonts, backgrounds, logos) and keep the layout names and placeholders.
* **From a bundled template.** Copy one of the files above and change the theme.

Save as `.pptx` (not `.potx`; the upload only accepts a `.pptx` file name).

### Try a template before uploading it

With pandoc installed:

```
printf '%% Deck\n\n# Section\n\n## Bullets\n\n- a\n- b\n\n## Columns\n\n::: columns\n::: column\nLeft\n:::\n::: column\nRight\n:::\n:::\n' > deck.md
pandoc deck.md --reference-doc my-template.pptx -o out.pptx
```

Pandoc prints a `[WARNING] Powerpoint template warning` line for each layout it could not find, and an error if a layout lacks a required placeholder. Open `out.pptx` to check the styling.

## Validation

After an upload, `handlePptxUpload` reads the template and checks it with `amplify-lambda/powerpoints/template_validation.py` (Python standard library only). It reports:

* the file is not a valid `.pptx`;
* layouts that are missing, by name;
* the first four layouts are not the required ones in the required order;
* a layout lacks the Content or Text placeholders pandoc needs (the conversion will fail);
* a layout has no title placeholder (slide headings will be dropped).

The result is a **warning in the CloudWatch log** of the `handlePptxUpload` function, starting with `PowerPoint template '<name>' may not convert correctly:`. The problem list is also stored on the template's entry in the admin config as `validationProblems` (an empty list means the check found nothing; the field is absent when the template was not checked, for example templates uploaded before this was added, or when the file could not be read). It is returned with the admin template list so the admin interface can show it. Uploading the template again replaces the stored result. Validation does not reject the upload: a template with problems is still registered and still appears in the list. If the check itself fails (for example the object cannot be read), that is logged and registration continues.

When the converter cannot apply the chosen template (it could not be downloaded, or pandoc only succeeded after the template was dropped), it logs `Template '<name>' could not be used and the default style was applied instead` in the converter function's log and writes a small `conversion/output/<user>/<id>.warning` marker before the converted file. The conversion response includes a `warningUrl` for that marker next to `errorUrl`, so a client can tell the user the template was not applied. A `.error` marker still means the conversion itself failed.
