import pytest

from extensions.mail.recommendations import Reference, discover_references


def discover_recommendations(*, html, text):
  return [
    entry
    for entry in discover_references(html=html, text=text)
    if entry.role == "recommendation"
  ]


def test_dual_body_uses_direct_urls_and_preserves_editorial_context():
  html = f"""
  <table>
    <tr><td><h5>Engineering Dispatch</h5></td></tr>
    <tr><td><h5><a href="https://relay.example.org/route/{"a" * 110}/item">
        Paging &amp; the keyboard
    </a></h5></td></tr>
    <tr><td><p>&nbsp;</p></td></tr>
    <tr><td><p>Includes a <a href="https://relay.example.org/private?token=hidden">
        keyboard example</a>.</p></td></tr>
    <tr><td><h5><a href="https://publisher.example.org/design?id=7&amp;utm_medium=email">
        Layout review
    </a></h5></td></tr>
  </table>
  """
  text = """
##### [Paging &amp; the keyboard](https://publisher.example.org/paging?edition=2&utm_source=mail)

##### [Layout review](https://publisher.example.org/design?id=7)

A note from the editor.
"""

  assert discover_recommendations(html=html, text=text) == [
    Reference(
      "Paging & the keyboard",
      "https://publisher.example.org/paging?edition=2",
      "Engineering Dispatch",
      "Includes a keyboard example.",
    ),
    Reference(
      "Layout review",
      "https://publisher.example.org/design?id=7",
      "Engineering Dispatch",
      "A note from the editor.",
    ),
  ]


def test_html_only_keeps_structured_links_and_ignores_embedded_references():
  html = """
  <nav><ul><li><a href="https://example.org/about">About</a></li></ul></nav>
  <h2>Research</h2>
  <a href="https://example.org/field-guide"><h3>Field guide</h3></a>
  <p>A tour of <em>common patterns.</em></p>
  <p>Background reading on <a href="https://example.org/glossary">terminology</a>.</p>
  <p hidden><a href="https://example.org/preheader">Preview</a></p>
  <h3 style="display: none"><a href="https://example.org/invisible">Hidden item</a></h3>
  <ul>
    <li><a href="https://example.org/archive">Archive index</a> — browse older issues.</li>
  </ul>
  <h3><a href="https://example.org/first">First</a> and
      <a href="https://example.org/second">second</a></h3>
  <footer><h3><a href="https://example.org/about">About the publisher</a></h3></footer>
  """

  assert discover_recommendations(html=html, text=None) == [
    Reference(
      "Field guide",
      "https://example.org/field-guide",
      "Research",
      "A tour of common patterns.",
    ),
    Reference(
      "Archive index", "https://example.org/archive", "Research", "browse older issues."
    ),
  ]


def test_text_only_keeps_heading_and_list_titles_without_including_prose_links():
  text = """
## **Tools**

### [**Library [2026]**](https://example.org/wiki/Library_(2026)?lang=en "Article")

An overview of [stable releases](https://example.org/releases?token=secret).
Use the examples to get started.

- [Cheat sheet](<https://example.org/cheat-sheet?utm_source=x>) — Keyboard table.
- [Alternate sheet label](https://example.org/cheat-sheet)

A normal paragraph refers to [the release](https://example.org/release).
[Plain action link](https://example.org/action)

```markdown
### [Example in code](https://example.org/code)
```

### **[Reference](https://example.org/reference#syntax)**
"""

  assert discover_recommendations(html=None, text=text) == [
    Reference(
      "Library [2026]",
      "https://example.org/wiki/Library_(2026)?lang=en",
      "Tools",
      "An overview of stable releases. Use the examples to get started.",
    ),
    Reference(
      "Cheat sheet",
      "https://example.org/cheat-sheet",
      "Tools",
      "Keyboard table.",
    ),
    Reference("Reference", "https://example.org/reference#syntax", "Tools", None),
  ]


@pytest.mark.parametrize(
  "url",
  [
    "/relative",
    "mailto:reader@example.org",
    "https://reader:secret@example.org/article",
    "https://example.org:bad/article",
    "https://example.org/redirect?url=https%3A%2F%2Fpublisher.example.org%2Fstory",
    "https://example.org/?target=HTTPS%3A%2F%2Fpublisher.example.org%2Fstory",
    "https://clicks.example.org/article",
    "https://clicks.example.org./article",
    "https://%63licks.example.org/article",
    "https://bit.ly/article",
    "https://example.org/ad/partner",
    "https://example.org/unsubscribe",
    "https://example.org/share",
    "https://example.org/article?session_id=secret",
    "https://example.org/article?accessToken=secret",
    "https://example.org/article?X-Amz-Signature=secret",
    "https://example.org/article?subscriber_id=private",
    "https://example.org/article#access_token=secret",
    f"https://example.org/r/{'a' * 110}/item",
  ],
)
def test_non_editorial_or_private_destinations_are_excluded(url):
  assert (
    discover_recommendations(html=f'<h2><a href="{url}">Headline</a></h2>', text=None) == []
  )


def test_advertising_and_control_labels_override_the_other_body():
  html = """
  <div class="sponsor-card">
    <h3><a href="https://relay.example.org/CL0/encoded-destination/1/identifier">
      A flattering description
    </a></h3>
  </div>
  <h2>Articles</h2>
  <h3><a href="https://example.org/article">A keepsake</a></h3>
  """
  text = """
## Sponsored
### [An appealing product](https://example.org/product)

## Articles
### [A flattering description](https://example.org/partner)
### [[Sponsored] A different product](https://example.org/promo)
### [Unsubscribe](https://example.org/controls)
### [Share on LinkedIn](https://example.org/buttons)
### [View in browser](https://example.org/issue)
### [A keepsake](https://example.org/article)
"""

  assert discover_recommendations(html=html, text=text) == [
    Reference("A keepsake", "https://example.org/article", "Articles", None),
  ]


def test_complementary_bodies_drop_conflicts_and_keep_unambiguous_destinations():
  html = """
  <h2><a href="https://publisher.example.org/different">Same title</a></h2>
  <h2><a href="https://PUBLISHER.example.org/">Same destination</a></h2>
  <h2><a href="https://publisher.example.org/html-only">HTML only</a></h2>
  """
  text = """
## [Same title](https://publisher.example.org/unrelated)
## [Same destination](https://publisher.example.org)
## [Text only](https://publisher.example.org/text-only)
"""

  assert discover_recommendations(html=html, text=text) == [
    Reference("Same destination", "https://publisher.example.org", None, None, kind="site"),
    Reference("Text only", "https://publisher.example.org/text-only", None, None),
    Reference("HTML only", "https://publisher.example.org/html-only", None, None),
  ]


def test_missing_bodies_are_empty():
  assert discover_recommendations(html=None, text=None) == []


def test_meetup_event_urls_identify_actions_without_a_label_hint():
  text = """
  - [Python Night](https://www.meetup.com/example-python/events/123456789/)
  - [Data group calendar](https://meetup.com/example-data/events/)
  - [Conference report](https://writer.example/example-data/events/123456789/)
  """

  found = {
    item.url: (item.role, item.kind) for item in discover_references(html=None, text=text)
  }
  assert found == {
    "https://www.meetup.com/example-python/events/123456789/": ("action", "event"),
    "https://meetup.com/example-data/events/": ("recommendation", "web"),
    "https://writer.example/example-data/events/123456789/": ("recommendation", "web"),
  }


def test_discover_links_by_purpose_across_issue_formats():
  html = """
  <h2>Updates</h2>
  <div>There’s more in <a href="https://writer.example/notes">the article</a>.</div>
  <p><a href="https://calendly.com/example/demo">Book a demo</a></p>
  <p><a href="https://www.youtube.com/watch?v=abc">Demo video</a></p>
  <p>Take our <a href="https://survey.example/contact">survey</a>.</p>
  <div class="sponsor-card"><a href="https://sponsor.example/offer">Get a discount</a></div>
  <a href="https://reader.example/account">Unsubscribe</a>
  <a href="https://mailer.example/CL0/https:%2F%2Fgithub.com%2Feditor%2Ftool%2Fpull%2F42/1/identifier">#42</a>
  <a href="https://reader.example/article?subscriber_id=reader">Private link</a>
  """
  text = """
    Fixed an issue with layout. (#42 [https://github.com/editor/tool/pull/42] by
    https://github.com/contributor)
    See [the maintainer's post](https://x.com/contributor/status/123) for details.
  """
  found = {item.url: item for item in discover_references(html=html, text=text)}
  assert {key: (item.role, item.kind) for key, item in found.items()} == {
    "https://github.com/editor/tool/pull/42": ("inline", "pull_request"),
    "https://github.com/contributor": ("credit", "profile"),
    "https://x.com/contributor/status/123": ("inline", "post"),
    "https://writer.example/notes": ("inline", "web"),
    "https://calendly.com/example/demo": ("action", "event"),
    "https://www.youtube.com/watch?v=abc": ("inline", "video"),
    "https://survey.example/contact": ("action", "survey"),
    "https://sponsor.example/offer": ("promotion", "web"),
  }
  assert found["https://writer.example/notes"].section == "Updates"
  assert found["https://writer.example/notes"].note == "There’s more in the article."
  note = found["https://github.com/editor/tool/pull/42"].note
  assert note and "Fixed an issue" in note
