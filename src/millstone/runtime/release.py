"""Validation for generated changelog entries."""

import re

_VERSION_HEADING = re.compile(
    r"^## \[((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\]"
    r"(?:[ \t]+-[ \t]+[0-9]{4}-[0-9]{2}-[0-9]{2})?[ \t]*\r?$",
    re.MULTILINE,
)
_SECTION_HEADING = re.compile(r"^#{1,2}[ \t]+", re.MULTILINE)


def prepare_changelog(original: str, proposal: str) -> tuple[str, str]:
    """Validate one new release entry and insert it without rewriting existing text."""
    old_headings = list(_VERSION_HEADING.finditer(original))
    old_versions = {heading[1] for heading in old_headings}
    proposal = proposal.replace("\r\n", "\n").strip()
    new_headings = [
        heading for heading in _VERSION_HEADING.finditer(proposal) if heading[1] not in old_versions
    ]
    if len(new_headings) != 1:
        raise ValueError("Expected exactly one new version heading in the changelog proposal.")

    heading = new_headings[0]
    version = heading[1]
    if old_versions and tuple(map(int, version.split("."))) <= max(
        tuple(map(int, old_version.split("."))) for old_version in old_versions
    ):
        raise ValueError(f"Proposed version {version} must be newer than the changelog history.")

    next_section = _SECTION_HEADING.search(proposal, heading.end())
    end = next_section.start() if next_section else len(proposal)
    if not proposal[heading.end() : end].strip():
        raise ValueError(f"Changelog entry for {version} is empty.")

    insertion = old_headings[0].start() if old_headings else len(original)
    before, after = original[:insertion], original[insertion:]
    proposed_before, proposed_after = proposal[: heading.start()].strip(), proposal[end:].strip()
    if proposed_before or proposed_after:
        expected_before = before.strip().removeprefix("\ufeff") if original else "# Changelog"
        if proposed_before != expected_before.replace(
            "\r\n", "\n"
        ) or proposed_after != after.strip().replace("\r\n", "\n"):
            raise ValueError(
                "The changelog proposal changes existing content outside the new entry."
            )

    newline = "\r\n" if "\r\n" in original else "\n"
    if not original:
        before = f"# Changelog{newline}{newline}"
    elif before and not before.endswith(newline * 2):
        before += newline if before.endswith(newline) else newline * 2
    entry = proposal[heading.start() : end].rstrip().replace("\n", newline) + newline
    return version, before + entry + (newline + after if after else "")
