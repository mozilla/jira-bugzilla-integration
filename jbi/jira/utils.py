import logging

import pypandoc  # type: ignore

logging.getLogger("pypandoc").addHandler(logging.NullHandler())


def markdown_to_jira(markdown: str, max_length: int = 0) -> str:
    """
    Convert markdown content into Jira specific markup language.
    """
    jira_output = pypandoc.convert_text(markdown, "jira", format="gfm").strip()
    if max_length > 0:
        # Jira counts UTF-16 code units, not Python Unicode code points.
        jira_utf16 = jira_output.encode("utf-16-le")
        if len(jira_utf16) > max_length * 2:
            truncated = jira_utf16[: max_length * 2]
            # Dropping a trailing half of a surrogate pair preserves valid Unicode.
            jira_output = truncated.decode("utf-16-le", errors="ignore")
            # Retain existing word-boundary truncation behavior.
            jira_output = jira_output.rsplit(maxsplit=1)[0] if jira_output else ""
    return jira_output  # type: ignore
