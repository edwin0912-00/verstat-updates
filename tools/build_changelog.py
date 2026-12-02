#!/usr/bin/env python3
"""Deterministic changelog generator for Variator builds.

Reads (strictly read-only):
  1. Sparkle appcast feeds across full git history of verstat-updates.
  2. Per-build whats-new/releases/<build>.json and docs/RELEASE_NOTES_<build>.md
     from HEAD of the product repo.
  3. Git tags of the product repo (only to fill missing version/date metadata).

Writes:
  .artifacts/tmp-changelog/CHANGELOG_BY_BUILD.md (byte-identical across runs).
"""

from __future__ import annotations

import argparse
import email.utils
import html
from html.parser import HTMLParser
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
NS = {"sparkle": SPARKLE_NS}

DEFAULT_PRODUCT_REPO = "/Users/airliner/Desktop/Codex/variator-buildA"
DEFAULT_UPDATES_REPO = "/Users/airliner/Desktop/Codex/verstat-updates"
DEFAULT_OUTPUT = (
    "/Users/airliner/Desktop/Codex/variator-buildA/.artifacts/tmp-changelog/CHANGELOG_BY_BUILD.md"
)

CHANNEL_INFO: Dict[str, Tuple[str, str]] = {
    "m/sync.xml": ("sync", "team public"),
    "variator/appcast.xml": ("variator", "team public"),
    "appcast.xml": ("appcast", "team public"),
    "astra/appcast.xml": ("astra", "team channel"),
    "astra-dev-alpha/appcast.xml": ("astra-dev-alpha", "team channel"),
    "m/qa.xml": ("qa", "test-only"),
    "astra-auto-qa/appcast.xml": ("astra-auto-qa", "test-only"),
}

CHANNEL_ORDER = [
    "sync",
    "variator",
    "appcast",
    "astra",
    "astra-dev-alpha",
    "qa",
    "astra-auto-qa",
]

CHANNEL_PRIORITY = {name: idx for idx, name in enumerate(CHANNEL_ORDER)}


@dataclass
class BuildRecord:
    build: int
    version: Optional[str] = None
    channels: Dict[str, str] = field(default_factory=dict)  # channel_name -> first YYYY-MM-DD
    channel_roles: Dict[str, str] = field(default_factory=dict)  # channel_name -> role label
    earliest_pub_ts: Optional[float] = None
    earliest_pub_date: Optional[str] = None
    feed_notes: Dict[str, str] = field(default_factory=dict)  # channel_name -> latest description/notes
    whats_new: Optional[dict] = None
    release_notes_md: Optional[str] = None
    tag_version: Optional[str] = None
    tag_date: Optional[str] = None


def run_git(repo: str, args: List[str], allow_fail: bool = False) -> Tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0 and not allow_fail:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {proc.stderr.strip()}")
    return proc.returncode, proc.stdout


def clean_text(text: str) -> str:
    """Unescape HTML entities, strip residual HTML tags, remove em/en dashes, normalize whitespace."""
    if not text:
        return ""
    s = html.unescape(text)
    # Strip any residual HTML tags
    s = re.sub(r"<[^>]+>", "", s)
    # Replace em dash (\u2014) and en dash (\u2013) with comma or colon
    s = re.sub(r"\s*[\u2014\u2013]\s*", ", ", s)
    # Clean up awkward punctuation combinations like ", ," or ": ," or "(, "
    s = re.sub(r",\s*,+", ",", s)
    s = re.sub(r":\s*,", ":", s)
    s = re.sub(r"\(\s*,\s*", "(", s)
    s = re.sub(r"\s+,", ",", s)
    # Normalize internal whitespace
    s = re.sub(r"[ \t\r\n]+", " ", s).strip()
    return s


def contains_studio(text: str) -> bool:
    return "studio" in text.lower()


def channel_for_path(path: str) -> Tuple[str, str]:
    if path in CHANNEL_INFO:
        return CHANNEL_INFO[path]
    if path.startswith("m/") and path.endswith(".xml"):
        name = path[2:-4]
        role = "test-only" if "qa" in name.lower() else "team channel"
        return name, role
    if path.endswith("/appcast.xml"):
        name = path.rsplit("/", 1)[0]
        role = "test-only" if "qa" in name.lower() else "team channel"
        return name, role
    return Path(path).stem, "team channel"


def parse_pubdate(raw: Optional[str]) -> Tuple[Optional[str], Optional[float]]:
    if not raw or not raw.strip():
        return None, None
    try:
        dt = email.utils.parsedate_to_datetime(raw.strip())
        date_str = dt.strftime("%Y-%m-%d")
        ts = dt.timestamp() if dt.tzinfo is not None else None
        return date_str, ts
    except Exception:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", raw)
        if m:
            return m.group(1), None
        return None, None


class FeedHTMLParser(HTMLParser):
    """Converts Sparkle HTML description into structured blocks (heading/paragraph/list item)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: List[Tuple[str, str]] = []
        self._stack: List[str] = []
        self._buf: List[str] = []
        self._block_tag: Optional[str] = None

    def _flush(self) -> None:
        txt = clean_text("".join(self._buf))
        self._buf = []
        if txt:
            kind = self._block_tag or "p"
            self.blocks.append((kind, txt))
        self._block_tag = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in ("h1", "h2", "h3", "h4", "p", "li"):
            self._flush()
            self._block_tag = t
        elif t == "br":
            self._buf.append(" ")
        self._stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("h1", "h2", "h3", "h4", "p", "li"):
            self._flush()
        if self._stack and self._stack[-1] == t:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        self._buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def parse_feed_notes(raw_html: str) -> Tuple[List[str], int]:
    """Convert feed description HTML/text into markdown lines, dropping items mentioning Studio."""
    if not raw_html or not raw_html.strip():
        return [], 0

    parser = FeedHTMLParser()
    parser.feed(raw_html)
    parser.close()

    blocks = parser.blocks
    if not blocks:
        plain = clean_text(raw_html)
        if not plain:
            return [], 0
        if contains_studio(plain):
            return [], 1
        return [f"- {plain}"], 0

    lines: List[str] = []
    dropped = 0
    i = 0
    while i < len(blocks):
        tag, text = blocks[i]
        # Skip redundant top-level "What's New in Variator ..." heading
        if tag in ("h1", "h2") and re.match(r"^what's new\b", text, re.IGNORECASE):
            i += 1
            continue

        if tag in ("h3", "h4"):
            # Pair subheading with following <p> if present
            if i + 1 < len(blocks) and blocks[i + 1][0] == "p":
                body = blocks[i + 1][1]
                combined = f"{text} {body}"
                if contains_studio(combined):
                    dropped += 1
                else:
                    lines.append(f"- **{text}** {body}")
                i += 2
                continue
            else:
                if contains_studio(text):
                    dropped += 1
                else:
                    lines.append(f"- **{text}**")
                i += 1
                continue

        if tag == "li":
            if contains_studio(text):
                dropped += 1
            else:
                lines.append(f"- {text}")
            i += 1
            continue

        # Paragraph or other heading
        if contains_studio(text):
            dropped += 1
        else:
            lines.append(f"- {text}")
        i += 1

    return lines, dropped


def parse_release_notes_md(md_text: str) -> Tuple[List[str], int]:
    """Extract bullets/paragraphs from docs/RELEASE_NOTES_<N>.md, dropping Studio items."""
    raw_lines = md_text.splitlines()
    out: List[str] = []
    dropped = 0

    i = 0
    n = len(raw_lines)
    while i < n:
        line = raw_lines[i].strip()
        if not line:
            i += 1
            continue

        # Skip horizontal rules
        if re.match(r"^[-*_]{3,}$", line):
            i += 1
            continue

        # Skip top-level "# What's New ..." heading
        if line.startswith("# "):
            i += 1
            continue

        # Handle "## Heading" or "### Heading"
        m_head = re.match(r"^(#{2,4})\s+(.*)$", line)
        if m_head:
            heading = clean_text(m_head.group(2))
            # Check if immediately followed by a plain paragraph (non-bullet, non-heading)
            j = i + 1
            while j < n and not raw_lines[j].strip():
                j += 1
            para_lines: List[str] = []
            while j < n:
                nxt = raw_lines[j].strip()
                if not nxt or nxt.startswith("#") or re.match(r"^[-*]\s+", nxt) or re.match(r"^[-*_]{3,}$", nxt):
                    break
                para_lines.append(nxt)
                j += 1

            if para_lines:
                body = clean_text(" ".join(para_lines))
                combined = f"{heading} {body}"
                if contains_studio(combined):
                    dropped += 1
                elif heading and body:
                    out.append(f"- **{heading}** {body}")
                i = j
                continue
            else:
                # Section heading above bullets: skip if it contains Studio, otherwise omit decorative heading
                # (bullets below carry the actual change items)
                if contains_studio(heading):
                    dropped += 1
                i += 1
                continue

        # Handle markdown bullet "- ..." or "* ..."
        m_bul = re.match(r"^[-*]\s+(.*)$", line)
        if m_bul:
            bul_parts = [m_bul.group(1).strip()]
            j = i + 1
            while j < n:
                nxt_raw = raw_lines[j]
                nxt = nxt_raw.strip()
                if not nxt or nxt.startswith("#") or re.match(r"^[-*]\s+", nxt) or re.match(r"^[-*_]{3,}$", nxt):
                    break
                if nxt_raw.startswith("  ") or nxt_raw.startswith("\t"):
                    bul_parts.append(nxt)
                    j += 1
                else:
                    break
            text = clean_text(" ".join(bul_parts))
            if text:
                if contains_studio(text):
                    dropped += 1
                else:
                    out.append(f"- {text}")
            i = j
            continue

        # Standalone paragraph
        para_parts = [line]
        j = i + 1
        while j < n:
            nxt = raw_lines[j].strip()
            if not nxt or nxt.startswith("#") or re.match(r"^[-*]\s+", nxt) or re.match(r"^[-*_]{3,}$", nxt):
                break
            para_parts.append(nxt)
            j += 1
        text = clean_text(" ".join(para_parts))
        if text:
            if contains_studio(text):
                dropped += 1
            else:
                out.append(text)
        i = j

    return out, dropped


def parse_whats_new_items(wn: dict) -> Tuple[List[str], int]:
    """Extract bullets '**title** body' from whats-new JSON, dropping items mentioning Studio."""
    lines: List[str] = []
    dropped = 0
    items = wn.get("items") or []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = clean_text(str(item.get("title") or ""))
        body = clean_text(str(item.get("body") or ""))
        combined = f"{title} {body}".strip()
        if not combined:
            continue
        if contains_studio(combined):
            dropped += 1
            continue
        if title and body:
            lines.append(f"- **{title}** {body}")
        elif title:
            lines.append(f"- **{title}**")
        else:
            lines.append(f"- {body}")
    return lines, dropped


def collect_feeds(updates_repo: str) -> Tuple[Dict[int, BuildRecord], List[Tuple[str, str]]]:
    builds: Dict[int, BuildRecord] = {}
    parse_errors: List[Tuple[str, str]] = []

    _, all_files_out = run_git(updates_repo, ["log", "--all", "--name-only", "--pretty=format:"])
    xml_files = sorted(
        {
            f.strip()
            for f in all_files_out.splitlines()
            if f.strip().endswith(".xml") and not f.strip().startswith("tinyvoice/")
        }
    )

    for xf in xml_files:
        channel_name, channel_role = channel_for_path(xf)
        _, commits_out = run_git(updates_repo, ["log", "--format=%H", "--reverse", "--", xf])
        commits = [c.strip() for c in commits_out.splitlines() if c.strip()]

        for sha in commits:
            rc, content = run_git(updates_repo, ["show", f"{sha}:{xf}"], allow_fail=True)
            if rc != 0 or not content.strip():
                continue

            try:
                root = ET.fromstring(content)
            except ET.ParseError as exc:
                parse_errors.append((f"{xf}@{sha[:8]}", f"XML parse error: {exc}"))
                continue

            ch_elem = root.find("channel")
            if ch_elem is None:
                continue

            ch_title = (ch_elem.findtext("title") or "").strip()
            if "tinyvoice" in ch_title.lower():
                continue

            for item in ch_elem.findall("item"):
                raw_build = item.findtext("sparkle:version", namespaces=NS)
                enclosure = item.find("enclosure")
                if not raw_build and enclosure is not None:
                    raw_build = enclosure.attrib.get(f"{{{SPARKLE_NS}}}version")
                if not raw_build or not raw_build.strip().isdigit():
                    parse_errors.append(
                        (f"{xf}@{sha[:8]}", f"Non-integer or missing sparkle:version: {raw_build!r}")
                    )
                    continue

                bnum = int(raw_build.strip())
                rec = builds.get(bnum)
                if rec is None:
                    rec = BuildRecord(build=bnum)
                    builds[bnum] = rec

                short_ver = item.findtext("sparkle:shortVersionString", namespaces=NS)
                if not short_ver and enclosure is not None:
                    short_ver = enclosure.attrib.get(f"{{{SPARKLE_NS}}}shortVersionString")
                if short_ver and short_ver.strip():
                    rec.version = short_ver.strip()

                pub_date_str, pub_ts = parse_pubdate(item.findtext("pubDate"))
                if channel_name not in rec.channels:
                    rec.channels[channel_name] = pub_date_str or "unknown date"
                    rec.channel_roles[channel_name] = channel_role

                if pub_date_str:
                    if rec.earliest_pub_date is None:
                        rec.earliest_pub_date = pub_date_str
                        rec.earliest_pub_ts = pub_ts
                    elif pub_ts is not None and rec.earliest_pub_ts is not None:
                        if pub_ts < rec.earliest_pub_ts:
                            rec.earliest_pub_ts = pub_ts
                            rec.earliest_pub_date = pub_date_str
                    elif pub_date_str < rec.earliest_pub_date:
                        rec.earliest_pub_date = pub_date_str

                # Description or sparkle:releaseNotesLink (if local file in repo)
                desc = (item.findtext("description") or "").strip()
                if not desc:
                    rnl = (item.findtext("sparkle:releaseNotesLink", namespaces=NS) or "").strip()
                    if rnl and not rnl.startswith(("http://", "https://")):
                        rc_rnl, rnl_content = run_git(
                            updates_repo, ["show", f"{sha}:{rnl.lstrip('/')}"], allow_fail=True
                        )
                        if rc_rnl == 0 and rnl_content.strip():
                            desc = rnl_content.strip()
                if desc:
                    rec.feed_notes[channel_name] = desc

    return builds, parse_errors


def collect_product_notes(
    product_repo: str, builds: Dict[int, BuildRecord], parse_errors: List[Tuple[str, str]]
) -> None:
    # Read committed HEAD files only
    _, tree_out = run_git(
        product_repo, ["ls-tree", "-r", "--name-only", "HEAD", "--", "whats-new/releases", "docs"]
    )
    head_files = [f.strip() for f in tree_out.splitlines() if f.strip()]

    # 1. whats-new/releases/<build>.json
    for path in sorted(head_files):
        m = re.match(r"^whats-new/releases/(\d+)\.json$", path)
        if not m:
            continue
        bnum = int(m.group(1))
        rc, raw = run_git(product_repo, ["show", f"HEAD:{path}"], allow_fail=True)
        if rc != 0:
            parse_errors.append((path, "Failed to read from HEAD"))
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            parse_errors.append((path, f"JSON parse error: {exc}"))
            continue
        rec = builds.setdefault(bnum, BuildRecord(build=bnum))
        rec.whats_new = data

    # 2. docs/RELEASE_NOTES_<build>.md (ignore .html twins when .md exists)
    md_builds = set()
    for path in sorted(head_files):
        m = re.match(r"^docs/RELEASE_NOTES_(\d+)\.md$", path)
        if not m:
            continue
        bnum = int(m.group(1))
        md_builds.add(bnum)
        rc, raw = run_git(product_repo, ["show", f"HEAD:{path}"], allow_fail=True)
        if rc != 0:
            parse_errors.append((path, "Failed to read from HEAD"))
            continue
        rec = builds.setdefault(bnum, BuildRecord(build=bnum))
        rec.release_notes_md = raw

    # Check for orphan .html release notes without .md twin
    for path in sorted(head_files):
        m = re.match(r"^docs/RELEASE_NOTES_(\d+)\.html$", path)
        if not m:
            continue
        bnum = int(m.group(1))
        if bnum not in md_builds:
            rc, raw = run_git(product_repo, ["show", f"HEAD:{path}"], allow_fail=True)
            if rc == 0 and raw.strip():
                rec = builds.setdefault(bnum, BuildRecord(build=bnum))
                if not rec.feed_notes:
                    rec.feed_notes["release-notes-html"] = raw

    # 3. Git tags (optional fallback for version/date)
    _, tags_out = run_git(
        product_repo,
        ["for-each-ref", "--format=%(refname:short) %(creatordate:short)", "refs/tags"],
        allow_fail=True,
    )
    for line in tags_out.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        tag = parts[0]
        tdate = parts[1] if len(parts) > 1 else None
        # Match variator-v0.2.0-164, v0.4.0-1730, v0.4.1-2253
        m_ver = re.match(r"^(?:variator-)?v(\d+\.\d+(?:\.\d+)*)-(\d+)$", tag)
        if m_ver:
            ver, bnum = m_ver.group(1), int(m_ver.group(2))
            if bnum in builds:
                if not builds[bnum].tag_version:
                    builds[bnum].tag_version = ver
                if tdate and not builds[bnum].tag_date:
                    builds[bnum].tag_date = tdate
            continue
        # Match build/2818, live/2258
        m_num = re.match(r"^(?:build|live)/(\d+)$", tag)
        if m_num:
            bnum = int(m_num.group(1))
            if bnum in builds and tdate and not builds[bnum].tag_date:
                builds[bnum].tag_date = tdate


def resolve_version(rec: BuildRecord) -> str:
    if rec.whats_new and rec.whats_new.get("version"):
        return clean_text(str(rec.whats_new["version"]))
    if rec.version:
        return clean_text(rec.version)
    if rec.tag_version:
        return clean_text(rec.tag_version)
    if rec.release_notes_md:
        m = re.search(r"Variator\s+(\d+\.\d+(?:\.\d+)*)", rec.release_notes_md)
        if m:
            return m.group(1)
    return "unknown version"


def resolve_date(rec: BuildRecord) -> str:
    if rec.earliest_pub_date:
        return rec.earliest_pub_date
    if rec.whats_new and rec.whats_new.get("date"):
        return clean_text(str(rec.whats_new["date"]))
    if rec.tag_date:
        return rec.tag_date
    return "unknown date"


def format_channels_line(rec: BuildRecord) -> str:
    ordered = sorted(
        rec.channels.keys(),
        key=lambda ch: (CHANNEL_PRIORITY.get(ch, 999), ch),
    )
    parts = [f"{ch} ({rec.channel_roles[ch]}, {rec.channels[ch]})" for ch in ordered]
    return "Channels: " + ", ".join(parts)


def select_best_feed_notes(rec: BuildRecord) -> Optional[str]:
    if not rec.feed_notes:
        return None
    for ch in CHANNEL_ORDER:
        if ch in rec.feed_notes and rec.feed_notes[ch].strip():
            return rec.feed_notes[ch]
    for ch in sorted(rec.feed_notes.keys()):
        if rec.feed_notes[ch].strip():
            return rec.feed_notes[ch]
    return None


def render_build_notes(rec: BuildRecord) -> Tuple[List[str], str, int]:
    """Return (markdown_lines, source_kind, studio_dropped_count)."""
    if rec.whats_new is not None:
        lines, dropped = parse_whats_new_items(rec.whats_new)
        if lines:
            return lines, "whats-new", dropped
        # If whats-new had items only mentioning Studio or was empty, fall back to summary if clean
        summary = clean_text(str(rec.whats_new.get("summary") or ""))
        if summary and not contains_studio(summary):
            return [f"- {summary}"], "whats-new", dropped
        return ["No release notes were published for this build."], "none", dropped

    if rec.release_notes_md is not None:
        lines, dropped = parse_release_notes_md(rec.release_notes_md)
        if lines:
            return lines, "release-notes", dropped
        return ["No release notes were published for this build."], "none", dropped

    feed_raw = select_best_feed_notes(rec)
    if feed_raw is not None:
        lines, dropped = parse_feed_notes(feed_raw)
        if lines:
            return lines, "feed-only", dropped
        return ["No release notes were published for this build."], "none", dropped

    return ["No release notes were published for this build."], "none", 0


def build_changelog(product_repo: str, updates_repo: str, output_path: str) -> dict:
    builds, parse_errors = collect_feeds(updates_repo)
    collect_product_notes(product_repo, builds, parse_errors)

    published = sorted(
        [rec for rec in builds.values() if rec.channels],
        key=lambda r: r.build,
        reverse=True,
    )
    unpublished_with_notes = sorted(
        [
            rec
            for rec in builds.values()
            if not rec.channels and (rec.whats_new is not None or rec.release_notes_md is not None)
        ],
        key=lambda r: r.build,
        reverse=True,
    )

    stats = {
        "published_builds": len(published),
        "unpublished_builds_with_notes": len(unpublished_with_notes),
        "builds_per_channel": {},
        "source_counts_published": {
            "whats-new": 0,
            "release-notes": 0,
            "feed-only": 0,
            "none": 0,
        },
        "source_counts_unpublished": {
            "whats-new": 0,
            "release-notes": 0,
            "feed-only": 0,
            "none": 0,
        },
        "studio_dropped_published": 0,
        "studio_dropped_unpublished": 0,
        "studio_dropped_total": 0,
        "first_published_build": None,
        "last_published_build": None,
        "parse_errors": parse_errors,
    }

    channel_counts: Dict[str, int] = {}
    for rec in published:
        for ch in rec.channels:
            channel_counts[ch] = channel_counts.get(ch, 0) + 1
    stats["builds_per_channel"] = {
        ch: channel_counts[ch]
        for ch in sorted(channel_counts.keys(), key=lambda c: (CHANNEL_PRIORITY.get(c, 999), c))
    }

    if published:
        first_rec = published[-1]
        last_rec = published[0]
        stats["first_published_build"] = {
            "build": first_rec.build,
            "version": resolve_version(first_rec),
            "date": resolve_date(first_rec),
        }
        stats["last_published_build"] = {
            "build": last_rec.build,
            "version": resolve_version(last_rec),
            "date": resolve_date(last_rec),
        }

    out_lines: List[str] = [
        "# Variator Changelog by Build",
        "",
        (
            "Complete history of every published Variator build from the newest release back to the first, "
            "generated deterministically from Sparkle appcast feeds across the full git history of "
            "verstat-updates (m/sync.xml, variator/appcast.xml, astra/appcast.xml, "
            "astra-dev-alpha/appcast.xml, m/qa.xml, astra-auto-qa/appcast.xml) and per-build release notes "
            "in the product repository (whats-new/releases/*.json, docs/RELEASE_NOTES_*.md, and git tags). "
            "Regenerate with: `python3 .artifacts/tmp-changelog/build_changelog.py`."
        ),
        "",
    ]

    for rec in published:
        ver = resolve_version(rec)
        date = resolve_date(rec)
        notes_lines, src_kind, dropped = render_build_notes(rec)
        stats["source_counts_published"][src_kind] += 1
        stats["studio_dropped_published"] += dropped

        out_lines.append(f"## {ver} · build {rec.build} · {date}")
        out_lines.append("")
        out_lines.append(format_channels_line(rec))
        out_lines.append("")
        out_lines.extend(notes_lines)
        out_lines.append("")

    if unpublished_with_notes:
        out_lines.append("## Builds with notes that were never published")
        out_lines.append("")
        for rec in unpublished_with_notes:
            ver = resolve_version(rec)
            date = resolve_date(rec)
            notes_lines, src_kind, dropped = render_build_notes(rec)
            stats["source_counts_unpublished"][src_kind] += 1
            stats["studio_dropped_unpublished"] += dropped

            out_lines.append(f"### {ver} · build {rec.build} · {date}")
            out_lines.append("")
            out_lines.append("Channels: none (never published to any update feed)")
            out_lines.append("")
            out_lines.extend(notes_lines)
            out_lines.append("")

    stats["studio_dropped_total"] = (
        stats["studio_dropped_published"] + stats["studio_dropped_unpublished"]
    )

    content = "\n".join(out_lines).rstrip() + "\n"

    # Final safety assertion on text rules
    assert "\u2014" not in content, "Output contains em dash"
    assert "\u2013" not in content, "Output contains en dash"
    assert "studio" not in content.lower(), "Output contains 'studio'"

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(content, encoding="utf-8")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Variator CHANGELOG_BY_BUILD.md")
    parser.add_argument("--product-repo", default=DEFAULT_PRODUCT_REPO)
    parser.add_argument("--updates-repo", default=DEFAULT_UPDATES_REPO)
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--stats-json", default=None, help="Optional path to write JSON stats")
    args = parser.parse_args()

    stats = build_changelog(args.product_repo, args.updates_repo, args.output)
    if args.stats_json:
        Path(args.stats_json).write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
