#!/usr/bin/env python3
"""
Vega Strike Linux Repositories Generator
-----------------------------------------
Generates compliant, static Linux package repositories for:
  - Fedora (DNF / RPM)
  - openSUSE (Zypper / YaST / RPM)
  - Rocky Linux / RHEL / CentOS (DNF / RPM)
  - Debian & Ubuntu (APT / DEB)

Supports both:
  - Stable Channel: official non-prerelease versions (e.g. 0.9.1, 0.9.0, 0.8.0...)
  - Testing Channel: pre-release builds (e.g. 0.10.x and 0.11.x alphas/betas)

The metadata files point to assets hosted on GitHub Releases,
avoiding the need to store large binaries in the git repository.
"""

import os
import io
import sys
import re
import json
import gzip
import struct
import hashlib
import shutil
import tarfile
import argparse
from datetime import datetime, timezone
from xml.sax.saxutils import escape as xml_escape, quoteattr as xml_quoteattr
import urllib.error
import urllib.request

WORKSPACE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DATA_DIR = os.path.join(WORKSPACE_DIR, "_data")
REPOS_DIR = os.path.join(WORKSPACE_DIR, "repositories")
DATA_FILE = os.path.join(DATA_DIR, "repositories.json")
CHECKSUMS_FILE = os.path.join(DATA_DIR, "checksums_cache.json")
META_CACHE_FILE = os.path.join(DATA_DIR, "package_metadata_cache.json")

VSE_API_URL = "https://api.github.com/repos/vegastrike/Vega-Strike-Engine-Source/releases?per_page=100"
ASSETS_API_URL = "https://api.github.com/repos/vegastrike/Assets-Production/releases?per_page=100"
VSUBP_API_URL = "https://api.github.com/repos/vegastrike/vsu-black-paralysis/releases?per_page=100"
PWCU_API_URL = "https://api.github.com/repos/pwcu/privateer_wcu/releases?per_page=100"

def load_checksums_cache():
    if os.path.exists(CHECKSUMS_FILE):
        try:
            with open(CHECKSUMS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load checksums cache: {e}", file=sys.stderr)
    return {}

def save_checksums_cache(cache):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CHECKSUMS_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, sort_keys=True)

def load_metadata_cache():
    if os.path.exists(META_CACHE_FILE):
        try:
            with open(META_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Failed to load package metadata cache: {e}", file=sys.stderr)
    return {}

def save_metadata_cache(cache):
    os.makedirs(DATA_DIR, exist_ok=True)
    lines = ["{"]
    items = sorted(cache.items())
    for i, (k, v) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        lines.append(f"  {json.dumps(k)}: {json.dumps(v, separators=(',', ':'), sort_keys=True)}{comma}")
    lines.append("}\n")
    with open(META_CACHE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

def _fetch_http_range(url, start, end):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "VegaStrike-Repo-Generator",
            "Range": f"bytes={start}-{end}",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.read()

def _parse_rpm_header_block(buf, offset):
    magic = buf[offset:offset + 8]
    if magic != b"\x8e\xad\xe8\x01\x00\x00\x00\x00":
        raise ValueError(f"Bad RPM header magic at {offset}: {magic!r}")
    nindex, hsize = struct.unpack(">II", buf[offset + 8:offset + 16])
    idx_start = offset + 16
    store_start = idx_start + nindex * 16
    end = store_start + hsize
    return nindex, hsize, idx_start, store_start, end

def _read_rpm_tags(buf, nindex, idx_start, store_start):
    tags = {}
    for i in range(nindex):
        tag, rtype, off, cnt = struct.unpack(">IIII", buf[idx_start + i * 16:idx_start + (i + 1) * 16])
        pos = store_start + off
        if rtype == 4:  # INT32
            vals = struct.unpack(f">{cnt}I", buf[pos:pos + 4 * cnt])
            tags[tag] = vals[0] if cnt == 1 else list(vals)
        elif rtype == 5:  # INT64
            vals = struct.unpack(f">{cnt}Q", buf[pos:pos + 8 * cnt])
            tags[tag] = vals[0] if cnt == 1 else list(vals)
        elif rtype == 6:  # STRING
            end = buf.index(b"\x00", pos)
            tags[tag] = buf[pos:end].decode("utf-8", errors="replace")
        elif rtype in (8, 9):  # STRING_ARRAY / I18NSTRING
            arr = []
            cur = pos
            for _ in range(cnt):
                end = buf.index(b"\x00", cur)
                arr.append(buf[cur:end].decode("utf-8", errors="replace"))
                cur = end + 1
            tags[tag] = arr[0] if (rtype == 9 and cnt == 1) else arr
    return tags

def _rpm_flags_to_str(flags):
    return {0x08: "EQ", 0x02: "LT", 0x04: "GT", 0x0A: "LE", 0x0C: "GE"}.get(flags & 0x0F)

def extract_rpm_metadata(url):
    buf = _fetch_http_range(url, 0, 65535)
    if buf[:4] != b"\xed\xab\xee\xdb":
        raise ValueError("Not an RPM file")
    _, _, _, _, sig_end = _parse_rpm_header_block(buf, 96)
    hdr_off = (sig_end + 7) & ~7
    if hdr_off + 16 > len(buf):
        buf += _fetch_http_range(url, len(buf), hdr_off + 65535)
    nindex, _, idx_start, store_start, hdr_end = _parse_rpm_header_block(buf, hdr_off)
    if hdr_end > len(buf):
        buf += _fetch_http_range(url, len(buf), hdr_end - 1)
    tags = _read_rpm_tags(buf, nindex, idx_start, store_start)

    def build_deps(name_tag, flag_tag, ver_tag, skip_rpmlib=False):
        names = tags.get(name_tag) or []
        flags = tags.get(flag_tag) or []
        vers = tags.get(ver_tag) or []
        if isinstance(names, str):
            names = [names]
        if isinstance(flags, int):
            flags = [flags]
        if isinstance(vers, str):
            vers = [vers]
        out = []
        seen = set()
        for n, fl, v in zip(names, flags, vers):
            if skip_rpmlib and ((fl & 0x01000000) or n.startswith("rpmlib(")):
                continue
            fstr = _rpm_flags_to_str(fl)
            entry = {"name": n}
            if fstr and v:
                entry["flags"] = fstr
                epoch = "0"
                ver_rest = v
                if ":" in ver_rest:
                    epoch, ver_rest = ver_rest.split(":", 1)
                if "-" in ver_rest:
                    ver_part, rel_part = ver_rest.split("-", 1)
                    entry["epoch"] = epoch
                    entry["ver"] = ver_part
                    entry["rel"] = rel_part
                else:
                    entry["epoch"] = epoch
                    entry["ver"] = ver_rest
            key = (entry["name"], entry.get("flags"), entry.get("epoch"), entry.get("ver"), entry.get("rel"))
            if key not in seen:
                seen.add(key)
                out.append(entry)
        return out

    meta = {
        "pkg_type": "rpm",
        "name": tags.get(1000, ""),
        "version": tags.get(1001, ""),
        "release": tags.get(1002, "1"),
        "epoch": str(tags.get(1003, 0)),
        "arch": tags.get(1022, ""),
        "license": tags.get(1014, "GPLv2+"),
        "summary": tags.get(1004, ""),
        "installed_size": tags.get(5008) or tags.get(1009) or 0,
        "header_start": hdr_off,
        "header_end": hdr_end,
        "provides": build_deps(1047, 1112, 1113),
        "requires": build_deps(1049, 1048, 1050, skip_rpmlib=True),
    }
    conflicts = build_deps(1054, 1053, 1055)
    if conflicts:
        meta["conflicts"] = conflicts
    obsoletes = build_deps(1090, 1114, 1115)
    if obsoletes:
        meta["obsoletes"] = obsoletes
    return meta

def extract_deb_metadata(url):
    buf = _fetch_http_range(url, 0, 65535)
    if buf[:8] != b"!<arch>\n":
        raise ValueError("Not a DEB/ar archive")
    off = 8
    while off + 60 <= len(buf):
        hdr = buf[off:off + 60]
        name = hdr[0:16].decode("ascii").strip().rstrip("/")
        size = int(hdr[48:58].decode("ascii").strip())
        data_start = off + 60
        data_end = data_start + size
        if name.startswith("control.tar"):
            if data_end > len(buf):
                buf += _fetch_http_range(url, len(buf), data_end - 1)
            raw = buf[data_start:data_end]
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
                member = next((m for m in tf.getmembers() if m.name.lstrip("./") == "control"), None)
                if not member:
                    raise ValueError("No control file in control.tar")
                ctrl_text = tf.extractfile(member).read().decode("utf-8", errors="replace")
            fields = {}
            cur_key = None
            for line in ctrl_text.splitlines():
                if not line.strip():
                    continue
                if line[0] in (" ", "\t") and cur_key:
                    fields[cur_key] += "\n" + line
                elif ":" in line:
                    k, v = line.split(":", 1)
                    cur_key = k.strip()
                    fields[cur_key] = v.strip()
            meta = {
                "pkg_type": "deb",
                "package": fields.get("Package", ""),
                "version": fields.get("Version", ""),
                "architecture": fields.get("Architecture", ""),
                "installed_size": fields.get("Installed-Size", ""),
                "depends": fields.get("Depends", ""),
                "provides": fields.get("Provides", ""),
                "section": fields.get("Section", "games"),
                "priority": fields.get("Priority", "optional"),
            }
            for k in ("Recommends", "Suggests", "Conflicts", "Replaces"):
                if fields.get(k):
                    meta[k.lower()] = fields[k]
            return meta
        off = data_end + (data_end % 2)
    raise ValueError("control.tar not found")

def get_package_metadata(pkg_type, url, meta_cache):
    if meta_cache is not None and url in meta_cache and meta_cache[url]:
        return meta_cache[url]
    if not url:
        return None
    try:
        print(f"Extracting package metadata via HTTP Range for {url.split('/')[-1]}...")
        meta = extract_rpm_metadata(url) if pkg_type == "rpm" else extract_deb_metadata(url)
        if meta_cache is not None:
            meta_cache[url] = meta
            save_metadata_cache(meta_cache)
        return meta
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print(f"Error: HTTP 403 extracting metadata for {url}: {e}", file=sys.stderr)
            raise
        print(f"Warning: Failed to extract metadata for {url}: {e}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"Warning: Failed to extract metadata for {url}: {e}", file=sys.stderr)
        return None

def get_asset_sha256(asset, cache, download_if_missing=True):
    # 1. Native digest from GitHub Release API
    digest = asset.get("digest")
    if digest and digest.startswith("sha256:"):
        sha = digest[7:]
        url = asset.get("browser_download_url", "")
        if url and cache is not None:
            cache[url] = sha
        return sha

    url = asset.get("browser_download_url", "")
    # 2. Persistent checksum cache
    if cache is not None and url and url in cache and cache[url]:
        return cache[url]

    # 3. Compute on demand if missing from cache
    if download_if_missing and url:
        try:
            print(f"Computing missing SHA256 for {asset.get('name', url)}...")
            req = urllib.request.Request(url, headers={"User-Agent": "VegaStrike-Repo-Generator"})
            h = hashlib.sha256()
            with urllib.request.urlopen(req) as resp:
                while chunk := resp.read(4 * 1024 * 1024):
                    h.update(chunk)
            sha = h.hexdigest()
            if cache is not None:
                cache[url] = sha
                save_checksums_cache(cache)
            return sha
        except urllib.error.HTTPError as e:
            if e.code == 403:
                print(f"Error: HTTP 403 computing SHA256 for {url}: {e}", file=sys.stderr)
                raise
            print(f"Warning: Failed to compute SHA256 for {url}: {e}", file=sys.stderr)
        except Exception as e:
            print(f"Warning: Failed to compute SHA256 for {url}: {e}", file=sys.stderr)

    return ""

def fetch_github_releases(url):
    print(f"Fetching releases from {url}...")
    headers = {
        "User-Agent": "VegaStrike-Repo-Generator",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, list):
                raise RuntimeError(f"Unexpected GitHub API payload from {url}: expected list, got {type(data).__name__}")
            return data
    except urllib.error.HTTPError as e:
        if e.code == 403:
            remaining = e.headers.get("X-RateLimit-Remaining", "unknown") if e.headers else "unknown"
            reset = e.headers.get("X-RateLimit-Reset", "unknown") if e.headers else "unknown"
            print(
                f"Error: HTTP 403 fetching {url}: {e} "
                f"(X-RateLimit-Remaining={remaining}, X-RateLimit-Reset={reset})",
                file=sys.stderr,
            )
            raise RuntimeError(f"HTTP 403 fetching {url}: {e}") from e
        print(f"Error: HTTP {e.code} fetching {url}: {e}", file=sys.stderr)
        raise RuntimeError(f"HTTP {e.code} fetching {url}: {e}") from e
    except Exception as e:
        print(f"Error fetching from {url}: {e}", file=sys.stderr)
        raise RuntimeError(f"Failed fetching {url}: {e}") from e

def parse_package_asset(asset, release_tag, repo_source, is_prerelease=False, cache=None):
    filename = asset.get("name", "")
    if not (filename.endswith(".deb") or filename.endswith(".rpm")):
        return None

    size = asset.get("size", 0)
    download_url = asset.get("browser_download_url", "")
    sha256 = get_asset_sha256(asset, cache) if cache is not None else ""

    # Engine packages:
    # Supports 0.6.x, 0.7.x, 0.8.x, 0.9.x, 0.10.x, 0.11.x, etc.
    # e.g.: Vega-Strike_v0.11.0-alpha2-GLVND-fedora-43_x86_64.rpm
    #       Vega-Strike_0.8.0-alpha3-543b3fb719000c1bafe7ace3abd42247460d7470-py3-GLVND-Debian-bullseye_x86_64.deb
    #       Vega-Strike_v0.7.0-py3-fedora-33_x86_64.rpm
    #       vega-strike_v0.6.0-Ubuntu-xenial_x86_64.deb
    m_vse = re.match(
        r"^[Vv]ega-[Ss]trike_v?([0-9a-zA-Z\.\-]+?)-(?:[0-9a-f]{40}-)?(?:(py[23])-)?(?:(GLVND|LEGACY)-)?([A-Za-z]+)-([0-9a-zA-Z\.\-]+)_([0-9a-zA-Z_]+)\.(deb|rpm)$",
        filename
    )
    if m_vse:
        ver, py, opengl, distro_raw, dist_ver_raw, arch, pkg_type = m_vse.groups()
        distro = distro_raw.lower()
        if distro == "centos":
            distro = "rocky"
        dist_ver = dist_ver_raw.lower()
        if dist_ver.startswith("leap-"):
            dist_ver = dist_ver.replace("leap-", "")

        return {
            "component": "engine",
            "package_name": "vegastrike",
            "display_name": "Vega Strike Engine",
            "version": ver,
            "opengl": opengl or "default",
            "distro": distro,
            "distro_version": dist_ver,
            "arch": "amd64" if arch == "x86_64" and pkg_type == "deb" else arch,
            "pkg_type": pkg_type,
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    # Assets packages (RPM):
    # e.g.: vsUTCS_0.10.0-alpha3-fedora-42.rpm
    #       vsUTCS_0.10.0-alpha3-opensuse-leap-16.0.rpm
    #       vsUTCS_v0.9.1-rocky-9.5.rpm
    #       vsUTCS_v0.6.0-centos-8.rpm
    m_asset_rpm = re.match(
        r"^vsUTCS[_-]v?([0-9a-zA-Z\.\-]+?)-([a-zA-Z\-]+)-([0-9a-zA-Z\.\-]+)\.rpm$",
        filename
    )
    if m_asset_rpm:
        ver, distro_raw, dist_ver_raw = m_asset_rpm.groups()
        distro = distro_raw.lower()
        if distro == "centos":
            distro = "rocky"
        dist_ver = dist_ver_raw.lower()
        if distro.startswith("opensuse"):
            distro = "opensuse"
            dist_ver = dist_ver.replace("leap-", "")

        return {
            "component": "assets",
            "package_name": "vsutcs",
            "provides": ["vegastrike-upon-the-coldest-sea", "vsUTCS"],
            "display_name": "Vega Strike: Upon The Coldest Sea Assets",
            "version": ver,
            "opengl": "any",
            "distro": distro,
            "distro_version": dist_ver,
            "arch": "noarch",
            "pkg_type": "rpm",
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    # Assets packages (DEB):
    # e.g.: vsUTCS_0.10.0-alpha3.deb
    #       vsUTCS-0.6.0-Linux.deb
    #       vsUTCS_v0.7.0.deb
    m_asset_deb = re.match(r"^vsUTCS[_-]v?([0-9a-zA-Z\.\-]+?)(?:-Linux)?\.deb$", filename)
    if m_asset_deb:
        ver = m_asset_deb.group(1)
        return {
            "component": "assets",
            "package_name": "vsutcs",
            "provides": ["vegastrike-upon-the-coldest-sea"],
            "display_name": "Vega Strike: Upon The Coldest Sea Assets",
            "version": ver,
            "opengl": "any",
            "distro": "debian",  # shared across debian/ubuntu/mint
            "distro_version": "all",
            "arch": "all",
            "pkg_type": "deb",
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    # Black Paralysis Assets (RPM):
    # e.g.: vsuBP_0.1.3-fedora-43.rpm
    #       vsuBP_0.1.3-opensuse-leap-16.0.rpm
    #       vsuBP_0.1.3-rocky-10.2.rpm
    #       vsuBP_v0.1.1-fedora-43.rpm
    m_vsubp_rpm = re.match(
        r"^vsuBP[_-]v?([0-9a-zA-Z\.\-]+?)-([a-zA-Z\-]+)-([0-9a-zA-Z\.\-]+)\.rpm$",
        filename
    )
    if m_vsubp_rpm:
        ver, distro_raw, dist_ver_raw = m_vsubp_rpm.groups()
        distro = distro_raw.lower()
        if distro == "centos":
            distro = "rocky"
        dist_ver = dist_ver_raw.lower()
        if distro.startswith("opensuse"):
            distro = "opensuse"
            dist_ver = dist_ver.replace("leap-", "")

        return {
            "component": "assets",
            "package_name": "vsuBP",
            "provides": ["vsu-black-paralysis", "vsubp"],
            "display_name": "VSU: Black Paralysis Assets",
            "version": ver,
            "opengl": "any",
            "distro": distro,
            "distro_version": dist_ver,
            "arch": "noarch",
            "pkg_type": "rpm",
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    # Black Paralysis Assets (DEB):
    # e.g.: vsubp_0.1.3.deb
    #       vsubp_v0.1.1.deb
    m_vsubp_deb = re.match(r"^vsubp[_-]v?([0-9a-zA-Z\.\-]+?)(?:-Linux)?\.deb$", filename)
    if m_vsubp_deb:
        ver = m_vsubp_deb.group(1)
        return {
            "component": "assets",
            "package_name": "vsubp",
            "provides": ["vsu-black-paralysis"],
            "display_name": "VSU: Black Paralysis Assets",
            "version": ver,
            "opengl": "any",
            "distro": "debian",  # shared across debian/ubuntu/mint
            "distro_version": "all",
            "arch": "all",
            "pkg_type": "deb",
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    # PWCU Assets (RPM):
    # e.g.: pwcu_0.10.0-alpha2-fedora-43.rpm
    #       pwcu_0.10.0-alpha2-opensuse-leap-16.0.rpm
    #       pwcu_0.10.0-alpha2-rocky-10.2.rpm
    #       pwcu_0.8.1-fedora-43.rpm
    m_pwcu_rpm = re.match(
        r"^[Pp][Ww][Cc][Uu][_-]v?([0-9a-zA-Z\.\-]+?)-([a-zA-Z\-]+)-([0-9a-zA-Z\.\-]+)\.rpm$",
        filename
    )
    if m_pwcu_rpm:
        ver, distro_raw, dist_ver_raw = m_pwcu_rpm.groups()
        distro = distro_raw.lower()
        if distro == "centos":
            distro = "rocky"
        dist_ver = dist_ver_raw.lower()
        if distro.startswith("opensuse"):
            distro = "opensuse"
            dist_ver = dist_ver.replace("leap-", "")

        return {
            "component": "assets",
            "package_name": "pwcu",
            "provides": ["vs-pwcu-privateer"],
            "display_name": "Privateer: Wing Commander Universe Assets",
            "version": ver,
            "opengl": "any",
            "distro": distro,
            "distro_version": dist_ver,
            "arch": "noarch",
            "pkg_type": "rpm",
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    # PWCU Assets (DEB):
    # e.g.: pwcu_0.10.0-alpha2.deb
    #       pwcu_0.8.1.deb
    m_pwcu_deb = re.match(r"^[Pp][Ww][Cc][Uu][_-]v?([0-9a-zA-Z\.\-]+?)(?:-Linux)?\.deb$", filename)
    if m_pwcu_deb:
        ver = m_pwcu_deb.group(1)
        return {
            "component": "assets",
            "package_name": "pwcu",
            "provides": ["vs-pwcu-privateer"],
            "display_name": "Privateer: Wing Commander Universe Assets",
            "version": ver,
            "opengl": "any",
            "distro": "debian",  # shared across debian/ubuntu/mint
            "distro_version": "all",
            "arch": "all",
            "pkg_type": "deb",
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "download_url": download_url,
            "release_tag": release_tag,
            "repo_source": repo_source,
            "prerelease": is_prerelease
        }

    return None

def collect_release_data():
    cache = load_checksums_cache()
    meta_cache = load_metadata_cache()
    vse_releases = fetch_github_releases(VSE_API_URL)
    assets_releases = fetch_github_releases(ASSETS_API_URL)
    vsubp_releases = fetch_github_releases(VSUBP_API_URL)
    pwcu_releases = fetch_github_releases(PWCU_API_URL)

    packages = []
    seen_urls = set()

    for rel_list, repo_source in [
        (vse_releases, "Vega-Strike-Engine-Source"),
        (assets_releases, "Assets-Production"),
        (vsubp_releases, "vsu-black-paralysis"),
        (pwcu_releases, "privateer_wcu"),
    ]:
        for r in rel_list:
            tag = r.get("tag_name", "")
            is_pre = r.get("prerelease", False)
            for a in r.get("assets", []):
                pkg = parse_package_asset(a, tag, repo_source, is_pre, cache)
                if pkg and pkg["download_url"] not in seen_urls:
                    get_package_metadata(pkg["pkg_type"], pkg["download_url"], meta_cache)
                    packages.append(pkg)
                    seen_urls.add(pkg["download_url"])

    save_checksums_cache(cache)
    save_metadata_cache(meta_cache)
    return packages

def _version_sort_key(ver_str):
    """Natural sort key for release versions so stable > rc > beta > alpha > pre-alpha."""
    v = ver_str.lower()
    m = re.match(r"^(\d+(?:\.\d+)*)(?:-(.+))?$", v)
    if not m:
        return ((0,), 0, ())
    nums = tuple(int(x) for x in m.group(1).split("."))
    suffix = m.group(2)
    if not suffix:
        return (nums, 4, ())
    if suffix.startswith("rc"):
        rank = 3
    elif suffix.startswith("beta"):
        rank = 2
    elif suffix.startswith("alpha"):
        rank = 1
    else:
        rank = 0
    suffix_nums = tuple(int(x) for x in re.findall(r"\d+", suffix))
    return (nums, rank, suffix_nums)

def _pkg_preference_key(p):
    """Higher tuple wins when deduplicating identical NEVRA / (Package, Version, Arch)."""
    ver_key = _version_sort_key(p.get("version", "0"))
    gl_rank = 2 if p.get("opengl") == "GLVND" else (1 if p.get("opengl") == "any" else 0)
    dist_nums = tuple(int(x) for x in re.findall(r"\d+", p.get("distro_version", "")))
    return (ver_key, dist_nums, gl_rank)

def _format_rpm_entry(entry):
    attrs = [f'name={xml_quoteattr(entry["name"])}']
    if entry.get("flags"):
        attrs.append(f'flags={xml_quoteattr(entry["flags"])}')
    if entry.get("epoch") is not None:
        attrs.append(f'epoch={xml_quoteattr(str(entry["epoch"]))}')
    if entry.get("ver"):
        attrs.append(f'ver={xml_quoteattr(entry["ver"])}')
    if entry.get("rel"):
        attrs.append(f'rel={xml_quoteattr(entry["rel"])}')
    return f'        <rpm:entry {" ".join(attrs)}/>'

def _get_friendly_aliases(p):
    aliases = list(p.get("provides", []))
    pkg_lower = p.get("package_name", "").lower()
    if p.get("component") == "engine":
        for a in ("vegastrike", "Vega-Strike"):
            if a not in aliases:
                aliases.append(a)
    elif pkg_lower == "vsutcs":
        for a in ("vsutcs", "vsUTCS", "vegastrike-upon-the-coldest-sea"):
            if a not in aliases:
                aliases.append(a)
    elif pkg_lower in ("vsubp", "vsu-black-paralysis"):
        for a in ("vsubp", "vsuBP", "vsu-black-paralysis"):
            if a not in aliases:
                aliases.append(a)
    elif pkg_lower in ("pwcu", "vs-pwcu-privateer"):
        for a in ("pwcu", "vs-pwcu-privateer"):
            if a not in aliases:
                aliases.append(a)
    return aliases

def generate_rpm_repodata(output_dir, packages_list, meta_cache=None, allow_empty=False):
    """
    Generates repomd.xml and primary.xml.gz inside output_dir/repodata/
    pointing directly to package URLs on GitHub Releases.
    Uses real RPM header metadata (name, version, arch, requires, provides)
    extracted via HTTP Range requests and cached in _data/package_metadata_cache.json.
    """
    if not packages_list and not allow_empty:
        return

    repodata_dir = os.path.join(output_dir, "repodata")
    os.makedirs(repodata_dir, exist_ok=True)

    now_ts = int(datetime.now(timezone.utc).timestamp())

    # Deduplicate by actual RPM NEVRA keeping the newest release / preferred variant (GLVND)
    deduped = {}
    for p in packages_list:
        meta = (meta_cache or {}).get(p["download_url"]) or {}
        rpm_name = meta.get("name") or p["package_name"]
        rpm_epoch = str(meta.get("epoch", "0"))
        rpm_ver = meta.get("version") or p["version"].replace("-", ".")
        rpm_rel = meta.get("release") or "1"
        rpm_arch = meta.get("arch") or p["arch"]
        nevra = (rpm_name, rpm_epoch, rpm_ver, rpm_rel, rpm_arch)
        if nevra not in deduped or _pkg_preference_key(p) > _pkg_preference_key(deduped[nevra]):
            deduped[nevra] = p

    selected_pkgs = sorted(deduped.values(), key=lambda p: (p["package_name"], _pkg_preference_key(p)), reverse=True)

    # Build primary.xml content
    primary_xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<metadata xmlns="http://linux.duke.edu/metadata/common" xmlns:rpm="http://linux.duke.edu/metadata/rpm" packages="{len(selected_pkgs)}">'
    ]

    for p in selected_pkgs:
        meta = (meta_cache or {}).get(p["download_url"]) or {}
        pkg_name = meta.get("name") or p["package_name"]
        arch = meta.get("arch") or p["arch"]
        epoch = str(meta.get("epoch", "0"))
        ver = meta.get("version") or p["version"].replace("-", ".")
        rel = meta.get("release") or "1"
        sha256 = p["sha256"] or "0" * 64
        size = p["size"]
        installed_size = meta.get("installed_size") or size
        url = p["download_url"]
        license_str = meta.get("license") or "GPLv2+"
        summary = p["display_name"]
        if p["package_name"] == "vegastrike":
            description = "Vega Strike 3D Space Flight Simulator"
        elif p["package_name"] == "vsutcs":
            description = "Vega Strike Upon the Coldest Sea Game Data"
        elif p["package_name"].lower() in ("vsubp", "vsu-black-paralysis"):
            description = "VSU Black Paralysis Game Data"
        elif p["package_name"].lower() in ("pwcu", "vs-pwcu-privateer"):
            description = "Privateer Wing Commander Universe Game Data"
        else:
            description = p.get("display_name", "")

        # Merge real RPM provides with friendly aliases
        provides_entries = list(meta.get("provides") or [])
        existing_prov_names = {e["name"] for e in provides_entries}
        if pkg_name not in existing_prov_names:
            provides_entries.insert(0, {"name": pkg_name, "flags": "EQ", "epoch": epoch, "ver": ver, "rel": rel})
            existing_prov_names.add(pkg_name)
        for alias in _get_friendly_aliases(p):
            if alias not in existing_prov_names:
                provides_entries.append({"name": alias, "flags": "EQ", "epoch": epoch, "ver": ver, "rel": rel})
                existing_prov_names.add(alias)

        requires_entries = list(meta.get("requires") or [])
        conflicts_entries = list(meta.get("conflicts") or [])
        obsoletes_entries = list(meta.get("obsoletes") or [])

        primary_xml_lines.append('  <package type="rpm">')
        primary_xml_lines.append(f'    <name>{xml_escape(pkg_name)}</name>')
        primary_xml_lines.append(f'    <arch>{xml_escape(arch)}</arch>')
        primary_xml_lines.append(f'    <version epoch={xml_quoteattr(epoch)} ver={xml_quoteattr(ver)} rel={xml_quoteattr(rel)}/>')
        primary_xml_lines.append(f'    <checksum type="sha256" pkgid="YES">{xml_escape(sha256)}</checksum>')
        primary_xml_lines.append(f'    <summary>{xml_escape(summary)}</summary>')
        primary_xml_lines.append(f'    <description>{xml_escape(description)}</description>')
        primary_xml_lines.append('    <packager>Vega Strike Team</packager>')
        primary_xml_lines.append('    <url>https://www.vega-strike.org</url>')
        primary_xml_lines.append(f'    <time file="{now_ts}" build="{now_ts}"/>')
        primary_xml_lines.append(f'    <size package="{size}" installed="{installed_size}" archive="{installed_size}"/>')
        primary_xml_lines.append(f'    <location href={xml_quoteattr(url)}/>')
        primary_xml_lines.append('    <format>')
        primary_xml_lines.append(f'      <rpm:license>{xml_escape(license_str)}</rpm:license>')
        primary_xml_lines.append('      <rpm:vendor>Vega Strike</rpm:vendor>')
        primary_xml_lines.append('      <rpm:group>Amusements/Games</rpm:group>')
        if meta.get("header_start") and meta.get("header_end"):
            primary_xml_lines.append(f'      <rpm:header-range start="{meta["header_start"]}" end="{meta["header_end"]}"/>')
        primary_xml_lines.append('      <rpm:provides>')
        for prov in provides_entries:
            primary_xml_lines.append(_format_rpm_entry(prov))
        primary_xml_lines.append('      </rpm:provides>')
        if requires_entries:
            primary_xml_lines.append('      <rpm:requires>')
            for req in requires_entries:
                primary_xml_lines.append(_format_rpm_entry(req))
            primary_xml_lines.append('      </rpm:requires>')
        if conflicts_entries:
            primary_xml_lines.append('      <rpm:conflicts>')
            for conf in conflicts_entries:
                primary_xml_lines.append(_format_rpm_entry(conf))
            primary_xml_lines.append('      </rpm:conflicts>')
        if obsoletes_entries:
            primary_xml_lines.append('      <rpm:obsoletes>')
            for obs in obsoletes_entries:
                primary_xml_lines.append(_format_rpm_entry(obs))
            primary_xml_lines.append('      </rpm:obsoletes>')
        primary_xml_lines.append('    </format>')
        primary_xml_lines.append('  </package>')

    primary_xml_lines.append('</metadata>\n')
    primary_xml_bytes = "\n".join(primary_xml_lines).encode("utf-8")
    primary_open_checksum = hashlib.sha256(primary_xml_bytes).hexdigest()
    primary_open_size = len(primary_xml_bytes)

    primary_gz_path = os.path.join(repodata_dir, "primary.xml.gz")
    with gzip.open(primary_gz_path, "wb") as f_gz:
        f_gz.write(primary_xml_bytes)

    with open(primary_gz_path, "rb") as f_check:
        primary_gz_bytes = f_check.read()
    primary_gz_checksum = hashlib.sha256(primary_gz_bytes).hexdigest()
    primary_gz_size = len(primary_gz_bytes)

    # Build repomd.xml
    repomd_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<repomd xmlns="http://linux.duke.edu/metadata/repo" xmlns:rpm="http://linux.duke.edu/metadata/rpm">
  <data type="primary">
    <checksum type="sha256">{primary_gz_checksum}</checksum>
    <open-checksum type="sha256">{primary_open_checksum}</open-checksum>
    <location href="repodata/primary.xml.gz"/>
    <timestamp>{now_ts}</timestamp>
    <size>{primary_gz_size}</size>
    <open-size>{primary_open_size}</open-size>
  </data>
</repomd>
"""
    with open(os.path.join(repodata_dir, "repomd.xml"), "w", encoding="utf-8") as f_repomd:
        f_repomd.write(repomd_xml)

def generate_deb_repository(output_dir, suite, components_pkgs, distro_label="Debian", meta_cache=None):
    """
    components_pkgs: dict like {"main": [pkgs], "testing": [pkgs]}
    Generates dists/<suite>/Release and dists/<suite>/<comp>/binary-<arch>/Packages[.gz]
    using real DEB control metadata extracted via HTTP Range requests.
    """
    dists_suite_dir = os.path.join(output_dir, "dists", suite)
    os.makedirs(dists_suite_dir, exist_ok=True)

    def resolved_deb_arch(p):
        meta = (meta_cache or {}).get(p["download_url"]) or {}
        return meta.get("architecture") or p["arch"]

    # Clean up obsolete components and architecture subdirectories
    for comp_name in ["main", "testing"]:
        comp_dir = os.path.join(dists_suite_dir, comp_name)
        pkgs = components_pkgs.get(comp_name, [])
        if not pkgs:
            if os.path.exists(comp_dir):
                shutil.rmtree(comp_dir)
            continue

        active_arches = set(resolved_deb_arch(p) for p in pkgs)
        if os.path.exists(comp_dir):
            for entry in os.listdir(comp_dir):
                if entry.startswith("binary-"):
                    arch_part = entry.replace("binary-", "")
                    if arch_part not in active_arches:
                        shutil.rmtree(os.path.join(comp_dir, entry))

    release_files_meta = []
    all_architectures = set()

    for comp_name, pkgs in components_pkgs.items():
        if not pkgs:
            continue
        arch_map = {}
        for p in pkgs:
            arch = resolved_deb_arch(p)
            arch_map.setdefault(arch, []).append(p)
            all_architectures.add(arch)

        for arch, arch_pkgs in arch_map.items():
            bin_dir = os.path.join(dists_suite_dir, comp_name, f"binary-{arch}")
            os.makedirs(bin_dir, exist_ok=True)

            # Deduplicate by (Package, Version, Architecture) keeping newest release / GLVND
            deduped = {}
            for p in arch_pkgs:
                meta = (meta_cache or {}).get(p["download_url"]) or {}
                deb_pkg = meta.get("package") or p["package_name"]
                deb_ver = meta.get("version") or f'{p["version"].replace("-", "~")}-1'
                key = (deb_pkg, deb_ver, arch)
                if key not in deduped or _pkg_preference_key(p) > _pkg_preference_key(deduped[key]):
                    deduped[key] = p

            pkg_entries = []
            for p in sorted(deduped.values(), key=lambda x: (x["package_name"], _pkg_preference_key(x)), reverse=True):
                meta = (meta_cache or {}).get(p["download_url"]) or {}
                deb_pkg = meta.get("package") or p["package_name"]
                deb_ver = meta.get("version") or f'{p["version"].replace("-", "~")}-1'
                sha256 = p["sha256"] or "0" * 64
                size = p["size"]
                installed_size = meta.get("installed_size") or str(max(1, size // 1024))
                section = meta.get("section") or "games"
                priority = meta.get("priority") or "optional"

                entry = [
                    f"Package: {deb_pkg}",
                    f"Version: {deb_ver}",
                    f"Architecture: {arch}",
                    f"Maintainer: Vega Strike Development Team <maintainer@vega-strike.org>",
                    f"Installed-Size: {installed_size}",
                ]
                if meta.get("depends"):
                    entry.append(f"Depends: {meta['depends']}")
                if meta.get("recommends"):
                    entry.append(f"Recommends: {meta['recommends']}")
                if meta.get("suggests"):
                    entry.append(f"Suggests: {meta['suggests']}")
                if meta.get("conflicts"):
                    entry.append(f"Conflicts: {meta['conflicts']}")
                if meta.get("replaces"):
                    entry.append(f"Replaces: {meta['replaces']}")

                # Merge real DEB Provides with friendly lowercase aliases
                prov_list = [x.strip() for x in (meta.get("provides") or "").split(",") if x.strip()]
                for alias in _get_friendly_aliases(p):
                    alias_l = alias.lower()
                    if alias_l != deb_pkg.lower() and alias_l not in prov_list:
                        prov_list.append(alias_l)
                if prov_list:
                    entry.append(f"Provides: {', '.join(prov_list)}")

                entry.extend([
                    f"Filename: {p['download_url']}",
                    f"Size: {size}",
                    f"SHA256: {sha256}",
                    f"Section: {section}",
                    f"Priority: {priority}",
                    f"Homepage: https://www.vega-strike.org",
                    f"Description: {p['display_name']}",
                    f" Vega Strike is an Open Source 3D Action-Space-Sim that lets you trade,",
                    f" fight, and explore in a vast universe."
                ])
                pkg_entries.append("\n".join(entry))

            packages_content = ("\n\n".join(pkg_entries) + "\n").encode("utf-8")

            pkgs_path = os.path.join(bin_dir, "Packages")
            with open(pkgs_path, "wb") as f_pkg:
                f_pkg.write(packages_content)

            pkgs_gz_path = os.path.join(bin_dir, "Packages.gz")
            with gzip.open(pkgs_gz_path, "wb") as f_gz:
                f_gz.write(packages_content)

            rel_pkgs_path = f"{comp_name}/binary-{arch}/Packages"
            rel_pkgs_gz_path = f"{comp_name}/binary-{arch}/Packages.gz"

            with open(pkgs_gz_path, "rb") as f_gz_read:
                gz_bytes = f_gz_read.read()

            release_files_meta.append((rel_pkgs_path, len(packages_content), hashlib.md5(packages_content).hexdigest(), hashlib.sha256(packages_content).hexdigest()))
            release_files_meta.append((rel_pkgs_gz_path, len(gz_bytes), hashlib.md5(gz_bytes).hexdigest(), hashlib.sha256(gz_bytes).hexdigest()))

    active_components = [c for c, pkgs in components_pkgs.items() if pkgs]
    if not active_components:
        return

    date_str = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S UTC")
    release_lines = [
        f"Origin: Vega Strike",
        f"Label: Vega Strike {distro_label} Repository",
        f"Suite: {suite}",
        f"Codename: {suite}",
        f"Components: {' '.join(sorted(active_components))}",
        f"Architectures: {' '.join(sorted(all_architectures))}",
        f"Description: Vega Strike Official Packages for {distro_label} ({suite})",
        f"Date: {date_str}",
        f"MD5Sum:"
    ]
    for rel_path, fsize, fmd5, fsha256 in release_files_meta:
        release_lines.append(f" {fmd5} {fsize} {rel_path}")

    release_lines.append("SHA256:")
    for rel_path, fsize, fmd5, fsha256 in release_files_meta:
        release_lines.append(f" {fsha256} {fsize} {rel_path}")

    with open(os.path.join(dists_suite_dir, "Release"), "w", encoding="utf-8") as f_rel:
        f_rel.write("\n".join(release_lines) + "\n")

def generate_landing_page(packages):
    """
    Generates a responsive repositories/index.html page with copy-paste instructions
    for Stable and Testing channels across all supported distributions.
    """
    now_date = datetime.now(timezone.utc).strftime("%B %d, %Y")

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Vega Strike - Linux Package Repositories</title>
  <link rel="stylesheet" href="/assets/css/bootstrap.min.css">
  <link rel="stylesheet" href="/assets/css/main.css">
  <style>
    body {{
      background-color: #060606;
      color: #e0e0e0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    }}
    .repo-header {{
      background: linear-gradient(180deg, #181c24 0%, #0d0f12 100%);
      border-bottom: 1px solid #2a313d;
      padding: 40px 0 30px;
      margin-bottom: 30px;
    }}
    .repo-card {{
      background: #14171d;
      border: 1px solid #272d38;
      border-radius: 8px;
      padding: 24px;
      margin-bottom: 24px;
      transition: border-color 0.2s ease;
    }}
    pre.code-block {{
      background: #090a0d;
      border: 1px solid #222630;
      border-radius: 6px;
      color: #79c0ff;
      padding: 14px;
      font-size: 0.9em;
      position: relative;
      overflow-x: auto;
    }}
    .btn-copy {{
      position: absolute;
      top: 8px;
      right: 8px;
      background: #21262d;
      border: 1px solid #363b42;
      color: #c9d1d9;
      font-size: 0.75em;
      padding: 3px 8px;
      border-radius: 4px;
      cursor: pointer;
    }}
    .btn-copy:hover {{
      background: #30363d;
      color: #fff;
    }}
    .nav-tabs > li > a {{
      color: #8b949e;
      background: transparent;
      border: 1px solid transparent;
      font-weight: 600;
    }}
    .nav-tabs > li.active > a, .nav-tabs > li.active > a:focus, .nav-tabs > li.active > a:hover {{
      color: #58a6ff;
      background-color: #14171d;
      border: 1px solid #272d38;
      border-bottom-color: transparent;
    }}
    .tab-content {{
      background: #14171d;
      border: 1px solid #272d38;
      border-top: none;
      border-radius: 0 0 8px 8px;
      padding: 24px;
    }}
    .channel-box {{
      background: #0e1117;
      border: 1px solid #272d38;
      border-radius: 6px;
      padding: 18px;
      margin-top: 15px;
      margin-bottom: 20px;
    }}
    .channel-title {{
      font-size: 1.1em;
      font-weight: 600;
      margin-top: 0;
      margin-bottom: 10px;
    }}
    .channel-stable {{ border-left: 4px solid #2ea043; }}
    .channel-testing {{ border-left: 4px solid #dbab09; }}
    a.site-nav {{
      color: #58a6ff;
      text-decoration: none;
    }}
    a.site-nav:hover {{
      text-decoration: underline;
    }}
  </style>
</head>
<body>

  <div class="repo-header">
    <div class="container">
      <p><a href="/" class="site-nav">&larr; Back to Vega Strike Home</a> | <a href="/install/" class="site-nav">Installation Guide</a></p>
      <h1>Vega Strike Linux Repositories</h1>
      <p class="lead" style="color: #8b949e;">Official static repositories for Fedora, openSUSE, Rocky Linux / RHEL, Debian, and Ubuntu.</p>
      <small style="color: #6e7681;">Updated: {now_date} &bull; Packages served directly from GitHub Releases CDN</small>
    </div>
  </div>

  <div class="container" style="padding-bottom: 60px;">
    
    <div class="alert alert-info" style="background-color: #0d2238; border-color: #1f4266; color: #a5d6ff;">
      <strong>Note:</strong> Vega Strike provides two release channels:
      <ul style="margin-top: 8px; margin-bottom: 8px;">
        <li><strong style="color: #56d364;">Stable Channel (Default):</strong> Official releases (e.g. 0.9.1, 0.9.0, 0.8.0). Enabled by default.</li>
        <li><strong style="color: #e3b341;">Testing Channel (Opt-in):</strong> Latest preview alphas and betas (e.g. 0.10.x, 0.11.x, Black Paralysis, PWCU). Disabled by default.</li>
      </ul>
      <strong>Available Packages:</strong>
      <ul style="margin-top: 4px; margin-bottom: 0;">
        <li><code>vegastrike</code> &mdash; Core Game Engine</li>
        <li><code>vegastrike-upon-the-coldest-sea</code> &mdash; Vega Strike: Upon the Coldest Sea Assets <em>(also installable as <code>vsutcs</code>)</em></li>
        <li><code>vsu-black-paralysis</code> &mdash; VSU: Black Paralysis Assets <em>(also installable as <code>vsubp</code>)</em></li>
        <li><code>pwcu</code> &mdash; Privateer: Wing Commander Universe Assets <em>(also installable as <code>vs-pwcu-privateer</code>)</em></li>
      </ul>
    </div>

    <!-- Nav tabs -->
    <ul class="nav nav-tabs" role="tablist">
      <li role="presentation" class="active"><a href="#fedora" aria-controls="fedora" role="tab" data-toggle="tab">Fedora / RPM</a></li>
      <li role="presentation"><a href="#opensuse" aria-controls="opensuse" role="tab" data-toggle="tab">openSUSE / Zypper</a></li>
      <li role="presentation"><a href="#rocky" aria-controls="rocky" role="tab" data-toggle="tab">Rocky Linux / EL</a></li>
      <li role="presentation"><a href="#debian" aria-controls="debian" role="tab" data-toggle="tab">Debian</a></li>
      <li role="presentation"><a href="#ubuntu" aria-controls="ubuntu" role="tab" data-toggle="tab">Ubuntu / Mint</a></li>
    </ul>

    <!-- Tab panes -->
    <div class="tab-content">
      
      <!-- Fedora Tab -->
      <div role="tabpanel" class="tab-pane active" id="fedora">
        <h3>Fedora (DNF / RPM)</h3>
        
        <h4>1. Add the Repository File</h4>
        <pre class="code-block"><code>sudo curl -sSL https://www.vega-strike.org/repositories/fedora/vegastrike-fedora.repo -o /etc/yum.repos.d/vegastrike-fedora.repo</code></pre>
        <p><small>Or with DNF5: <code>sudo dnf config-manager addrepo --from-repofile=https://www.vega-strike.org/repositories/fedora/vegastrike-fedora.repo</code> &bull; <a href="/repositories/fedora/vegastrike-fedora.repo" download class="site-nav">Download vegastrike-fedora.repo</a></small></p>

        <div class="channel-box channel-stable">
          <h4 class="channel-title" style="color: #56d364;">Stable Channel (Default)</h4>
          <p>Installs the latest official stable release (e.g. 0.9.1):</p>
          <pre class="code-block"><code>sudo dnf install vegastrike vegastrike-upon-the-coldest-sea</code></pre>
          <p><small>Also installable using the alias: <code>sudo dnf install vegastrike vsutcs</code></small></p>
        </div>

        <div class="channel-box channel-testing">
          <h4 class="channel-title" style="color: #e3b341;">Testing Channel (Alphas &amp; Betas: 0.10.x, 0.11.x, Black Paralysis, PWCU)</h4>
          <p>To install preview builds, Black Paralysis, or PWCU:</p>
          <pre class="code-block"><code># Install Vega Strike Engine &amp; Upon the Coldest Sea
sudo dnf install --enablerepo=vegastrike-testing vegastrike vegastrike-upon-the-coldest-sea

# Install VSU: Black Paralysis
sudo dnf install --enablerepo=vegastrike-testing vegastrike vsu-black-paralysis

# Install Privateer: Wing Commander Universe (PWCU)
sudo dnf install --enablerepo=vegastrike-testing vegastrike pwcu</code></pre>
          <p><small>To permanently enable testing (DNF5): <code>sudo dnf config-manager setopt vegastrike-testing.enabled=1</code></small></p>
        </div>
      </div>

      <!-- openSUSE Tab -->
      <div role="tabpanel" class="tab-pane" id="opensuse">
        <h3>openSUSE Leap (Zypper / YaST)</h3>

        <h4>1. Add the Repository</h4>
        <pre class="code-block"><code>sudo zypper addrepo https://www.vega-strike.org/repositories/opensuse/vegastrike-opensuse.repo
sudo zypper refresh</code></pre>

        <div class="channel-box channel-stable">
          <h4 class="channel-title" style="color: #56d364;">Stable Channel (Default)</h4>
          <pre class="code-block"><code>sudo zypper install vegastrike vegastrike-upon-the-coldest-sea</code></pre>
        </div>

        <div class="channel-box channel-testing">
          <h4 class="channel-title" style="color: #e3b341;">Testing Channel (Alphas &amp; Betas: 0.10.x, 0.11.x, Black Paralysis, PWCU)</h4>
          <pre class="code-block"><code># Install Vega Strike Engine &amp; Upon the Coldest Sea
sudo zypper install --from vegastrike-testing vegastrike vegastrike-upon-the-coldest-sea

# Install VSU: Black Paralysis
sudo zypper install --from vegastrike-testing vegastrike vsu-black-paralysis

# Install Privateer: Wing Commander Universe (PWCU)
sudo zypper install --from vegastrike-testing vegastrike pwcu</code></pre>
        </div>
      </div>

      <!-- Rocky Linux Tab -->
      <div role="tabpanel" class="tab-pane" id="rocky">
        <h3>Rocky Linux / RHEL / CentOS Stream (DNF)</h3>

        <h4>1. Enable EPEL &amp; Add the Repository</h4>
        <pre class="code-block"><code>sudo dnf install epel-release
sudo curl -sSL https://www.vega-strike.org/repositories/rocky/vegastrike-rocky.repo -o /etc/yum.repos.d/vegastrike-rocky.repo</code></pre>

        <div class="channel-box channel-stable">
          <h4 class="channel-title" style="color: #56d364;">Stable Channel (Default)</h4>
          <pre class="code-block"><code>sudo dnf install vegastrike vegastrike-upon-the-coldest-sea</code></pre>
        </div>

        <div class="channel-box channel-testing">
          <h4 class="channel-title" style="color: #e3b341;">Testing Channel (Alphas &amp; Betas: 0.10.x, 0.11.x, Black Paralysis, PWCU)</h4>
          <pre class="code-block"><code># Install Vega Strike Engine &amp; Upon the Coldest Sea
sudo dnf install --enablerepo=vegastrike-testing vegastrike vegastrike-upon-the-coldest-sea

# Install VSU: Black Paralysis
sudo dnf install --enablerepo=vegastrike-testing vegastrike vsu-black-paralysis

# Install Privateer: Wing Commander Universe (PWCU)
sudo dnf install --enablerepo=vegastrike-testing vegastrike pwcu</code></pre>
        </div>
      </div>

      <!-- Debian Tab -->
      <div role="tabpanel" class="tab-pane" id="debian">
        <h3>Debian (APT)</h3>

        <div class="channel-box channel-stable">
          <h4 class="channel-title" style="color: #56d364;">Stable Channel (Default)</h4>
          <p>Configures the repository for your Debian suite (component <code>main</code>):</p>
          <pre class="code-block"><code>. /etc/os-release
sudo curl -sSL "https://www.vega-strike.org/repositories/debian/vegastrike-${{VERSION_CODENAME}}.sources" -o /etc/apt/sources.list.d/vegastrike.sources
sudo apt update
sudo apt install vegastrike vegastrike-upon-the-coldest-sea</code></pre>
        </div>

        <div class="channel-box channel-testing">
          <h4 class="channel-title" style="color: #e3b341;">Testing Channel (Alphas &amp; Betas: 0.10.x, 0.11.x, Black Paralysis, PWCU)</h4>
          <p>To enable preview testing builds (component <code>testing</code>):</p>
          <pre class="code-block"><code>. /etc/os-release
echo "deb [trusted=yes] https://www.vega-strike.org/repositories/debian ${{VERSION_CODENAME}} testing" | sudo tee /etc/apt/sources.list.d/vegastrike-testing.list
sudo apt update

# Install Upon the Coldest Sea, Black Paralysis, or PWCU:
sudo apt install vegastrike vegastrike-upon-the-coldest-sea
sudo apt install vegastrike vsu-black-paralysis
sudo apt install vegastrike pwcu</code></pre>
        </div>
      </div>

      <!-- Ubuntu Tab -->
      <div role="tabpanel" class="tab-pane" id="ubuntu">
        <h3>Ubuntu &amp; Linux Mint (APT)</h3>

        <div class="channel-box channel-stable">
          <h4 class="channel-title" style="color: #56d364;">Stable Channel (Default)</h4>
          <pre class="code-block"><code>. /etc/os-release
sudo curl -sSL "https://www.vega-strike.org/repositories/ubuntu/vegastrike-${{VERSION_CODENAME}}.sources" -o /etc/apt/sources.list.d/vegastrike.sources
sudo apt update
sudo apt install vegastrike vegastrike-upon-the-coldest-sea</code></pre>
        </div>

        <div class="channel-box channel-testing">
          <h4 class="channel-title" style="color: #e3b341;">Testing Channel (Alphas &amp; Betas: 0.10.x, 0.11.x, Black Paralysis, PWCU)</h4>
          <pre class="code-block"><code>. /etc/os-release
echo "deb [trusted=yes] https://www.vega-strike.org/repositories/ubuntu ${{VERSION_CODENAME}} testing" | sudo tee /etc/apt/sources.list.d/vegastrike-testing.list
sudo apt update

# Install Upon the Coldest Sea, Black Paralysis, or PWCU:
sudo apt install vegastrike vegastrike-upon-the-coldest-sea
sudo apt install vegastrike vsu-black-paralysis
sudo apt install vegastrike pwcu</code></pre>
        </div>
      </div>

    </div>

    <div style="margin-top: 40px;">
      <h3>Channel &amp; Repository Layout</h3>
      <p style="color: #8b949e;">Each distribution provides separate Stable and Testing repodata:</p>
      <ul>
        <li><strong>Fedora Stable:</strong> <code>/repositories/fedora/$releasever/$basearch/repodata/repomd.xml</code></li>
        <li><strong>Fedora Testing:</strong> <code>/repositories/fedora-testing/$releasever/$basearch/repodata/repomd.xml</code></li>
        <li><strong>openSUSE Stable:</strong> <code>/repositories/opensuse/leap/$releasever/$basearch/repodata/repomd.xml</code></li>
        <li><strong>openSUSE Testing:</strong> <code>/repositories/opensuse-testing/leap/$releasever/$basearch/repodata/repomd.xml</code></li>
        <li><strong>Rocky Linux Stable:</strong> <code>/repositories/rocky/$releasever/$basearch/repodata/repomd.xml</code></li>
        <li><strong>Rocky Linux Testing:</strong> <code>/repositories/rocky-testing/$releasever/$basearch/repodata/repomd.xml</code></li>
        <li><strong>Debian &amp; Ubuntu:</strong> Component <code>main</code> (Stable) and Component <code>testing</code> (Alphas/Betas)</li>
      </ul>
      <p style="color: #8b949e;">All package files stream on demand from official GitHub Release binaries.</p>
    </div>

  </div>

  <script src="https://code.jquery.com/jquery-1.12.4.min.js"></script>
  <script src="/assets/js/bootstrap.min.js"></script>
  <script>
    // Native robust tab switching support (works offline and alongside Bootstrap)
    document.addEventListener("DOMContentLoaded", function () {{
      var tabLinks = document.querySelectorAll('.nav-tabs a[data-toggle="tab"]');
      tabLinks.forEach(function (link) {{
        link.addEventListener("click", function (e) {{
          e.preventDefault();
          var targetId = this.getAttribute("href");
          if (!targetId || targetId === "#") return;

          var navList = this.closest("ul");
          if (navList) {{
            navList.querySelectorAll("li").forEach(function (li) {{
              li.classList.remove("active");
            }});
          }}
          if (this.parentElement) {{
            this.parentElement.classList.add("active");
          }}

          var tabContent = document.querySelector(".tab-content");
          if (tabContent) {{
            tabContent.querySelectorAll(".tab-pane").forEach(function (pane) {{
              pane.classList.remove("active");
            }});
            var targetPane = document.querySelector(targetId);
            if (targetPane) {{
              targetPane.classList.add("active");
            }}
          }}
        }});
      }});

      // Add copy button functionality to code blocks
      document.querySelectorAll("pre.code-block").forEach(function (block) {{
        var btn = document.createElement("button");
        btn.className = "btn-copy";
        btn.textContent = "Copy";
        btn.addEventListener("click", function () {{
          var code = block.querySelector("code") ? block.querySelector("code").innerText : block.innerText;
          navigator.clipboard.writeText(code.trim()).then(function () {{
            btn.textContent = "Copied!";
            setTimeout(function () {{ btn.textContent = "Copy"; }}, 2000);
          }});
        }});
        block.appendChild(btn);
      }});
    }});
  </script>
</body>
</html>
"""
    with open(os.path.join(REPOS_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)

def build_repositories(packages):
    os.makedirs(REPOS_DIR, exist_ok=True)
    meta_cache = load_metadata_cache()

    # 1. Fedora RPM repositories (Stable & Testing)
    fedora_dir = os.path.join(REPOS_DIR, "fedora")
    fedora_testing_dir = os.path.join(REPOS_DIR, "fedora-testing")
    os.makedirs(fedora_dir, exist_ok=True)
    os.makedirs(fedora_testing_dir, exist_ok=True)

    fedora_repo_content = """[vegastrike]
name=Vega Strike - Fedora $releasever - $basearch
baseurl=https://www.vega-strike.org/repositories/fedora/$releasever/$basearch/
enabled=1
skip_if_unavailable=1
gpgcheck=0
repo_gpgcheck=0
metadata_expire=1d

[vegastrike-testing]
name=Vega Strike Testing (Alphas & Betas) - Fedora $releasever - $basearch
baseurl=https://www.vega-strike.org/repositories/fedora-testing/$releasever/$basearch/
enabled=0
skip_if_unavailable=1
gpgcheck=0
repo_gpgcheck=0
metadata_expire=1d
"""
    with open(os.path.join(fedora_dir, "vegastrike-fedora.repo"), "w") as f:
        f.write(fedora_repo_content)
    with open(os.path.join(fedora_testing_dir, "vegastrike-fedora.repo"), "w") as f:
        f.write(fedora_repo_content)

    fedora_pkgs = [p for p in packages if p["distro"] == "fedora" and p["pkg_type"] == "rpm"]
    fedora_versions = sorted(list(set(p["distro_version"] for p in fedora_pkgs)))
    for v in fedora_versions:
        stable_v_pkgs = [p for p in fedora_pkgs if p["distro_version"] == v and not p.get("prerelease", False)]
        testing_v_pkgs = [p for p in fedora_pkgs if p["distro_version"] == v and p.get("prerelease", False)]
        # Always write Stable repodata (empty stub for testing-only versions) to avoid 404s
        generate_rpm_repodata(os.path.join(fedora_dir, v, "x86_64"), stable_v_pkgs, meta_cache, allow_empty=True)
        if testing_v_pkgs:
            generate_rpm_repodata(os.path.join(fedora_testing_dir, v, "x86_64"), testing_v_pkgs, meta_cache)

    # 2. openSUSE RPM repositories (Stable & Testing)
    opensuse_dir = os.path.join(REPOS_DIR, "opensuse")
    opensuse_testing_dir = os.path.join(REPOS_DIR, "opensuse-testing")
    os.makedirs(opensuse_dir, exist_ok=True)
    os.makedirs(opensuse_testing_dir, exist_ok=True)

    opensuse_repo_content = """[vegastrike]
name=Vega Strike - openSUSE Leap $releasever
baseurl=https://www.vega-strike.org/repositories/opensuse/leap/$releasever/$basearch/
enabled=1
gpgcheck=0
repo_gpgcheck=0
metadata_expire=1d

[vegastrike-testing]
name=Vega Strike Testing (Alphas & Betas) - openSUSE Leap $releasever
baseurl=https://www.vega-strike.org/repositories/opensuse-testing/leap/$releasever/$basearch/
enabled=0
gpgcheck=0
repo_gpgcheck=0
metadata_expire=1d
"""
    with open(os.path.join(opensuse_dir, "vegastrike-opensuse.repo"), "w") as f:
        f.write(opensuse_repo_content)
    with open(os.path.join(opensuse_testing_dir, "vegastrike-opensuse.repo"), "w") as f:
        f.write(opensuse_repo_content)

    opensuse_pkgs = [p for p in packages if p["distro"] in ("opensuse", "opensuse-leap") and p["pkg_type"] == "rpm"]
    opensuse_versions = sorted(list(set(p["distro_version"] for p in opensuse_pkgs)))
    for v in opensuse_versions:
        stable_v_pkgs = [p for p in opensuse_pkgs if p["distro_version"] == v and not p.get("prerelease", False)]
        testing_v_pkgs = [p for p in opensuse_pkgs if p["distro_version"] == v and p.get("prerelease", False)]
        # Always write Stable repodata (empty stub for testing-only versions like 16.0) to avoid 404s
        generate_rpm_repodata(os.path.join(opensuse_dir, "leap", v, "x86_64"), stable_v_pkgs, meta_cache, allow_empty=True)
        if testing_v_pkgs:
            generate_rpm_repodata(os.path.join(opensuse_testing_dir, "leap", v, "x86_64"), testing_v_pkgs, meta_cache)

    # 3. Rocky Linux / EL RPM repositories (Stable & Testing)
    rocky_dir = os.path.join(REPOS_DIR, "rocky")
    rocky_testing_dir = os.path.join(REPOS_DIR, "rocky-testing")
    os.makedirs(rocky_dir, exist_ok=True)
    os.makedirs(rocky_testing_dir, exist_ok=True)

    rocky_repo_content = """[vegastrike]
name=Vega Strike - Rocky Linux $releasever - $basearch
baseurl=https://www.vega-strike.org/repositories/rocky/$releasever/$basearch/
enabled=1
skip_if_unavailable=1
gpgcheck=0
repo_gpgcheck=0
metadata_expire=1d

[vegastrike-testing]
name=Vega Strike Testing (Alphas & Betas) - Rocky Linux $releasever - $basearch
baseurl=https://www.vega-strike.org/repositories/rocky-testing/$releasever/$basearch/
enabled=0
skip_if_unavailable=1
gpgcheck=0
repo_gpgcheck=0
metadata_expire=1d
"""
    with open(os.path.join(rocky_dir, "vegastrike-rocky.repo"), "w") as f:
        f.write(rocky_repo_content)
    with open(os.path.join(rocky_testing_dir, "vegastrike-rocky.repo"), "w") as f:
        f.write(rocky_repo_content)

    rocky_pkgs = [p for p in packages if p["distro"] == "rocky" and p["pkg_type"] == "rpm"]
    rocky_versions = sorted(list(set(p["distro_version"] for p in rocky_pkgs)))
    rocky_major_stable = {}
    rocky_major_testing = {}
    for v in rocky_versions:
        stable_v_pkgs = [p for p in rocky_pkgs if p["distro_version"] == v and not p.get("prerelease", False)]
        testing_v_pkgs = [p for p in rocky_pkgs if p["distro_version"] == v and p.get("prerelease", False)]
        major = v.split(".")[0]
        rocky_major_stable.setdefault(major, []).extend(stable_v_pkgs)
        rocky_major_testing.setdefault(major, []).extend(testing_v_pkgs)

        generate_rpm_repodata(os.path.join(rocky_dir, v, "x86_64"), stable_v_pkgs, meta_cache, allow_empty=True)
        if testing_v_pkgs:
            generate_rpm_repodata(os.path.join(rocky_testing_dir, v, "x86_64"), testing_v_pkgs, meta_cache)

    # Aggregate major-version directories (e.g. rocky/9, rocky-testing/9, rocky/10, rocky-testing/10)
    for major in sorted(set(list(rocky_major_stable.keys()) + list(rocky_major_testing.keys()))):
        generate_rpm_repodata(os.path.join(rocky_dir, major, "x86_64"), rocky_major_stable.get(major, []), meta_cache, allow_empty=True)
        if rocky_major_testing.get(major):
            generate_rpm_repodata(os.path.join(rocky_testing_dir, major, "x86_64"), rocky_major_testing[major], meta_cache)

    # 4. Debian APT repositories (Components: main = stable, testing = prerelease)
    debian_dir = os.path.join(REPOS_DIR, "debian")
    os.makedirs(debian_dir, exist_ok=True)

    debian_pkgs = [p for p in packages if (p["distro"] == "debian" or p["distro"] == "debian-like") and p["pkg_type"] == "deb"]
    deb_suites = sorted(list(set(p["distro_version"] for p in debian_pkgs if p["distro_version"] != "all")))
    deb_asset_pkgs = [p for p in debian_pkgs if p["component"] == "assets"]

    stable_deb_suites = [s for s in deb_suites if any(p["distro_version"] == s and not p.get("prerelease", False) for p in debian_pkgs)]
    default_deb_suite = "bookworm" if "bookworm" in stable_deb_suites else (stable_deb_suites[-1] if stable_deb_suites else "bookworm")

    debian_sources = f"""Types: deb
URIs: https://www.vega-strike.org/repositories/debian
Suites: {default_deb_suite}
Components: main
Trusted: yes
"""
    with open(os.path.join(debian_dir, "vegastrike.sources"), "w") as f:
        f.write(debian_sources)

    debian_list = f"deb [trusted=yes] https://www.vega-strike.org/repositories/debian {default_deb_suite} main\n"
    with open(os.path.join(debian_dir, "vegastrike.list"), "w") as f:
        f.write(debian_list)

    stable_assets = [p for p in deb_asset_pkgs if not p.get("prerelease", False)]
    testing_assets = [p for p in deb_asset_pkgs if p.get("prerelease", False)]

    for s in deb_suites:
        suite_sources = f"""Types: deb
URIs: https://www.vega-strike.org/repositories/debian
Suites: {s}
Components: main
Trusted: yes
"""
        with open(os.path.join(debian_dir, f"vegastrike-{s}.sources"), "w") as f:
            f.write(suite_sources)

        stable_s_pkgs = [p for p in debian_pkgs if p["distro_version"] == s and not p.get("prerelease", False)]
        testing_s_pkgs = [p for p in debian_pkgs if p["distro_version"] == s and p.get("prerelease", False)]

        components_pkgs = {
            "main": stable_s_pkgs + stable_assets,
            "testing": testing_s_pkgs + testing_assets
        }
        generate_deb_repository(debian_dir, s, components_pkgs, "Debian", meta_cache)

    # 5. Ubuntu APT repositories (Components: main = stable, testing = prerelease)
    ubuntu_dir = os.path.join(REPOS_DIR, "ubuntu")
    os.makedirs(ubuntu_dir, exist_ok=True)

    ubuntu_pkgs = [p for p in packages if (p["distro"] in ("ubuntu", "linuxmint") or p["distro"] == "debian-like") and p["pkg_type"] == "deb"]
    ubuntu_suites = sorted(list(set(p["distro_version"] for p in ubuntu_pkgs if p["distro_version"] != "all")))

    stable_ubuntu_suites = [s for s in ubuntu_suites if any(p["distro_version"] == s and not p.get("prerelease", False) for p in ubuntu_pkgs)]
    default_ubuntu_suite = "noble" if "noble" in stable_ubuntu_suites else (stable_ubuntu_suites[-1] if stable_ubuntu_suites else "noble")

    ubuntu_sources = f"""Types: deb
URIs: https://www.vega-strike.org/repositories/ubuntu
Suites: {default_ubuntu_suite}
Components: main
Trusted: yes
"""
    with open(os.path.join(ubuntu_dir, "vegastrike.sources"), "w") as f:
        f.write(ubuntu_sources)

    ubuntu_list = f"deb [trusted=yes] https://www.vega-strike.org/repositories/ubuntu {default_ubuntu_suite} main\n"
    with open(os.path.join(ubuntu_dir, "vegastrike.list"), "w") as f:
        f.write(ubuntu_list)

    for s in ubuntu_suites:
        suite_sources = f"""Types: deb
URIs: https://www.vega-strike.org/repositories/ubuntu
Suites: {s}
Components: main
Trusted: yes
"""
        with open(os.path.join(ubuntu_dir, f"vegastrike-{s}.sources"), "w") as f:
            f.write(suite_sources)

        stable_s_pkgs = [p for p in ubuntu_pkgs if p["distro_version"] == s and not p.get("prerelease", False)]
        testing_s_pkgs = [p for p in ubuntu_pkgs if p["distro_version"] == s and p.get("prerelease", False)]

        components_pkgs = {
            "main": stable_s_pkgs + stable_assets,
            "testing": testing_s_pkgs + testing_assets
        }
        generate_deb_repository(ubuntu_dir, s, components_pkgs, "Ubuntu", meta_cache)

    # 6. Generate landing page
    generate_landing_page(packages)

    print(f"Generated Linux repositories under {REPOS_DIR}")

def main():
    parser = argparse.ArgumentParser(description="Vega Strike Linux Repositories Generator")
    parser.add_argument("--fetch", action="store_true", help="Fetch fresh release metadata from GitHub")
    parser.add_argument("--build", action="store_true", help="Generate repository files under repositories/")
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="Allow _data/repositories.json to shrink by more than 100 entries (manual override)",
    )
    args = parser.parse_args()

    if not args.fetch and not args.build:
        args.fetch = True
        args.build = True

    packages = []
    if args.fetch:
        packages = collect_release_data()
        if not packages:
            print(
                "Error: No package references fetched; refusing to overwrite repositories.json; "
                "if this is accurate then please have a human submit a PR",
                file=sys.stderr,
            )
            sys.exit(1)
        if os.path.exists(DATA_FILE) and not args.allow_shrink:
            try:
                with open(DATA_FILE, "r", encoding="utf-8") as f:
                    previous_packages = json.load(f)
                prev_count = len(previous_packages) if isinstance(previous_packages, list) else 0
            except Exception as e:
                print(f"Warning: Could not read existing {DATA_FILE} for shrink check: {e}", file=sys.stderr)
                prev_count = 0
            dropped = prev_count - len(packages)
            if dropped > 100:
                print(
                    f"Error: Fetched repository data shrank by {dropped} entries "
                    f"(previous: {prev_count}, new: {len(packages)}); refusing to overwrite repositories.json; "
                    "if this is accurate then please have a human submit a PR",
                    file=sys.stderr,
                )
                sys.exit(1)
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(packages, f, indent=2)
        print(f"Saved {len(packages)} package references to {DATA_FILE}")
    else:
        if os.path.exists(DATA_FILE):
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                packages = json.load(f)
            cache = load_checksums_cache()
            updated = False
            for p in packages:
                if not p.get("sha256") and p.get("download_url") in cache:
                    p["sha256"] = cache[p["download_url"]]
                    updated = True
            if updated:
                with open(DATA_FILE, "w", encoding="utf-8") as f:
                    json.dump(packages, f, indent=2)
            print(f"Loaded {len(packages)} package references from {DATA_FILE}")
        else:
            print(f"Data file {DATA_FILE} not found. Please run with --fetch first.", file=sys.stderr)
            sys.exit(1)

    if args.build:
        build_repositories(packages)

if __name__ == "__main__":
    main()
