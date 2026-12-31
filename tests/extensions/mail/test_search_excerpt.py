from extensions.mail import reconcile


def test_collected_search_excerpt_prefers_matching_body_context():
  excerpt = reconcile._format_collected_excerpt(
    ["Older billing date 2025-12-01.", "Statement starts 2026-01-01 and ends 2026-01-31."],
    ["statement.zip [part 42]"],
    "Sender <billing@example.test>",
    "2026-01-01",
  )

  assert excerpt is not None
  assert "2026-01-01 and ends 2026-01-31" in excerpt
  assert "statement.zip [part 42]" in excerpt
  assert "Sender <billing@example.test>" not in excerpt


def test_collected_search_excerpt_uses_body_start_without_body_match():
  excerpt = reconcile._format_collected_excerpt(
    ["A different archived message."],
    [],
    "Sender <billing@example.test>",
    "missing phrase",
  )

  assert excerpt == "A different archived message."


def test_collected_search_excerpt_stays_within_source_hit_limit():
  excerpt = reconcile._format_collected_excerpt(
    ["match " + "x" * 900],
    [f"file-{index}.pdf [part {index}]" for index in range(20)],
    None,
    "match",
  )

  assert excerpt is not None
  assert len(excerpt) == 512
