#!/usr/bin/env python3
"""Check the AUR packages of a single maintainer for upstream updates.

The maintainer is read from the top-level `maintainer` key in packages.toml (or from
`--maintainer`), and their package list is fetched live from the AUR maintainer API.

For each outdated package, a candidate PKGBUILD/.SRCINFO update is rendered onto an
`update/{pkgname}/{pkgver}` branch and pushed (unless `skip_build_check` is set in
packages.toml, in which case a GitHub issue with manual instructions is opened
instead). A separate CI job build-verifies the branch with `makepkg` in an Arch Linux
container and calls this script's `finalize` command to either open a PR (build
succeeded) or open a "Build failed" issue with the build log attached (build failed).
Issues are automatically closed once resolved. Stale entries in packages.toml
(packages no longer maintained on AUR) are removed together with their `pkgs/`
directory, and the change is committed back to the repository.

Usage:
    python check_updates.py detect [--dry-run] [--maintainer NAME]
    python check_updates.py finalize --pkgname NAME --pkgver VER --branch BRANCH \
        --status {success,failure} [--log-file PATH] [--dry-run]
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from urllib.parse import quote

from packaging.version import InvalidVersion, Version

# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------


def load_config(path: Path) -> tuple[dict, dict]:
    """Return `(settings, packages)` parsed from *path*.

    Top-level `[sections]` are package configurations; top-level scalar keys (e.g.
    `maintainer`) are instance settings and must never be mistaken for package names.
    """
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    settings = {k: v for k, v in raw.items() if not isinstance(v, dict)}
    packages = {k: v for k, v in raw.items() if isinstance(v, dict)}
    return settings, packages


def remove_stale_config_entries(config_path: Path, stale_keys: set[str]) -> bool:
    """Remove entire [section] blocks for stale keys from packages.toml.

    Operates on the raw text to preserve formatting and comments.
    Returns True if the file was modified.
    """
    text = config_path.read_text()
    lines = text.splitlines(keepends=True)
    result = []
    in_stale = False
    for line in lines:
        header = re.match(r"^\[([^\]]+)\]", line.strip())
        if header:
            in_stale = header.group(1) in stale_keys
        if not in_stale:
            result.append(line)
    new_text = "".join(result).rstrip("\n") + "\n"
    if new_text == text:
        return False
    config_path.write_text(new_text)
    return True


# --------------------------------------------------------------------------------------
# AUR
# --------------------------------------------------------------------------------------


def get_aur_packages(maintainer: str) -> dict[str, dict]:
    """Return {pkgname: {pkgver, pkgrel, version, url}} for all packages
    currently maintained by *maintainer* on AUR."""
    url = f"https://aur.archlinux.org/rpc/v5/search?by=maintainer&arg={maintainer}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        data = json.loads(resp.read())
    result = {}
    for r in data["results"]:
        ver_str = r["Version"]  # e.g. "1.12.0-2"
        pkgver, pkgrel = ver_str.rsplit("-", 1)
        result[r["Name"]] = {
            "pkgver": pkgver,
            "pkgrel": pkgrel,
            "version": ver_str,
            "url": r.get("URL") or "",
        }
    return result


# --------------------------------------------------------------------------------------
# Upstream version checkers
# --------------------------------------------------------------------------------------


def get_pypi_version(pypi_name: str) -> str:
    url = f"https://pypi.org/pypi/{pypi_name}/json"
    with urllib.request.urlopen(url, timeout=30) as resp:
        data = json.loads(resp.read())
    return data["info"]["version"]


def get_pypi_release_info(pypi_name: str, version: str) -> tuple[str, str]:
    """Return (source_url, sha256) for the sdist of *pypi_name* at *version*."""
    url = f"https://pypi.org/pypi/{pypi_name}/{version}/json"
    with urllib.request.urlopen(url, timeout=30) as resp:
        data = json.loads(resp.read())
    for entry in data["urls"]:
        if entry["packagetype"] == "sdist":
            filename = entry["filename"]
            source_url = (
                f"https://files.pythonhosted.org/packages/source"
                f"/{pypi_name[0]}/{pypi_name}/{filename}"
            )
            return source_url, entry["digests"]["sha256"]
    raise ValueError(f"No sdist found for {pypi_name} {version} on PyPI")


def get_github_version(repo: str, token: str | None = None) -> str:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())
    return data["tag_name"].lstrip("v")


def get_sourceforge_version(project: str, path: str, version_regex: str) -> str:
    encoded_path = quote(path)
    url = f"https://sourceforge.net/projects/{project}/rss?path={encoded_path}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        content = resp.read()
    root = ET.fromstring(content)
    versions: list[str] = []
    for item in root.iter("item"):
        title_el = item.find("title")
        if title_el is not None and title_el.text:
            m = re.search(version_regex, title_el.text)
            if m:
                versions.append(m.group(1))
    if not versions:
        raise ValueError(
            f"No versions matched '{version_regex}' in SourceForge RSS "
            f"for {project}{path}"
        )

    def sort_key(v: str) -> Version:
        try:
            return Version(v)
        except InvalidVersion:
            return Version("0")

    return sorted(versions, key=sort_key)[-1]


def get_website_version(url: str, version_regex: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as resp:
        content = resp.read().decode("utf-8", errors="replace")
    m = re.search(version_regex, content)
    if not m:
        raise ValueError(f"Version regex '{version_regex}' found no match at {url}")
    return m.group(1)


def get_svn_revision(svn_url: str) -> str:
    """Return the latest SVN revision as 'r{N}'."""
    try:
        result = subprocess.run(
            ["svn", "info", "--xml", svn_url],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        root = ET.fromstring(result.stdout)
        commit = root.find(".//commit")
        if commit is None:
            raise ValueError("No <commit> element in svn info output")
        return f"r{commit.attrib['revision']}"
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass

    # HTTP fallback via SourceForge ViewVC
    sf_project = re.search(r"/p/([^/]+)/", svn_url)
    if sf_project:
        project = sf_project.group(1)
        vvc_url = f"https://sourceforge.net/p/{project}/code/HEAD/tree/"
        with urllib.request.urlopen(vvc_url, timeout=30) as resp:
            content = resp.read().decode("utf-8", errors="replace")
        m = re.search(r"\[r(\d+)\]", content)
        if m:
            return f"r{m.group(1)}"
    raise ValueError(f"Could not determine SVN revision for {svn_url}")


def get_upstream_version(pkg_config: dict, github_token: str | None = None) -> str:
    source = pkg_config["source"]
    if source == "pypi":
        return get_pypi_version(pkg_config["pypi_name"])
    if source == "github":
        return get_github_version(pkg_config["github"], token=github_token)
    if source == "sourceforge":
        return get_sourceforge_version(
            pkg_config["sourceforge_project"],
            pkg_config["sourceforge_path"],
            pkg_config["version_regex"],
        )
    if source == "website":
        return get_website_version(pkg_config["url"], pkg_config["version_regex"])
    if source == "svn":
        return get_svn_revision(pkg_config["svn_url"])
    raise ValueError(f"Unknown source type: {source!r}")


def check_config(pkg_config: dict) -> None:
    """Raise `ValueError` if *pkg_config* lacks what an update will need."""
    if (
        pkg_config["source"] != "pypi"
        and "source_url_template" not in pkg_config
        and not pkg_config.get("skip_build_check")
    ):
        raise ValueError(
            "packages.toml needs a source_url_template (or skip_build_check = true)"
        )


def is_temporary(exc: Exception) -> bool:
    """Return True if *exc* is a network error that the next run may not have."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            subprocess.TimeoutExpired,
        ),
    )


def get_checksum(url: str, regex: str) -> str:
    """Fetch *url* and extract a SHA256 hex string using *regex* (group 1)."""
    with urllib.request.urlopen(url, timeout=30) as resp:
        content = resp.read().decode("utf-8", errors="replace")
    m = re.search(regex, content, re.DOTALL)
    if not m:
        raise ValueError(f"Checksum regex '{regex}' found no match at {url}")
    return m.group(1)


def download_and_hash(url: str) -> str:
    """Download *url* and return the SHA256 hex digest of its content.

    Used as a fallback when upstream does not publish a checksum to scrape
    with a ``checksum_regex``.
    """
    sha256 = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=300) as resp:
        while chunk := resp.read(65536):
            sha256.update(chunk)
    return sha256.hexdigest()


def get_source_url(template: str, raw_version: str) -> str:
    """Expand *template*, substituting ``{raw_version}`` with *raw_version*."""
    return template.format(raw_version=raw_version)


def get_url_pattern(template: str) -> str:
    """Return a regex matching any URL expanded from *template*."""
    return re.escape(template).replace(re.escape("{raw_version}"), r"\S+")


def get_arch_templates(pkg_config: dict) -> dict[str, str]:
    """Return the per-architecture source URL templates of *pkg_config*.

    Keys are PKGBUILD array suffixes (e.g. `"_aarch64"` for
    `source_url_template_aarch64`), for architectures whose source differs from the
    one at `source_url_template`.
    """
    prefix = "source_url_template_"
    return {
        "_" + key[len(prefix) :]: value
        for key, value in pkg_config.items()
        if key.startswith(prefix)
    }


# --------------------------------------------------------------------------------------
# Version comparison
# --------------------------------------------------------------------------------------


def is_outdated(aur_pkgver: str, upstream_version: str) -> bool:
    """Return True if *upstream_version* is newer than *aur_pkgver*."""
    # SVN packages use "r{N}" format
    if aur_pkgver.startswith("r") and upstream_version.startswith("r"):
        try:
            return int(upstream_version[1:]) > int(aur_pkgver[1:])
        except ValueError:
            pass
    try:
        return Version(upstream_version) > Version(aur_pkgver)
    except InvalidVersion:
        return upstream_version != aur_pkgver


# --------------------------------------------------------------------------------------
# PKGBUILD fetching
# --------------------------------------------------------------------------------------


def get_pkgbuild(pkgname: str, tmpdir: str) -> str | None:
    """Clone the AUR repo for *pkgname* into *tmpdir* and return PKGBUILD."""
    dest = os.path.join(tmpdir, pkgname)
    try:
        subprocess.run(
            [
                "git",
                "clone",
                "--depth=1",
                f"https://aur.archlinux.org/{pkgname}.git",
                dest,
            ],
            capture_output=True,
            check=True,
            timeout=60,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        msg = (
            exc.stderr.decode()[:200]
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr
            else str(exc)
        )
        print(f"  [error] git clone failed: {msg}")
        return None
    pkgbuild_path = Path(dest) / "PKGBUILD"
    if not pkgbuild_path.exists():
        return None
    return pkgbuild_path.read_text()


# --------------------------------------------------------------------------------------
# Diff generation
# --------------------------------------------------------------------------------------


def generate_diff(pkgbuild: str, new_version: str) -> str:
    """Return a unified diff of the proposed PKGBUILD changes."""
    proposed = pkgbuild
    proposed = re.sub(
        r"^(pkgver=).*", rf"\g<1>{new_version}", proposed, flags=re.MULTILINE
    )
    proposed = re.sub(r"^(pkgrel=).*", r"\g<1>1", proposed, flags=re.MULTILINE)
    return "".join(
        difflib.unified_diff(
            pkgbuild.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile="PKGBUILD",
            tofile="PKGBUILD (proposed)",
        )
    )


def _sha256_file(path: Path) -> str:
    """Return the SHA256 hex digest of a local file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_source_entries(pkgbuild: str, varname: str = "source") -> list[str]:
    """Return raw entries from a PKGBUILD bash array variable."""
    m = re.search(rf"{varname}=\(([^)]*)\)", pkgbuild, re.DOTALL)
    if not m:
        return []
    return [
        a or b or c
        for a, b, c in re.findall(r'"([^"]*)"' + r"|'([^']*)'" + r"|(\S+)", m.group(1))
    ]


_CHECKSUM_TYPES = (
    "b2sums",
    "sha512sums",
    "sha384sums",
    "sha256sums",
    "sha224sums",
    "sha1sums",
    "md5sums",
)


def _detect_sums_varname(
    text: str, suffix: str = "", *, is_srcinfo: bool = False
) -> str | None:
    """Return the checksum variable/key actually used in *text* for *suffix*.

    In PKGBUILD mode looks for ``varname=(``; in SRCINFO mode looks for ``\tkey = ``.
    """
    for ctype in _CHECKSUM_TYPES:
        name = ctype + suffix
        if is_srcinfo:
            if re.search(rf"^\t{re.escape(name)} = ", text, re.MULTILINE):
                return name
        else:
            if re.search(rf"^{re.escape(name)}=\(", text, re.MULTILINE):
                return name
    return None


def _build_checksums(
    source_entries: list[str], upstream_checksum: str, aur_dir: Path
) -> list[str]:
    """Return a sha256 checksum per source entry.

    URL entries (containing ``://``) get the pre-fetched *upstream_checksum*;
    local file entries are hashed directly from *aur_dir*.
    """
    result = []
    for entry in source_entries:
        # strip optional destname:: prefix
        url_part = entry.split("::", 1)[-1]
        if "://" in url_part:
            result.append(upstream_checksum)
        else:
            result.append(_sha256_file(aur_dir / entry))
    return result


def _format_pkgbuild_array(varname: str, values: list[str]) -> str:
    """Format a list of quoted strings as a PKGBUILD bash array assignment."""
    if len(values) == 1:
        return f"{varname}=('{values[0]}')"
    prefix = f"{varname}=("
    indent = " " * len(prefix)
    lines = [f"{prefix}'{values[0]}'"] + [f"{indent}'{v}'" for v in values[1:]]
    lines[-1] += ")"
    return "\n".join(lines)


def _replace_destname_version(srcinfo: str, old: str, new: str) -> str:
    """Replace *old* with *new* in the file names of `.SRCINFO` source entries.

    Only the part before `::` changes; the URL after it is left as it is.
    """

    def replace(m: re.Match) -> str:
        return m.group(1) + m.group(2).replace(old, new) + "::"

    return re.sub(
        r"^(\tsource(?:_\w+)? = )([^\n]*?)::", replace, srcinfo, flags=re.MULTILINE
    )


def update_pkgbuild_and_srcinfo(
    pkgname: str,
    pkgver: str,
    source_url: str,
    url_pattern: str,
    checksum: str,
    aur_dir: Path,
    pkgs_dir: Path,
    replace_pkgbuild_url: bool = True,
    arch_sources: dict[str, tuple[str, str, str]] | None = None,
) -> None:
    """Write updated PKGBUILD and .SRCINFO into *pkgs_dir*/{pkgname}/.

    *arch_sources* maps PKGBUILD array suffixes (e.g. `"_aarch64"`) to the
    `(source_url, url_pattern, checksum)` of architectures whose source differs from
    the main one; the `source` and `source_x86_64` arrays get the main one.
    """
    arch_sources = arch_sources or {}
    suffixes = ["", "_x86_64"] + [s for s in arch_sources if s not in ("", "_x86_64")]
    sources = {
        s: arch_sources.get(s, (source_url, url_pattern, checksum)) for s in suffixes
    }

    pkgbuild = (aur_dir / "PKGBUILD").read_text()
    pkgbuild = re.sub(r"^pkgver=.*", f"pkgver={pkgver}", pkgbuild, flags=re.MULTILINE)
    pkgbuild = re.sub(r"^pkgrel=.*", "pkgrel=1", pkgbuild, flags=re.MULTILINE)
    if replace_pkgbuild_url:
        for url, pattern, _ in sources.values():
            pkgbuild = re.sub(pattern, lambda m, url=url: url, pkgbuild)

    for suffix, (_, _, arch_checksum) in sources.items():
        varname = "source" + suffix
        entries = _parse_source_entries(pkgbuild, varname)
        if not entries:
            continue
        old_sums_var = _detect_sums_varname(pkgbuild, suffix)
        new_sums_var = "sha256sums" + suffix
        checksums = _build_checksums(entries, arch_checksum, aur_dir)
        if old_sums_var:
            pkgbuild = re.sub(
                rf"{re.escape(old_sums_var)}=\([^)]*\)",
                _format_pkgbuild_array(new_sums_var, checksums),
                pkgbuild,
            )

    srcinfo = (aur_dir / ".SRCINFO").read_text()
    old_pkgver = re.search(r"^\tpkgver = (\S+)", srcinfo, re.MULTILINE)
    srcinfo = re.sub(r"pkgver = .*", f"pkgver = {pkgver}", srcinfo)
    # file names given as `name::url` that the PKGBUILD builds from pkgver hold the
    # old version expanded in .SRCINFO
    if old_pkgver and any(
        "pkgver" in entry.split("::", 1)[0]
        for varname in ("source", "source_x86_64")
        for entry in _parse_source_entries(pkgbuild, varname)
        if "::" in entry
    ):
        srcinfo = _replace_destname_version(srcinfo, old_pkgver.group(1), pkgver)
    srcinfo = re.sub(r"pkgrel = .*", "pkgrel = 1", srcinfo)
    srcinfo = re.sub(
        rf"provides = {re.escape(pkgname)}=.*",
        f"provides = {pkgname}={pkgver}",
        srcinfo,
    )
    for url, pattern, _ in sources.values():
        srcinfo = re.sub(pattern, lambda m, url=url: url, srcinfo)

    # replace each checksum block (main and per architecture) in order
    for suffix, (_, _, arch_checksum) in sources.items():
        varname = "source" + suffix
        entries = _parse_source_entries(pkgbuild, varname)
        if not entries:
            continue
        new_sums_key = "sha256sums" + suffix
        checksums = _build_checksums(entries, arch_checksum, aur_dir)
        replacement = "\n".join(f"\t{new_sums_key} = {c}" for c in checksums)
        old_sums_key = _detect_sums_varname(srcinfo, suffix, is_srcinfo=True)
        if old_sums_key:
            srcinfo = re.sub(
                rf"(\t{re.escape(old_sums_key)} = [^\n]+\n?)+",
                replacement + "\n",
                srcinfo,
            )

    out_dir = pkgs_dir / pkgname
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "PKGBUILD").write_text(pkgbuild)
    (out_dir / ".SRCINFO").write_text(srcinfo)


# --------------------------------------------------------------------------------------
# GitHub Issues API
# --------------------------------------------------------------------------------------


class GitHubAPI:
    def __init__(self, token: str, repo: str) -> None:
        self.token = token
        self.repo = repo

    def _request(self, method: str, path: str, body: dict | None = None) -> dict | list:
        url = f"https://api.github.com{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    def list_open_issues(self) -> list[dict]:
        issues: list[dict] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/repos/{self.repo}/issues?state=open&per_page=100&page={page}",
            )
            if not isinstance(batch, list) or not batch:
                break
            issues.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return issues

    def create_issue(self, title: str, body: str) -> dict:
        return self._request(
            "POST", f"/repos/{self.repo}/issues", {"title": title, "body": body}
        )

    def update_issue(self, number: int, title: str, body: str) -> dict:
        return self._request(
            "PATCH",
            f"/repos/{self.repo}/issues/{number}",
            {"title": title, "body": body},
        )

    def close_issue(self, number: int, comment: str) -> None:
        self._request(
            "POST",
            f"/repos/{self.repo}/issues/{number}/comments",
            {"body": comment},
        )
        self._request(
            "PATCH",
            f"/repos/{self.repo}/issues/{number}",
            {"state": "closed"},
        )


# Issue title pattern: "Update {pkgname} to {version}"
_ISSUE_TITLE_RE = re.compile(r"^Update (.+?) to (.+)$")
_CONFIG_ISSUE_TITLE_RE = re.compile(r"^Add upstream config for (.+)$")
_BUILD_FAIL_TITLE_RE = re.compile(r"^Build failed: Update (.+?) to (.+)$")


def _upstream_url(pkg_name: str, pkg_config: dict) -> str:
    if "upstream_url" in pkg_config:
        return pkg_config["upstream_url"]
    source = pkg_config["source"]
    if source == "pypi":
        return f"https://pypi.org/project/{pkg_config['pypi_name']}/"
    if source == "github":
        return f"https://github.com/{pkg_config['github']}"
    if source == "sourceforge":
        return f"https://sourceforge.net/projects/{pkg_config['sourceforge_project']}/"
    if source == "website":
        return pkg_config["url"]
    if source == "svn":
        return pkg_config["svn_url"]
    return ""


def _issue_footer() -> str:
    """Return the '*Last checked … Auto-generated by …*' footer for issue bodies."""
    today = date.today().isoformat()
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    # repo name without the owner, e.g. "cbrnr/aur-updates" → "aur-updates"
    repo_name = gh_repo.rsplit("/", 1)[-1] or "aur-pkgbuild-updater"
    repo_link = f"[{repo_name}](https://github.com/{gh_repo})"
    footer = f"> *Last checked: {today} · Auto-generated by {repo_link}"
    if run_id:
        footer += (
            f" · [Workflow run](https://github.com/{gh_repo}/actions/runs/{run_id})"
        )
    return footer + "*"


def _make_update_issue_body(
    pkgname: str,
    aur_version: str,
    new_version: str,
    upstream_url: str,
    diff: str,
) -> str:
    aur_url = f"https://aur.archlinux.org/packages/{pkgname}"
    steps = (
        f"```sh\n"
        f"updpkgsums\n"
        f"makepkg --printsrcinfo > .SRCINFO\n"
        f"makepkg -sri\n"
        f"git add .SRCINFO PKGBUILD\n"
        f'git commit -m "Update to {new_version}"\n'
        f"git push\n"
        f"```"
    )
    return (
        f"**Current AUR version:** {aur_version} ([AUR]({aur_url}))  \n"
        f"**New upstream version:** {new_version} ([upstream]({upstream_url}))\n\n"
        f"### Proposed PKGBUILD changes\n\n"
        f"```diff\n{diff}```\n\n"
        f"### Steps\n\n"
        f"{steps}\n\n"
        f"{_issue_footer()}\n"
    )


def manage_update_issue(
    gh: GitHubAPI | None,
    pkgname: str,
    aur_version: str,
    new_version: str,
    upstream_url: str,
    diff: str,
    open_issues: list[dict],
    dry_run: bool,
) -> None:
    title = f"Update {pkgname} to {new_version}"
    body = _make_update_issue_body(
        pkgname, aur_version, new_version, upstream_url, diff
    )

    existing = [
        i
        for i in open_issues
        if (m := _ISSUE_TITLE_RE.match(i["title"])) and m.group(1) == pkgname
    ]

    if existing:
        issue = existing[0]
        m = _ISSUE_TITLE_RE.match(issue["title"])
        existing_version = m.group(2) if m else None
        if existing_version == new_version:
            print(
                f"  [skip] Issue #{issue['number']} already open for "
                f"{pkgname} {new_version}"
            )
            return
        print(
            f"  [update] Issue #{issue['number']} for {pkgname}: "
            f"{existing_version} → {new_version}"
        )
        if not dry_run and gh:
            gh.update_issue(issue["number"], title, body)
    else:
        print(f"  [create] New issue: {title!r}")
        if not dry_run and gh:
            gh.create_issue(title, body)


def _make_build_failure_issue_body(
    pkgname: str, new_version: str, diff: str, log_tail: str
) -> str:
    return (
        f"Automated build of `{pkgname}` {new_version} failed in CI — no PR was "
        f"opened.\n\n"
        f"### Proposed PKGBUILD changes\n\n"
        f"```diff\n{diff}```\n\n"
        f"### Build log (tail)\n\n"
        f"<details><summary>Click to expand</summary>\n\n"
        f"```\n{log_tail}\n```\n\n"
        f"</details>\n\n"
        f"{_issue_footer()}\n"
    )


def manage_build_failure_issue(
    gh: GitHubAPI | None,
    pkgname: str,
    new_version: str,
    diff: str,
    log_tail: str,
    open_issues: list[dict],
    dry_run: bool,
) -> None:
    title = f"Build failed: Update {pkgname} to {new_version}"
    body = _make_build_failure_issue_body(pkgname, new_version, diff, log_tail)

    existing = [
        i
        for i in open_issues
        if (m := _BUILD_FAIL_TITLE_RE.match(i["title"])) and m.group(1) == pkgname
    ]

    if existing:
        issue = existing[0]
        print(f"  [update] Build-failure issue #{issue['number']} for {pkgname}")
        if not dry_run and gh:
            gh.update_issue(issue["number"], title, body)
    else:
        print(f"  [create] New build-failure issue: {title!r}")
        if not dry_run and gh:
            gh.create_issue(title, body)


def close_build_failure_issues(
    gh: GitHubAPI | None,
    pkgname: str,
    open_issues: list[dict],
    dry_run: bool,
    reason: str = "Build succeeded and a PR was opened.",
) -> None:
    """Close any open 'Build failed' issue for *pkgname* (any version)."""
    today = date.today().isoformat()
    for issue in open_issues:
        m = _BUILD_FAIL_TITLE_RE.match(issue["title"])
        if not m or m.group(1) != pkgname:
            continue
        print(
            f"  [close] Build-failure issue #{issue['number']} for {pkgname} resolved"
        )
        if not dry_run and gh:
            gh.close_issue(
                issue["number"],
                f"{reason} Closing automatically.\n\n*Checked: {today}*",
            )


def close_resolved_issues(
    gh: GitHubAPI | None,
    unresolved: set[str],
    open_issues: list[dict],
    dry_run: bool,
) -> None:
    """Close the update issues of all packages that are not in *unresolved*."""
    today = date.today().isoformat()
    for issue in open_issues:
        m = _ISSUE_TITLE_RE.match(issue["title"])
        if not m:
            continue
        pkgname = m.group(1)
        if pkgname not in unresolved:
            print(f"  [close] Issue #{issue['number']} for {pkgname} is resolved")
            if not dry_run and gh:
                gh.close_issue(
                    issue["number"],
                    f"Package has been updated on AUR. Closing automatically.\n\n"
                    f"*Checked: {today}*",
                )


def manage_config_issue(
    gh: GitHubAPI | None,
    pkgname: str,
    open_issues: list[dict],
    dry_run: bool,
) -> None:
    """Open a 'needs upstream config' issue for an unconfigured package."""
    title = f"Add upstream config for {pkgname}"
    existing = [i for i in open_issues if i["title"] == title]
    if existing:
        return
    print(f"  [create] Config needed issue for {pkgname!r}")
    if not dry_run and gh:
        gh.create_issue(
            title,
            f"The package `{pkgname}` is maintained on AUR but has no entry "
            f"in `packages.toml`.\n\n"
            f"Please add an upstream source configuration so the update checker "
            f"can monitor it. See "
            f"[packages.toml](../../blob/main/packages.toml) for the format.\n",
        )


# --------------------------------------------------------------------------------------
# Git helpers
# --------------------------------------------------------------------------------------


def commit_and_push(config_path: Path, stale_keys: set[str], repo_root: Path) -> None:
    """Commit the cleaned-up packages.toml plus stale `pkgs/` directories and push."""
    removed = ", ".join(sorted(stale_keys))
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(
        [
            "git",
            "config",
            "user.email",
            "github-actions[bot]@users.noreply.github.com",
        ],
        check=True,
    )
    subprocess.run(["git", "add", str(config_path)], check=True)
    # a package no longer maintained on AUR has no use for its rendered PKGBUILD
    for pkgname in sorted(stale_keys):
        subprocess.run(
            ["git", "rm", "-r", "--quiet", "--ignore-unmatch", f"pkgs/{pkgname}"],
            check=True,
            cwd=repo_root,
        )
    subprocess.run(
        [
            "git",
            "commit",
            "-m",
            f"chore: remove stale packages.toml entries ({removed}) [skip ci]",
        ],
        check=True,
    )
    subprocess.run(["git", "push"], check=True)


def delete_stale_update_branches(pkgname: str, repo_root: Path, dry_run: bool) -> None:
    """Delete any remote update/{pkgname}/* branches left over from merged PRs."""
    result = subprocess.run(
        ["git", "ls-remote", "--heads", "origin", f"refs/heads/update/{pkgname}/*"],
        capture_output=True,
        text=True,
        cwd=repo_root,
    )
    branches = [
        line.split("\t", 1)[1].removeprefix("refs/heads/")
        for line in result.stdout.splitlines()
        if line
    ]
    for branch in branches:
        if dry_run:
            print(f"  [dry-run] Would delete stale branch {branch!r}")
        else:
            subprocess.run(
                ["git", "push", "origin", "--delete", branch],
                check=True,
                cwd=repo_root,
            )
            print(f"  [cleanup] Deleted stale branch {branch!r}")


def render_and_push_branch(
    pkgname: str,
    pkgver: str,
    raw_version: str,
    pkg_config: dict,
    repo_root: Path,
    tmpdir: str,
    dry_run: bool,
) -> bool:
    """Render updated PKGBUILD/.SRCINFO for *pkgname* onto a branch and push it.

    Returns True if a new branch was pushed (ready for build verification), False if a
    branch+PR for this version already exists (no-op) or *dry_run* is set.
    """
    branch = f"update/{pkgname}/{pkgver}"

    # check whether the branch and/or a PR already exist on the remote
    branch_exists = subprocess.run(
        ["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        cwd=repo_root,
    ).stdout.strip()

    print(f"  [branch] Would push update branch: {branch}")
    if dry_run:
        return False

    if branch_exists:
        # branch is already there; check whether a PR exists before creating one
        pr_check = subprocess.run(
            ["gh", "pr", "list", "--head", branch, "--json", "number"],
            capture_output=True,
            text=True,
            check=True,
            cwd=repo_root,
        )
        if json.loads(pr_check.stdout):
            print(f"  [skip] Branch and PR for {branch!r} already exist")
            return
        # branch exists but no open PR — delete the stale branch so it gets
        # regenerated fresh (it may have been created by an older buggy run)
        subprocess.run(
            ["git", "push", "origin", "--delete", branch],
            check=True,
            cwd=repo_root,
        )
        print(f"  [cleanup] Deleted stale branch {branch!r} (no open PR)")

    # clone AUR repo to read current PKGBUILD and .SRCINFO
    aur_dir = Path(tmpdir) / f"{pkgname}-aur"
    subprocess.run(
        [
            "git",
            "clone",
            "--depth=1",
            f"https://aur.archlinux.org/{pkgname}.git",
            str(aur_dir),
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )

    arch_sources: dict[str, tuple[str, str, str]] = {}
    if pkg_config["source"] == "pypi":
        source_url, checksum = get_pypi_release_info(pkg_config["pypi_name"], pkgver)
        # the PKGBUILD source URL uses $pkgver — updating pkgver= is enough;
        # only the .SRCINFO (which has a hardcoded URL) needs replacement
        url_pattern = r"https://files\.pythonhosted\.org/packages/[^\s'\"]+"
        replace_pkgbuild_url = False
    else:
        source_url = get_source_url(pkg_config["source_url_template"], raw_version)
        if pkg_config.get("checksum_regex"):
            checksum = get_checksum(pkg_config["url"], pkg_config["checksum_regex"])
        else:
            # no published checksum to scrape (e.g. GitHub release tarballs) —
            # download the source archive itself and hash it
            checksum = download_and_hash(source_url)
        url_pattern = get_url_pattern(pkg_config["source_url_template"])
        # if the source URL uses shell variable expansion (e.g. ${_pkgver}
        # derived from pkgver), updating pkgver= is enough; only the .SRCINFO
        # (which has a hardcoded URL) needs the URL replaced
        pkgbuild_text = (aur_dir / "PKGBUILD").read_text()
        arch_templates = get_arch_templates(pkg_config)
        replace_pkgbuild_url = not any(
            "${" in e
            for varname in ["source_x86_64", "source"]
            + ["source" + suffix for suffix in arch_templates]
            for e in _parse_source_entries(pkgbuild_text, varname)
            if "://" in e
        )
        # architectures with sources of their own are downloaded and hashed too
        for suffix, template in arch_templates.items():
            arch_url = get_source_url(template, raw_version)
            arch_sources[suffix] = (
                arch_url,
                get_url_pattern(template),
                download_and_hash(arch_url),
            )

    subprocess.run(
        ["git", "config", "user.name", "github-actions[bot]"],
        check=True,
        cwd=repo_root,
    )
    subprocess.run(
        [
            "git",
            "config",
            "user.email",
            "github-actions[bot]@users.noreply.github.com",
        ],
        check=True,
        cwd=repo_root,
    )
    subprocess.run(["git", "checkout", "-b", branch], check=True, cwd=repo_root)

    # commit 1: current AUR state so the next commit shows a real diff
    pkgs_dir = repo_root / "pkgs"
    pkg_dir = pkgs_dir / pkgname
    pkg_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(aur_dir / "PKGBUILD", pkg_dir / "PKGBUILD")
    shutil.copy2(aur_dir / ".SRCINFO", pkg_dir / ".SRCINFO")
    subprocess.run(
        ["git", "add", str(pkg_dir / "PKGBUILD"), str(pkg_dir / ".SRCINFO")],
        check=True,
        cwd=repo_root,
    )
    has_staged_changes = (
        subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=repo_root,
        ).returncode
        != 0
    )
    if has_staged_changes:
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                f"Add current PKGBUILD and .SRCINFO for {pkgname}",
            ],
            check=True,
            cwd=repo_root,
        )

    # commit 2: the actual version bump
    update_pkgbuild_and_srcinfo(
        pkgname,
        pkgver,
        source_url,
        url_pattern,
        checksum,
        aur_dir,
        pkgs_dir,
        replace_pkgbuild_url=replace_pkgbuild_url,
        arch_sources=arch_sources,
    )
    subprocess.run(
        ["git", "add", str(pkg_dir / "PKGBUILD"), str(pkg_dir / ".SRCINFO")],
        check=True,
        cwd=repo_root,
    )
    subprocess.run(
        ["git", "commit", "-m", f"Update {pkgname} to {pkgver}"],
        check=True,
        cwd=repo_root,
    )
    subprocess.run(["git", "push", "-u", "origin", branch], check=True, cwd=repo_root)
    subprocess.run(["git", "checkout", "-"], check=True, cwd=repo_root)
    print(f"  [branch] Pushed update branch: {branch}")
    return True


def open_pr(
    pkgname: str, pkgver: str, pkg_config: dict, repo_root: Path, branch: str
) -> None:
    """Open a PR on GitHub for a branch already pushed by render_and_push_branch."""
    subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--title",
            f"Update {pkgname} to {pkgver}",
            "--body",
            (
                f"Automated update for `{pkgname}` to {pkgver}.\n\n"
                f"Source: {_upstream_url(pkgname, pkg_config)}"
            ),
            "--base",
            os.environ.get("BASE_BRANCH") or "main",
            "--head",
            branch,
        ],
        check=True,
        cwd=repo_root,
    )
    print(f"  [pr] Created PR: Update {pkgname} to {pkgver}")


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def _read_log_tail(path: str | None, max_chars: int = 20000) -> str:
    if not path or not Path(path).exists():
        return "(no build log captured)"
    text = Path(path).read_text(errors="replace")
    if len(text) > max_chars:
        text = "... (truncated)\n" + text[-max_chars:]
    return text


def cmd_finalize(args: argparse.Namespace) -> None:
    """Finalize a build-verified update: open a PR, or an issue on failure."""
    config_path = Path(__file__).parent / "packages.toml"
    _, packages = load_config(config_path)
    repo_root = Path(__file__).parent

    pkg_config = packages.get(args.pkgname)
    if pkg_config is None:
        print(f"ERROR: {args.pkgname!r} not found in packages.toml", file=sys.stderr)
        sys.exit(1)

    github_token = os.environ.get("GITHUB_TOKEN")
    github_repo = os.environ.get("GITHUB_REPOSITORY")
    if not args.dry_run and (not github_token or not github_repo):
        print(
            "ERROR: GITHUB_TOKEN and GITHUB_REPOSITORY must be set (or use --dry-run)",
            file=sys.stderr,
        )
        sys.exit(1)

    gh = None if args.dry_run else GitHubAPI(github_token, github_repo)

    if args.status == "success":
        print(f"Build succeeded for {args.pkgname} {args.pkgver}; opening PR...")
        if args.dry_run:
            print(f"  [dry-run] Would open PR for {args.branch!r}")
        else:
            open_pr(args.pkgname, args.pkgver, pkg_config, repo_root, args.branch)

        open_issues = gh.list_open_issues() if gh else []
        close_build_failure_issues(gh, args.pkgname, open_issues, dry_run=args.dry_run)
        return

    # status == "failure"
    print(
        f"Build failed for {args.pkgname} {args.pkgver}; "
        f"opening issue and cleaning up branch..."
    )

    diff = subprocess.run(
        ["git", "diff", "HEAD~1", "HEAD", "--", f"pkgs/{args.pkgname}"],
        capture_output=True,
        text=True,
        cwd=repo_root,
    ).stdout
    log_tail = _read_log_tail(args.log_file)

    open_issues = gh.list_open_issues() if gh else []
    manage_build_failure_issue(
        gh, args.pkgname, args.pkgver, diff, log_tail, open_issues, dry_run=args.dry_run
    )

    if args.dry_run:
        print(f"  [dry-run] Would delete branch {args.branch!r}")
    else:
        subprocess.run(
            ["git", "push", "origin", "--delete", args.branch],
            check=False,
            cwd=repo_root,
        )
        print(f"  [cleanup] Deleted branch {args.branch!r}")


def cmd_detect(args: argparse.Namespace) -> None:
    config_path = Path(__file__).parent / "packages.toml"
    settings, config = load_config(config_path)
    repo_root = Path(__file__).parent

    maintainer = args.maintainer or settings.get("maintainer")
    if not maintainer:
        print(
            "ERROR: no AUR maintainer configured. Set a top-level "
            'maintainer = "<AUR username>" in packages.toml, or pass --maintainer.',
            file=sys.stderr,
        )
        sys.exit(1)

    github_token = os.environ.get("GITHUB_TOKEN")
    github_repo = os.environ.get("GITHUB_REPOSITORY")

    if not args.dry_run and (not github_token or not github_repo):
        print(
            "ERROR: GITHUB_TOKEN and GITHUB_REPOSITORY must be set (or use --dry-run)",
            file=sys.stderr,
        )
        sys.exit(1)

    gh = None if args.dry_run else GitHubAPI(github_token, github_repo)

    # ---- Step 1: Live AUR package list ------------------------------------
    print(f"Fetching AUR packages for maintainer '{maintainer}'...")
    aur_packages = get_aur_packages(maintainer)
    print(f"Found {len(aur_packages)} packages on AUR.\n")

    aur_names = set(aur_packages.keys())
    config_names = set(config.keys())

    # ---- Step 2: Remove stale config entries ------------------------------
    stale = config_names - aur_names
    if stale:
        print(f"Stale packages.toml entries: {', '.join(sorted(stale))}")
        if not args.dry_run:
            remove_stale_config_entries(config_path, stale)
            commit_and_push(config_path, stale, repo_root)
            print("  packages.toml updated and pushed.\n")
        else:
            print("  [dry-run] Would remove stale entries.\n")
        for k in stale:
            config.pop(k, None)

    # ---- Step 3: Unconfigured packages ------------------------------------
    unconfigured = aur_names - config_names
    if unconfigured:
        print(f"Packages without upstream config: {', '.join(sorted(unconfigured))}\n")

    # ---- Step 4: Fetch open issues once -----------------------------------
    open_issues: list[dict] = []
    if gh:
        print("Fetching open GitHub issues...")
        open_issues = gh.list_open_issues()
        print(f"Found {len(open_issues)} open issue(s).\n")

    # ---- Step 5: Open 'needs config' issues for unconfigured packages -----
    for pkgname in sorted(unconfigured):
        manage_config_issue(gh, pkgname, open_issues, dry_run=args.dry_run)

    # ---- Step 6: Check versions and manage update issues ------------------
    outdated_pkg_names: set[str] = set()
    matrix: list[dict] = []
    failed: set[str] = set()  # could not be checked or updated
    errors: list[str] = []  # reasons that need to be fixed

    def report_error(pkgname: str, exc: Exception) -> None:
        print(f"  [error] {exc}\n")
        failed.add(pkgname)
        if not is_temporary(exc):
            errors.append(f"{pkgname}: {exc}")

    with tempfile.TemporaryDirectory() as tmpdir:
        for pkgname in sorted(aur_packages.keys()):
            if pkgname not in config:
                continue

            pkg_config = config[pkgname]
            aur_info = aur_packages[pkgname]
            aur_pkgver = aur_info["pkgver"]
            aur_version_str = aur_info["version"]

            print(f"Checking {pkgname} (AUR: {aur_version_str})...")

            try:
                check_config(pkg_config)
                upstream_ver = get_upstream_version(
                    pkg_config, github_token=github_token
                )
            except Exception as exc:
                report_error(pkgname, exc)
                continue

            raw_version = upstream_ver
            pkgver = raw_version
            if pkg_config.get("version_compact"):
                # e.g. "214" → "2.14"  (major = v[:-2], minor = v[-2:])
                pkgver = str(int(pkgver) // 100) + "." + str(int(pkgver) % 100)
            for pattern, replacement in pkg_config.get("version_sub", []):
                pkgver = re.sub(pattern, replacement, pkgver)

            print(f"  upstream: {pkgver}")

            if not is_outdated(aur_pkgver, pkgver):
                print("  up to date")
                delete_stale_update_branches(pkgname, repo_root, dry_run=args.dry_run)
                # Close any lingering build-failure issue: the package is now
                # current on AUR (e.g. pushed manually), so a stale failure
                # issue for an older version is no longer actionable.
                close_build_failure_issues(
                    gh,
                    pkgname,
                    open_issues,
                    dry_run=args.dry_run,
                    reason="Package is now up to date on AUR.",
                )
                print()
                continue

            outdated_pkg_names.add(pkgname)
            print(f"  OUTDATED: {aur_pkgver} → {pkgver}")

            try:
                if pkg_config.get("skip_build_check"):
                    pkgbuild = get_pkgbuild(pkgname, tmpdir)
                    if not pkgbuild:
                        raise RuntimeError("Could not fetch PKGBUILD")

                    diff = generate_diff(pkgbuild, pkgver)

                    if args.dry_run:
                        print(f"  --- proposed diff ---\n{diff}")

                    manage_update_issue(
                        gh,
                        pkgname,
                        aur_version_str,
                        pkgver,
                        _upstream_url(pkgname, pkg_config),
                        diff,
                        open_issues,
                        dry_run=args.dry_run,
                    )
                else:
                    branch = f"update/{pkgname}/{pkgver}"
                    existing_failure = [
                        i
                        for i in open_issues
                        if (m := _BUILD_FAIL_TITLE_RE.match(i["title"]))
                        and m.group(1) == pkgname
                        and m.group(2) == pkgver
                    ]
                    if existing_failure:
                        print(
                            f"  [skip] Build-failure issue "
                            f"#{existing_failure[0]['number']} already open for "
                            f"{pkgname} {pkgver}"
                        )
                    else:
                        pushed = render_and_push_branch(
                            pkgname,
                            pkgver,
                            raw_version,
                            pkg_config,
                            repo_root,
                            tmpdir,
                            dry_run=args.dry_run,
                        )
                        if pushed:
                            matrix.append(
                                {"pkgname": pkgname, "pkgver": pkgver, "branch": branch}
                            )
            except Exception as exc:
                report_error(pkgname, exc)
                continue
            print()

    # ---- Step 7: Close resolved issues ------------------------------------
    print("Closing resolved issues...")
    close_resolved_issues(
        gh, outdated_pkg_names | failed, open_issues, dry_run=args.dry_run
    )

    if outdated_pkg_names:
        print(f"\nOutdated packages: {', '.join(sorted(outdated_pkg_names))}")
    else:
        print("\nAll packages are up to date.")

    matrix_json = json.dumps(matrix, separators=(",", ":"))
    print(f"\nBuild-verify matrix: {matrix_json}")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a") as f:
            f.write(f"matrix={matrix_json}\n")

    # fail only now, so that the errors of one package don't hold up the others
    if errors:
        print()
        for error in errors:
            print(f"::error::{error}")
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check AUR packages for upstream updates and manage "
        "build-verified PRs"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    detect_parser = subparsers.add_parser(
        "detect", help="Check AUR packages for upstream updates"
    )
    detect_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print proposed actions without creating/closing issues or committing",
    )
    detect_parser.add_argument(
        "--maintainer",
        help="AUR maintainer username (default: the `maintainer` key in packages.toml)",
    )
    detect_parser.set_defaults(func=cmd_detect)

    finalize_parser = subparsers.add_parser(
        "finalize",
        help="Finalize a build-verified update (open a PR, or an issue on failure)",
    )
    finalize_parser.add_argument("--pkgname", required=True)
    finalize_parser.add_argument("--pkgver", required=True)
    finalize_parser.add_argument("--branch", required=True)
    finalize_parser.add_argument(
        "--status", required=True, choices=["success", "failure"]
    )
    finalize_parser.add_argument(
        "--log-file", help="Path to a captured build log (used on failure)"
    )
    finalize_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print proposed actions without creating issues, opening PRs, or "
        "deleting branches",
    )
    finalize_parser.set_defaults(func=cmd_finalize)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
