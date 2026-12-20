import pytest

from extensions.mail.recommendations import Recommendation, discover_recommendations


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
    Recommendation(
      "Paging & the keyboard",
      "https://publisher.example.org/paging?edition=2",
      "Engineering Dispatch",
      "Includes a keyboard example.",
    ),
    Recommendation(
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
    Recommendation(
      "Field guide",
      "https://example.org/field-guide",
      "Research",
      "A tour of common patterns.",
    ),
    Recommendation(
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
    Recommendation(
      "Library [2026]",
      "https://example.org/wiki/Library_(2026)?lang=en",
      "Tools",
      "An overview of stable releases. Use the examples to get started.",
    ),
    Recommendation(
      "Cheat sheet",
      "https://example.org/cheat-sheet",
      "Tools",
      "Keyboard table.",
    ),
    Recommendation("Reference", "https://example.org/reference#syntax", "Tools", None),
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
    <h3><a href="https://example.org/partner">A flattering description</a></h3>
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
    Recommendation("A keepsake", "https://example.org/article", "Articles", None),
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
    Recommendation("Same destination", "https://publisher.example.org", None, None),
    Recommendation("Text only", "https://publisher.example.org/text-only", None, None),
    Recommendation("HTML only", "https://publisher.example.org/html-only", None, None),
  ]


def test_missing_bodies_are_empty():
  assert discover_recommendations(html=None, text=None) == []
