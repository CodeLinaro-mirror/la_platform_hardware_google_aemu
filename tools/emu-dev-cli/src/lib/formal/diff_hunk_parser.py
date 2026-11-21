# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Internal pure zero-I/O hunk/file builders for `lib.formal.diff_spans`."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Final

from lib.formal.anchor_primitives import DiffFileKind
from lib.formal.diff_header_validator import (
    apply_extended_header,
    apply_text_header,
    make_diff_error,
)
from lib.formal.diff_span_types import DiffHunkSpan, FileDiffLineSpans

__PURE_ZERO_IO__: Final[bool] = True

HUNK_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:[ \t]?(.*))?$",
    re.ASCII,
)
GIT_BINARY_STANZA_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:literal|delta) \d+$",
    re.ASCII,
)
GIT_BASE85_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z][0-9A-Za-z!#$%&()*+\-;<=>?@^_`{|}~]+$",
    re.ASCII,
)


@dataclass
class HunkBuilder:
    """Mutable builder accumulating lines for one active unified diff hunk."""

    hunk_index: int
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    section_header: str
    old_line: int
    new_line: int
    old_rem: int
    new_rem: int
    pre_removed: list[int] = field(default_factory=list)
    post_added: list[int] = field(default_factory=list)
    old_no_newline: bool = False
    new_no_newline: bool = False
    last_tag: str | None = None

    @property
    def active(self) -> bool:
        return self.old_rem > 0 or self.new_rem > 0

    def to_span(self) -> DiffHunkSpan:
        return DiffHunkSpan(
            hunk_index=self.hunk_index,
            old_start=self.old_start,
            old_count=self.old_count,
            new_start=self.new_start,
            new_count=self.new_count,
            pre_removed_lines=tuple(self.pre_removed),
            post_added_lines=tuple(self.post_added),
            section_header=self.section_header,
            old_no_newline_at_eof=self.old_no_newline,
            new_no_newline_at_eof=self.new_no_newline,
        )


@dataclass
class FileBuilder:
    """Mutable builder accumulating headers and hunks for one diff file."""

    old_path: str | None = None
    new_path: str | None = None
    has_git_header: bool = False
    git_header_raw: str = ""
    ambiguous_git_header: bool = False
    is_no_prefix: bool = False
    rename_from: str | None = None
    rename_to: str | None = None
    copy_from: str | None = None
    copy_to: str | None = None
    saw_minus_header: bool = False
    saw_plus_header: bool = False
    is_new_file: bool = False
    is_deleted_file: bool = False
    is_binary: bool = False
    in_git_binary_patch: bool = False
    in_binary_stanza: bool = False
    saw_binary_stanza: bool = False
    is_rename: bool = False
    is_copy: bool = False
    similarity: int | None = None
    old_mode: str = ""
    new_mode: str = ""
    hunks: list[DiffHunkSpan] = field(default_factory=list)
    last_hunk: HunkBuilder | None = None
    header_line_no: int = 1

    def label(self) -> str:
        return self.new_path or self.old_path or f"<line {self.header_line_no}>"

    def apply_text_header(self, side: str, raw_value: str,
                          line_no: int) -> None:
        apply_text_header(self, side, raw_value, line_no)

    def flush_hunk(self, *, at_line: int) -> None:
        hb = self.last_hunk
        if hb is None:
            return
        if hb.active:
            raise make_diff_error(
                "TRUNCATED_DIFF_HUNK",
                f"Truncated hunk #{hb.hunk_index} in {self.label()!r} "
                f"before line {at_line}: old_rem={hb.old_rem}, "
                f"new_rem={hb.new_rem}.",
                "Regenerate the complete diff without truncating body lines.",
                file=self.label(),
                hunk_index=hb.hunk_index,
                old_rem=hb.old_rem,
                new_rem=hb.new_rem,
                line_no=at_line,
            )
        self.hunks.append(hb.to_span())
        self.last_hunk = None

    def _validate_rename_copy_pairs(self) -> None:
        if self.is_rename and self.is_copy:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Cannot mix rename and copy headers in {self.label()!r}.",
                "Use either rename from/to or copy from/to per file entry.",
            )
        if (self.is_rename or self.is_copy) and (self.is_new_file or
                                                 self.is_deleted_file):
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Contradictory new/deleted file state with rename/copy in "
                f"{self.label()!r}.",
                "Do not combine new/deleted file headers with rename/copy.",
            )
        if self.is_rename and (self.rename_from is None or
                               self.rename_to is None):
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Incomplete rename header pair in {self.label()!r}.",
                "Include both 'rename from' and 'rename to'.",
            )
        if self.is_copy and (self.copy_from is None or self.copy_to is None):
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Incomplete copy header pair in {self.label()!r}.",
                "Include both 'copy from' and 'copy to'.",
            )
        if self.ambiguous_git_header:
            resolved = ((self.is_rename or self.is_copy) or
                        (self.saw_minus_header and self.saw_plus_header))
            if not resolved:
                raise make_diff_error(
                    "AMBIGUOUS_DIFF_HEADER",
                    f"Unresolved ambiguous header {self.git_header_raw!r}.",
                    "Include 'rename/copy from/to' or '---'/'+++' headers.",
                )
            src = self.old_path or ""
            dst = self.new_path or ""
            expected = f"diff --git a/{src} b/{dst}"
            if not src or not dst or self.git_header_raw != expected:
                raise make_diff_error(
                    "MALFORMED_DIFF_HEADER",
                    f"Resolved paths ({src!r}, {dst!r}) disagree with "
                    f"header {self.git_header_raw!r}.",
                    "Ensure extended header paths match 'diff --git'.",
                )

    def finalize(self, *, at_line: int) -> FileDiffLineSpans:
        self.flush_hunk(at_line=at_line)
        if self.saw_minus_header and not self.saw_plus_header:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Incomplete header for {self.label()!r}: saw '--- ' without "
                "'+++ '.",
                "Include both '--- <old>' and '+++ <new>' header lines.",
            )
        if self.in_git_binary_patch and not self.saw_binary_stanza:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Empty 'GIT binary patch' section in {self.label()!r}.",
                "Provide at least one literal/delta binary patch stanza.",
            )
        self._validate_rename_copy_pairs()
        old_p = None if self.is_new_file else self.old_path
        new_p = None if self.is_deleted_file else self.new_path
        if old_p is None and new_p is None:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Diff entry near line {self.header_line_no} has '/dev/null' "
                "on both sides.",
                "Ensure at least one path is a concrete relative file path.",
            )
        status: DiffFileKind
        if self.is_binary:
            status = "binary"
        elif self.is_rename:
            status = "renamed"
        elif self.is_copy:
            status = "copied"
        elif old_p is None:
            status = "added"
        elif new_p is None:
            status = "deleted"
        else:
            status = "modified"
        return FileDiffLineSpans(
            old_path=old_p,
            new_path=new_p,
            hunks=tuple(self.hunks),
            status=status,
            is_binary=self.is_binary,
            is_rename=self.is_rename,
            is_copy=self.is_copy,
            similarity=self.similarity,
            old_mode=self.old_mode,
            new_mode=self.new_mode,
        )


def apply_no_newline_marker(
    hb: HunkBuilder,
    *,
    file_label: str,
    line_no: int,
) -> None:
    """Records `\\ No newline at end of file` on the immediately prior side."""
    fix = "Emit at most one '\\ No newline at end of file' per side."
    if hb.last_tag == "-":
        if hb.old_no_newline:
            raise make_diff_error(
                "MALFORMED_DIFF_HUNK",
                f"Duplicate pre-image '\\ No newline' in {file_label!r} "
                f"hunk #{hb.hunk_index} at line {line_no}.",
                fix,
            )
        hb.old_no_newline = True
    elif hb.last_tag == "+":
        if hb.new_no_newline:
            raise make_diff_error(
                "MALFORMED_DIFF_HUNK",
                f"Duplicate post-image '\\ No newline' in {file_label!r} "
                f"hunk #{hb.hunk_index} at line {line_no}.",
                fix,
            )
        hb.new_no_newline = True
    elif hb.last_tag == " ":
        if hb.old_no_newline and hb.new_no_newline:
            raise make_diff_error(
                "MALFORMED_DIFF_HUNK",
                f"Duplicate context '\\ No newline' in {file_label!r} "
                f"hunk #{hb.hunk_index} at line {line_no}.",
                fix,
            )
        hb.old_no_newline = True
        hb.new_no_newline = True
    else:
        raise make_diff_error(
            "MALFORMED_DIFF_HUNK",
            f"Unexpected '\\ No newline' with no prior body line in "
            f"{file_label!r} at line {line_no}.",
            "Place '\\ No newline' immediately after '-', '+', or ' '.",
        )


def consume_hunk_body_line(
    hb: HunkBuilder,
    line: str,
    *,
    file_label: str,
    line_no: int,
) -> None:
    """Consumes one body line inside an active unified diff hunk."""
    # Localized git emits `\\ <translated no-newline text>` after a body line.
    if line.startswith("\\ "):
        apply_no_newline_marker(hb, file_label=file_label, line_no=line_no)
        return
    if not line:
        raise make_diff_error(
            "TRUNCATED_DIFF_HUNK",
            f"Empty unprefixed line inside {file_label!r} hunk "
            f"#{hb.hunk_index} at line {line_no} (old_rem={hb.old_rem}, "
            f"new_rem={hb.new_rem}).",
            "Blank context lines must retain a leading space (' ').",
        )
    tag = line[0]
    if tag == "-":
        if hb.old_rem <= 0:
            raise make_diff_error(
                "HUNK_LINE_COUNT_MISMATCH",
                f"Extra '-' line in {file_label!r} hunk #{hb.hunk_index} at "
                f"line {line_no} (old_count={hb.old_count}).",
                "Regenerate patch so '@@' old_count matches '-'/' ' lines.",
            )
        hb.pre_removed.append(hb.old_line)
        hb.old_line += 1
        hb.old_rem -= 1
    elif tag == "+":
        if hb.new_rem <= 0:
            raise make_diff_error(
                "HUNK_LINE_COUNT_MISMATCH",
                f"Extra '+' line in {file_label!r} hunk #{hb.hunk_index} at "
                f"line {line_no} (new_count={hb.new_count}).",
                "Regenerate patch so '@@' new_count matches '+'/' ' lines.",
            )
        hb.post_added.append(hb.new_line)
        hb.new_line += 1
        hb.new_rem -= 1
    elif tag == " ":
        if hb.old_rem <= 0 or hb.new_rem <= 0:
            raise make_diff_error(
                "HUNK_LINE_COUNT_MISMATCH",
                f"Extra context line in {file_label!r} hunk #{hb.hunk_index} "
                f"at line {line_no} (old_rem={hb.old_rem}, "
                f"new_rem={hb.new_rem}).",
                "Regenerate patch so '@@' counts match both sides.",
            )
        hb.old_line += 1
        hb.new_line += 1
        hb.old_rem -= 1
        hb.new_rem -= 1
    else:
        raise make_diff_error(
            "MALFORMED_DIFF_HUNK",
            f"Invalid body line prefix {tag!r} in {file_label!r} hunk "
            f"#{hb.hunk_index} at line {line_no}.",
            "Hunk body lines must start with '-', '+', ' ', or '\\ '.",
        )
    hb.last_tag = tag


__all__ = [
    "FileBuilder",
    "GIT_BASE85_LINE_RE",
    "GIT_BINARY_STANZA_RE",
    "HUNK_HEADER_RE",
    "HunkBuilder",
    "apply_extended_header",
    "apply_no_newline_marker",
    "consume_hunk_body_line",
    "make_diff_error",
]
