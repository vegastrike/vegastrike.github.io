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
        for a in ("vegastrike", "vega-strike", "Vega-Strike"):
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

def _canonical_pkg_id(p, fallback_name):
    pkg_lower = (p.get("package_name") or fallback_name).lower()
    if p.get("component") == "engine" or pkg_lower in ("vegastrike", "vega-strike"):
        return "vega-strike"
    if pkg_lower in ("vsutcs", "vegastrike-upon-the-coldest-sea"):
        return "vsutcs"
    if pkg_lower in ("vsubp", "vsu-black-paralysis"):
        return "vsubp"
    if pkg_lower in ("pwcu", "vs-pwcu-privateer"):
        return "pwcu"
    return re.sub(r"[^a-z0-9._-]+", "-", fallback_name.lower()).strip("-") or "vegastrike-pkg"

def _normalize_deb_version(ver):
    v = re.sub(r"^v(?=[0-9])", "", (ver or "").strip())
    v = re.sub(r"-(alpha|beta|rc)([0-9]*)", r"~\1\2", v, flags=re.IGNORECASE)
    return v or "0.0.0"

def _write_if_changed(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, "rb") as f:
            if f.read() == data:
                return
    with open(path, "wb") as f:
        f.write(data)

def _gzip_deterministic(data):
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()

def _build_tar_gz_deterministic(entries):
    """
    entries: list of (tar_name, mode, data_bytes_or_None_for_dir)
    Returns byte-deterministic .tar.gz bytes.
    """
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        for name, mode, payload in entries:
            ti = tarfile.TarInfo(name=name)
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = 0
            ti.mode = mode
            if payload is None:
                ti.type = tarfile.DIRTYPE
                ti.size = 0
                tf.addfile(ti)
            else:
                ti.type = tarfile.REGTYPE
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
    return _gzip_deterministic(tar_buf.getvalue())

def _build_installer_scripts(pkg_id, pkg_type, download_url, expected_sha256, display_name):
    """
    Builds POSIX sh post-install and pre-remove scripts for downloader meta-packages.
    Downloads the official GitHub Releases binary, verifies its pinned SHA-256,
    extracts payload files into /, tracks every installed file in
    /var/lib/vegastrike-installer/<pkg_id>.manifest, prunes stale files on upgrade,
    and cleanly removes all tracked files on uninstall.
    """
    # Prevent legacy PWCU packages from colliding with Vega Strike's pixmaps
    if pkg_id == "pwcu":
        if pkg_type == "deb":
            extract_cmd = (
                'dpkg-deb --fsys-tarfile "$TMP_PKG" | '
                'tar -xvf - --no-overwrite-dir '
                "--exclude='./usr/share/pixmaps/vegastrike.xpm' "
                "--exclude='usr/share/pixmaps/vegastrike.xpm' "
                "--exclude='./usr/share/pixmaps/vslogo.xpm' "
                "--exclude='usr/share/pixmaps/vslogo.xpm' "
                '-C / >"$RAW_LIST"'
            )
        else:
            extract_cmd = (
                'rpm2cpio "$TMP_PKG" | '
                "(cd / && cpio -idmuv -f '*usr/share/pixmaps/vegastrike.xpm' '*usr/share/pixmaps/vslogo.xpm') "
                '2>"$RAW_LIST"'
            )
    else:
        if pkg_type == "deb":
            extract_cmd = 'dpkg-deb --fsys-tarfile "$TMP_PKG" | tar -xvf - --no-overwrite-dir -C / >"$RAW_LIST"'
        else:
            extract_cmd = 'rpm2cpio "$TMP_PKG" | (cd / && cpio -idmuv) 2>"$RAW_LIST"'

    post_body = f"""set -eu
PKG_ID='{pkg_id}'
DOWNLOAD_URL='{download_url}'
EXPECTED_SHA256='{expected_sha256}'
MANIFEST_DIR='/var/lib/vegastrike-installer'
MANIFEST="${{MANIFEST_DIR}}/${{PKG_ID}}.manifest"

TMPDIR="$(mktemp -d /tmp/vegastrike-installer.XXXXXX)"
trap 'rm -rf "$TMPDIR"' EXIT INT TERM
TMP_PKG="${{TMPDIR}}/package.{pkg_type}"
RAW_LIST="${{TMPDIR}}/extracted.raw"
NEW_MANIFEST="${{TMPDIR}}/manifest.new"

echo "Vega Strike installer: downloading {display_name} from GitHub Releases..."
if command -v curl >/dev/null 2>&1; then
    curl -fSL --retry 3 --retry-delay 2 -o "$TMP_PKG" "$DOWNLOAD_URL"
elif command -v wget >/dev/null 2>&1; then
    wget -q --tries=3 -O "$TMP_PKG" "$DOWNLOAD_URL"
else
    echo "Error: neither curl nor wget is installed." >&2
    exit 1
fi

echo "Vega Strike installer: verifying SHA-256 checksum..."
printf '%s  %s\\n' "$EXPECTED_SHA256" "$TMP_PKG" | sha256sum -c -

echo "Vega Strike installer: extracting payload..."
if ! {extract_cmd}; then
    cat "$RAW_LIST" >&2 || true
    exit 1
fi

mkdir -p "$MANIFEST_DIR"
: > "$NEW_MANIFEST"
while IFS= read -r entry; do
    case "$entry" in
        ""|*" blocks") continue ;;
    esac
    p="${{entry#./}}"
    p="${{p#/}}"
    [ -z "$p" ] && continue
    p="/$p"
    if [ -f "$p" ] || [ -L "$p" ]; then
        printf '%s\\n' "$p" >> "$NEW_MANIFEST"
    fi
done < "$RAW_LIST"
LC_ALL=C sort -u "$NEW_MANIFEST" -o "$NEW_MANIFEST"

if [ -f "$MANIFEST" ]; then
    LC_ALL=C sort -u "$MANIFEST" -o "${{TMPDIR}}/manifest.old"
    LC_ALL=C comm -23 "${{TMPDIR}}/manifest.old" "$NEW_MANIFEST" | while IFS= read -r old_f; do
        [ -n "$old_f" ] && rm -f "$old_f"
    done
fi
mv "$NEW_MANIFEST" "$MANIFEST"

FILE_COUNT="$(wc -l < "$MANIFEST" | tr -d ' ')"
echo "Vega Strike installer: installed ${{FILE_COUNT}} files for ${{PKG_ID}}."
if command -v ldconfig >/dev/null 2>&1; then
    ldconfig 2>/dev/null || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications 2>/dev/null || true
fi
"""

    remove_body = f"""set -eu
PKG_ID='{pkg_id}'
MANIFEST="/var/lib/vegastrike-installer/${{PKG_ID}}.manifest"

if [ -f "$MANIFEST" ]; then
    DIRS_TMP="$(mktemp /tmp/vegastrike-dirs.XXXXXX)"
    trap 'rm -f "$DIRS_TMP"' EXIT INT TERM
    while IFS= read -r f; do
        [ -z "$f" ] && continue
        if [ -f "$f" ] || [ -L "$f" ]; then
            rm -f "$f"
        fi
        d="$(dirname "$f")"
        while [ "$d" != "/" ] && [ "$d" != "/usr" ] && [ "$d" != "/usr/bin" ] && [ "$d" != "/usr/lib" ] && [ "$d" != "/usr/lib64" ] && [ "$d" != "/usr/share" ] && [ "$d" != "/usr/share/applications" ] && [ "$d" != "/usr/share/pixmaps" ] && [ "$d" != "/usr/share/doc" ]; do
            printf '%s\\n' "$d" >> "$DIRS_TMP"
            d="$(dirname "$d")"
        done
    done < "$MANIFEST"
    if [ -s "$DIRS_TMP" ]; then
        LC_ALL=C sort -ru "$DIRS_TMP" | while IFS= read -r dir; do
            rmdir "$dir" 2>/dev/null || true
        done
    fi
    rm -f "$MANIFEST"
    rmdir /var/lib/vegastrike-installer 2>/dev/null || true
fi
if command -v ldconfig >/dev/null 2>&1; then
    ldconfig 2>/dev/null || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications 2>/dev/null || true
fi
"""

    if pkg_type == "deb":
        post_script = (
            "#!/bin/sh\n"
            "set -eu\n"
            'case "${1:-}" in\n'
            "    configure)\n"
            + "\n".join("        " + line if line else "" for line in post_body.splitlines())
            + "\n        ;;\n"
            "esac\n"
            "exit 0\n"
        )
        preun_script = (
            "#!/bin/sh\n"
            "set -eu\n"
            'case "${1:-}" in\n'
            "    remove|purge)\n"
            + "\n".join("        " + line if line else "" for line in remove_body.splitlines())
            + "\n        ;;\n"
            "esac\n"
            "exit 0\n"
        )
    else:
        # RPM %post and %preun run under /bin/sh directly; %preun receives $1=0 on final removal
        post_script = post_body
        preun_script = (
            "set -eu\n"
            'if [ "${1:-0}" -eq 0 ]; then\n'
            + "\n".join("    " + line if line else "" for line in remove_body.splitlines())
            + "\nfi\n"
        )
    return post_script, preun_script

def _pack_ar_member(name, data):
    header = (
        f"{name:<16}"
        f"{'0':<12}"
        f"{'0':<6}"
        f"{'0':<6}"
        f"{'100644':<8}"
        f"{len(data):<10}"
        "`\n"
    ).encode("ascii")
    assert len(header) == 60
    pad = b"\n" if (len(data) % 2 == 1) else b""
    return header + data + pad

def build_deb_downloader_stub(
    output_path,
    pkg_name,
    version,
    arch,
    depends_str,
    provides_list,
    section,
    priority,
    display_name,
    pkg_id,
    download_url,
    expected_sha256,
    recommends="",
    suggests="",
    conflicts="",
    replaces="",
    upstream_installed_size_kb=0,
):
    """
    Pure-Python deterministic .deb downloader meta-package builder.
    Writes output_path only when content changes and returns (size, sha256, installed_size_kb).
    """
    doc_rel = f"usr/share/doc/{pkg_name}/README.vegastrike-installer"
    doc_bytes = (
        f"Vega Strike Downloader Meta-Package: {display_name}\n"
        f"Package: {pkg_name} ({version}, {arch})\n"
        f"Upstream Asset: {download_url}\n"
        f"Expected SHA-256: {expected_sha256}\n"
        f"Installed files manifest: /var/lib/vegastrike-installer/{pkg_id}.manifest\n"
    ).encode("utf-8")

    data_entries = [
        ("./", 0o755, None),
        ("./usr/", 0o755, None),
        ("./usr/share/", 0o755, None),
        ("./usr/share/doc/", 0o755, None),
        (f"./usr/share/doc/{pkg_name}/", 0o755, None),
        (f"./{doc_rel}", 0o644, doc_bytes),
    ]
    data_tar_gz = _build_tar_gz_deterministic(data_entries)

    stub_installed_size_kb = max(1, (len(doc_bytes) + 1023) // 1024)
    installed_size_kb = stub_installed_size_kb + max(0, int(upstream_installed_size_kb))
    postinst_str, prerm_str = _build_installer_scripts(
        pkg_id=pkg_id,
        pkg_type="deb",
        download_url=download_url,
        expected_sha256=expected_sha256,
        display_name=display_name,
    )

    control_lines = [
        f"Package: {pkg_name}",
        f"Version: {version}",
        f"Architecture: {arch}",
        "Maintainer: Vega Strike Development Team <maintainer@vega-strike.org>",
        f"Installed-Size: {installed_size_kb}",
    ]
    if depends_str:
        control_lines.append(f"Depends: {depends_str}")
    if recommends:
        control_lines.append(f"Recommends: {recommends}")
    if suggests:
        control_lines.append(f"Suggests: {suggests}")
    if conflicts:
        control_lines.append(f"Conflicts: {conflicts}")
    if replaces:
        control_lines.append(f"Replaces: {replaces}")
    if provides_list:
        control_lines.append(f"Provides: {', '.join(provides_list)}")
    control_lines.extend([
        f"Section: {section}",
        f"Priority: {priority}",
        "Homepage: https://www.vega-strike.org",
        f"Description: {display_name} (downloader installer)",
        " Vega Strike is an Open Source 3D Action-Space-Sim that lets you trade,",
        " fight, and explore in a vast universe.",
        " .",
        " This lightweight installer package downloads the official verified",
        " binary archive directly from Vega Strike GitHub Releases during setup.",
    ])
    control_bytes = ("\n".join(control_lines) + "\n").encode("utf-8")
    md5sums_bytes = f"{hashlib.md5(doc_bytes).hexdigest()}  {doc_rel}\n".encode("utf-8")

    control_entries = [
        ("./", 0o755, None),
        ("./control", 0o644, control_bytes),
        ("./md5sums", 0o644, md5sums_bytes),
        ("./postinst", 0o755, postinst_str.encode("utf-8")),
        ("./prerm", 0o755, prerm_str.encode("utf-8")),
    ]
    control_tar_gz = _build_tar_gz_deterministic(control_entries)

    deb_bytes = (
        b"!<arch>\n"
        + _pack_ar_member("debian-binary", b"2.0\n")
        + _pack_ar_member("control.tar.gz", control_tar_gz)
        + _pack_ar_member("data.tar.gz", data_tar_gz)
    )
    _write_if_changed(output_path, deb_bytes)
    return len(deb_bytes), hashlib.sha256(deb_bytes).hexdigest(), installed_size_kb

def _rpm_str_to_flags(flag_str):
    return {"EQ": 0x08, "LT": 0x02, "GT": 0x04, "LE": 0x0A, "GE": 0x0C}.get(flag_str or "", 0)

def _format_rpm_evr(entry):
    ver = entry.get("ver") or ""
    if not ver:
        return ""
    epoch = str(entry.get("epoch") or "0")
    rel = entry.get("rel") or ""
    out = f"{epoch}:{ver}" if epoch != "0" else ver
    if rel:
        out = f"{out}-{rel}"
    return out

def _build_cpio_newc(files):
    """
    files: list of (cpio_path, mode, mtime, payload_bytes)
    Returns SVR4 newc CPIO archive bytes.
    """
    out = bytearray()
    ino = 1
    for path, mode, mtime, data in files:
        name_bytes = path.encode("utf-8") + b"\x00"
        hdr = (
            "070701"
            f"{ino:08x}"
            f"{mode:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{1:08x}"
            f"{mtime:08x}"
            f"{len(data):08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{0:08x}"
            f"{len(name_bytes):08x}"
            f"{0:08x}"
        ).encode("ascii")
        assert len(hdr) == 110
        out.extend(hdr)
        out.extend(name_bytes)
        while len(out) % 4 != 0:
            out.append(0)
        out.extend(data)
        while len(out) % 4 != 0:
            out.append(0)
        ino += 1
    trailer_name = b"TRAILER!!!\x00"
    trailer_hdr = (
        "070701"
        + ("00000000" * 4)
        + "00000001"
        + ("00000000" * 6)
        + f"{len(trailer_name):08x}"
        + "00000000"
    ).encode("ascii")
    assert len(trailer_hdr) == 110
    out.extend(trailer_hdr)
    out.extend(trailer_name)
    while len(out) % 4 != 0:
        out.append(0)
    return bytes(out)

def _build_rpm_header_section(tag_entries, region_tag=None):
    """
    tag_entries: list of (tag, rtype, value)
      rtype: 3=INT16, 4=INT32, 6=STRING, 7=BIN, 8=STRING_ARRAY, 9=I18NSTRING
    Returns RPM header bytes (magic + counts + index + data store).
    """
    sorted_entries = sorted(tag_entries, key=lambda x: x[0])
    index_records = []
    store = bytearray()

    for tag, rtype, val in sorted_entries:
        if rtype == 3:  # INT16
            vals = val if isinstance(val, (list, tuple)) else [val]
            while len(store) % 2 != 0:
                store.append(0)
            off = len(store)
            for v in vals:
                store.extend(struct.pack(">H", v & 0xFFFF))
            cnt = len(vals)
        elif rtype == 4:  # INT32
            vals = val if isinstance(val, (list, tuple)) else [val]
            while len(store) % 4 != 0:
                store.append(0)
            off = len(store)
            for v in vals:
                store.extend(struct.pack(">I", v & 0xFFFFFFFF))
            cnt = len(vals)
        elif rtype == 6:  # STRING
            off = len(store)
            store.extend(val.encode("utf-8") + b"\x00")
            cnt = 1
        elif rtype == 7:  # BIN
            off = len(store)
            store.extend(val)
            cnt = len(val)
        elif rtype in (8, 9):  # STRING_ARRAY / I18NSTRING
            vals = val if isinstance(val, (list, tuple)) else [val]
            off = len(store)
            for v in vals:
                store.extend(v.encode("utf-8") + b"\x00")
            cnt = len(vals)
        else:
            raise ValueError(f"Unsupported RPM tag type: {rtype}")
        index_records.append((tag, rtype, off, cnt))

    if region_tag is not None:
        total_nindex = len(index_records) + 1
        region_off = len(store)
        trailer = struct.pack(">iiiI", region_tag, 7, -(total_nindex * 16), 16)
        store.extend(trailer)
        index_records.insert(0, (region_tag, 7, region_off, 16))

    magic = b"\x8e\xad\xe8\x01\x00\x00\x00\x00"
    nindex = len(index_records)
    hsize = len(store)
    out = bytearray(magic)
    out.extend(struct.pack(">II", nindex, hsize))
    for tag, rtype, off, cnt in index_records:
        out.extend(struct.pack(">IIII", tag, rtype, off, cnt))
    out.extend(store)
    return bytes(out)

def build_rpm_downloader_stub(
    output_path,
    pkg_name,
    epoch,
    version,
    release,
    arch,
    license_str,
    summary,
    description,
    provides_entries,
    requires_entries,
    conflicts_entries,
    obsoletes_entries,
    pkg_id,
    download_url,
    expected_sha256,
    display_name,
    upstream_installed_size_bytes=0,
):
    """
    Pure-Python deterministic RPM v3.0/v4 downloader meta-package builder (for openSUSE Zypper).
    Writes output_path only when content changes and returns
    (stub_size, stub_sha256, header_start, header_end, installed_size, cpio_size).
    """
    build_time = 1700000000
    doc_dir = "/usr/share/doc/vegastrike-installer/"
    doc_base = f"{pkg_id}.txt"
    doc_bytes = (
        f"Vega Strike Downloader Meta-Package: {display_name}\n"
        f"Package: {pkg_name}-{version}-{release}.{arch}\n"
        f"Upstream Asset: {download_url}\n"
        f"Expected SHA-256: {expected_sha256}\n"
        f"Installed files manifest: /var/lib/vegastrike-installer/{pkg_id}.manifest\n"
    ).encode("utf-8")
    doc_sha256 = hashlib.sha256(doc_bytes).hexdigest()

    cpio_bytes = _build_cpio_newc([
        (f".{doc_dir}{doc_base}", 0o100644, build_time, doc_bytes),
    ])
    payload_gz = _gzip_deterministic(cpio_bytes)
    payload_sha256 = hashlib.sha256(payload_gz).hexdigest()
    payload_alt_sha256 = hashlib.sha256(cpio_bytes).hexdigest()

    post_script, preun_script = _build_installer_scripts(
        pkg_id=pkg_id,
        pkg_type="rpm",
        download_url=download_url,
        expected_sha256=expected_sha256,
        display_name=display_name,
    )

    # Assemble binary RPM header Requires (rpmlib markers + non-rpmlib deps)
    RPMSENSE_LESS = 0x02
    RPMSENSE_EQUAL = 0x08
    RPMSENSE_RPMLIB = 0x01000000
    req_names = []
    req_flags = []
    req_vers = []
    for n, fl, v in [
        ("rpmlib(CompressedFileNames)", RPMSENSE_RPMLIB | RPMSENSE_LESS | RPMSENSE_EQUAL, "3.0.4-1"),
        ("rpmlib(FileDigests)", RPMSENSE_RPMLIB | RPMSENSE_LESS | RPMSENSE_EQUAL, "4.6.0-1"),
        ("rpmlib(PayloadFilesHavePrefix)", RPMSENSE_RPMLIB | RPMSENSE_LESS | RPMSENSE_EQUAL, "4.0-1"),
    ]:
        req_names.append(n)
        req_flags.append(fl)
        req_vers.append(v)
    for r in requires_entries:
        req_names.append(r["name"])
        req_flags.append(_rpm_str_to_flags(r.get("flags")))
        req_vers.append(_format_rpm_evr(r))

    prov_names = [p_ent["name"] for p_ent in provides_entries]
    prov_flags = [_rpm_str_to_flags(p_ent.get("flags")) for p_ent in provides_entries]
    prov_vers = [_format_rpm_evr(p_ent) for p_ent in provides_entries]

    total_installed_size = len(doc_bytes) + max(0, int(upstream_installed_size_bytes))
    main_tags = [
        (100, 8, ["C"]),  # HEADERI18NTABLE
        (1000, 6, pkg_name),
        (1001, 6, version),
        (1002, 6, release),
        (1004, 9, [summary]),
        (1005, 9, [description]),
        (1006, 4, build_time),
        (1007, 6, "vegastrike.org"),
        (1009, 4, min(total_installed_size, 0xFFFFFFFF)),
        (1011, 6, "Vega Strike"),
        (1014, 6, license_str),
        (1015, 6, "Vega Strike Team"),
        (1016, 9, ["Amusements/Games"]),
        (1020, 6, "https://www.vega-strike.org"),
        (1021, 6, "linux"),
        (1022, 6, arch),
        (1024, 6, post_script),
        (1025, 6, preun_script),
        (1028, 4, [len(doc_bytes)]),
        (1030, 3, [0o100644]),
        (1033, 3, [0]),
        (1034, 4, [build_time]),
        (1035, 8, [doc_sha256]),
        (1036, 8, [""]),
        (1037, 4, [0x02]),  # RPMFILE_DOC
        (1039, 8, ["root"]),
        (1040, 8, ["root"]),
        (1044, 6, f"{pkg_name}-{version}-{release}.src.rpm"),
        (1047, 8, prov_names),
        (1048, 4, req_flags),
        (1049, 8, req_names),
        (1050, 8, req_vers),
        (1086, 6, "/bin/sh"),
        (1087, 6, "/bin/sh"),
        (1095, 4, [0]),  # FILEDEVICES
        (1096, 4, [1]),  # FILEINODES
        (1097, 8, [""]),  # FILELANGS
        (1112, 4, prov_flags),
        (1113, 8, prov_vers),
        (1116, 4, [0]),  # DIRINDEXES
        (1117, 8, [doc_base]),  # BASENAMES
        (1118, 8, [doc_dir]),  # DIRNAMES
        (1124, 6, "cpio"),
        (1125, 6, "gzip"),
        (1126, 6, "9"),
        (5011, 4, 8),  # FILEDIGESTALGO = SHA256
        (5092, 8, [payload_sha256]),  # PAYLOADSHA256 (STRING_ARRAY)
        (5097, 8, [payload_alt_sha256]),  # PAYLOADSHA256ALT (STRING_ARRAY)
    ]
    if str(epoch) not in ("", "0"):
        main_tags.append((1003, 4, int(epoch)))
    if conflicts_entries:
        main_tags.append((1053, 4, [_rpm_str_to_flags(c.get("flags")) for c in conflicts_entries]))
        main_tags.append((1054, 8, [c["name"] for c in conflicts_entries]))
        main_tags.append((1055, 8, [_format_rpm_evr(c) for c in conflicts_entries]))
    if obsoletes_entries:
        main_tags.append((1090, 8, [o["name"] for o in obsoletes_entries]))
        main_tags.append((1114, 4, [_rpm_str_to_flags(o.get("flags")) for o in obsoletes_entries]))
        main_tags.append((1115, 8, [_format_rpm_evr(o) for o in obsoletes_entries]))

    main_header = _build_rpm_header_section(main_tags, region_tag=63)
    header_plus_payload = main_header + payload_gz

    sig_tags = [
        (269, 6, hashlib.sha1(main_header).hexdigest()),
        (273, 6, hashlib.sha256(main_header).hexdigest()),
        (1000, 4, len(header_plus_payload)),
        (1004, 7, hashlib.md5(header_plus_payload).digest()),
        (1007, 4, len(cpio_bytes)),
    ]
    sig_header = _build_rpm_header_section(sig_tags, region_tag=62)
    sig_pad = b"\x00" * ((8 - (len(sig_header) % 8)) % 8)

    arch_num = 255 if arch == "noarch" else 1
    lead_name = f"{pkg_name}-{version}-{release}".encode("utf-8")[:65]
    lead = struct.pack(
        ">4sBBHH66sHH16s",
        b"\xed\xab\xee\xdb",
        3,
        0,
        0,
        arch_num,
        lead_name.ljust(66, b"\x00"),
        1,
        5,
        b"\x00" * 16,
    )
    assert len(lead) == 96

    header_start = len(lead) + len(sig_header) + len(sig_pad)
    header_end = header_start + len(main_header)
    rpm_bytes = lead + sig_header + sig_pad + header_plus_payload
    _write_if_changed(output_path, rpm_bytes)
    return len(rpm_bytes), hashlib.sha256(rpm_bytes).hexdigest(), header_start, header_end, total_installed_size, len(cpio_bytes)

def generate_rpm_repodata(output_dir, packages_list, meta_cache=None, allow_empty=False, use_meta_stubs=False):
    """
    Generates repomd.xml and primary.xml.gz inside output_dir/repodata/.
    When use_meta_stubs=False (Fedora, Rocky), points directly to GitHub Releases CDN URLs.
    When use_meta_stubs=True (openSUSE/Zypper), builds lightweight deterministic downloader
    stub RPMs under output_dir/pool/ so Zypper works natively on static GitHub Pages.
    """
    if not packages_list and not allow_empty:
        return

    repodata_dir = os.path.join(output_dir, "repodata")
    os.makedirs(repodata_dir, exist_ok=True)
    pool_dir = os.path.join(output_dir, "pool")
    active_pool_files = set()

    now_ts = int(datetime.now(timezone.utc).timestamp())

    # Deduplicate by actual RPM NEVRA keeping the newest release / preferred variant (GLVND)
    deduped = {}
    for p in packages_list:
        meta = (meta_cache or {}).get(p["download_url"]) or {}
        rpm_name = meta.get("name") or p["package_name"]
        rpm_epoch = str(meta.get("epoch", "0"))
        rpm_ver = meta.get("version") or p["version"].replace("-", ".")
        if use_meta_stubs:
            rpm_ver = re.sub(r"^v(?=[0-9])", "", rpm_ver)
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
        if use_meta_stubs:
            ver = re.sub(r"^v(?=[0-9])", "", ver)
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
        archive_size = installed_size
        header_start = meta.get("header_start")
        header_end = meta.get("header_end")

        if use_meta_stubs:
            existing_req_names = {e["name"] for e in requires_entries}
            for extra_req in ("curl", "ca-certificates", "ca-certificates-mozilla", "cpio", "rpm", "/bin/sh"):
                if extra_req not in existing_req_names:
                    requires_entries.append({"name": extra_req})
                    existing_req_names.add(extra_req)
            stub_filename = p["filename"]
            stub_path = os.path.join(pool_dir, stub_filename)
            active_pool_files.add(stub_filename)
            size, sha256, header_start, header_end, installed_size, archive_size = build_rpm_downloader_stub(
                output_path=stub_path,
                pkg_name=pkg_name,
                epoch=epoch,
                version=ver,
                release=rel,
                arch=arch,
                license_str=license_str,
                summary=summary,
                description=description,
                provides_entries=provides_entries,
                requires_entries=requires_entries,
                conflicts_entries=conflicts_entries,
                obsoletes_entries=obsoletes_entries,
                pkg_id=_canonical_pkg_id(p, pkg_name),
                download_url=p["download_url"],
                expected_sha256=p["sha256"] or "0" * 64,
                display_name=p["display_name"],
                upstream_installed_size_bytes=installed_size,
            )
            url = f"pool/{stub_filename}"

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
        primary_xml_lines.append(f'    <size package="{size}" installed="{installed_size}" archive="{archive_size}"/>')
        primary_xml_lines.append(f'    <location href={xml_quoteattr(url)}/>')
        primary_xml_lines.append('    <format>')
        primary_xml_lines.append(f'      <rpm:license>{xml_escape(license_str)}</rpm:license>')
        primary_xml_lines.append('      <rpm:vendor>Vega Strike</rpm:vendor>')
        primary_xml_lines.append('      <rpm:group>Amusements/Games</rpm:group>')
        if header_start and header_end:
            primary_xml_lines.append(f'      <rpm:header-range start="{header_start}" end="{header_end}"/>')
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

    # Prune obsolete stub RPMs from pool/ if present
    if use_meta_stubs and os.path.isdir(pool_dir):
        for fn in os.listdir(pool_dir):
            if fn.endswith(".rpm") and fn not in active_pool_files:
                os.remove(os.path.join(pool_dir, fn))

def generate_deb_repository(output_dir, suite, components_pkgs, distro_label="Debian", meta_cache=None, active_pool_paths=None):
    """
    components_pkgs: dict like {"main": [pkgs], "testing": [pkgs]}
    Generates dists/<suite>/Release, dists/<suite>/<comp>/binary-<arch>/Packages[.gz],
    and lightweight deterministic downloader stub .deb packages under output_dir/pool/<comp>/.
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
                deb_pkg = (meta.get("package") or p["package_name"]).lower()
                deb_ver = _normalize_deb_version(meta.get("version") or f'{p["version"].replace("-", "~")}-1')
                key = (deb_pkg, deb_ver, arch)
                if key not in deduped or _pkg_preference_key(p) > _pkg_preference_key(deduped[key]):
                    deduped[key] = p

            pkg_entries = []
            for p in sorted(deduped.values(), key=lambda x: (x["package_name"], _pkg_preference_key(x)), reverse=True):
                meta = (meta_cache or {}).get(p["download_url"]) or {}
                deb_pkg = (meta.get("package") or p["package_name"]).lower()
                deb_ver = _normalize_deb_version(meta.get("version") or f'{p["version"].replace("-", "~")}-1')
                section = meta.get("section") or "games"
                priority = meta.get("priority") or "optional"

                # Merge real DEB Depends with downloader runtime tools (curl | wget, ca-certificates)
                dep_parts = [x.strip() for x in (meta.get("depends") or "").split(",") if x.strip()]
                dep_lower_set = {x.lower() for x in dep_parts}
                if not any("curl" in x or "wget" in x for x in dep_lower_set):
                    dep_parts.append("curl | wget")
                if not any("ca-certificates" in x for x in dep_lower_set):
                    dep_parts.append("ca-certificates")
                depends_str = ", ".join(dep_parts)

                # Merge real DEB Provides with friendly lowercase aliases
                prov_list = [x.strip() for x in (meta.get("provides") or "").split(",") if x.strip()]
                for alias in _get_friendly_aliases(p):
                    alias_l = alias.lower()
                    if alias_l != deb_pkg.lower() and alias_l not in prov_list:
                        prov_list.append(alias_l)

                stub_rel_path = f"pool/{comp_name}/{p['filename']}"
                stub_abs_path = os.path.join(output_dir, stub_rel_path)
                if active_pool_paths is not None:
                    active_pool_paths.add(os.path.abspath(stub_abs_path))

                upstream_installed_kb = int(meta["installed_size"]) if str(meta.get("installed_size") or "").isdigit() else max(1, (p["size"] + 1023) // 1024)
                size, sha256, installed_size = build_deb_downloader_stub(
                    output_path=stub_abs_path,
                    pkg_name=deb_pkg,
                    version=deb_ver,
                    arch=arch,
                    depends_str=depends_str,
                    provides_list=prov_list,
                    section=section,
                    priority=priority,
                    display_name=p["display_name"],
                    pkg_id=_canonical_pkg_id(p, deb_pkg),
                    download_url=p["download_url"],
                    expected_sha256=p["sha256"] or "0" * 64,
                    recommends=meta.get("recommends") or "",
                    suggests=meta.get("suggests") or "",
                    conflicts=meta.get("conflicts") or "",
                    replaces=meta.get("replaces") or "",
                    upstream_installed_size_kb=upstream_installed_kb,
                )

                entry = [
                    f"Package: {deb_pkg}",
                    f"Version: {deb_ver}",
                    f"Architecture: {arch}",
                    f"Maintainer: Vega Strike Development Team <maintainer@vega-strike.org>",
                    f"Installed-Size: {installed_size}",
                ]
                if depends_str:
                    entry.append(f"Depends: {depends_str}")
                if meta.get("recommends"):
                    entry.append(f"Recommends: {meta['recommends']}")
                if meta.get("suggests"):
                    entry.append(f"Suggests: {meta['suggests']}")
                if meta.get("conflicts"):
                    entry.append(f"Conflicts: {meta['conflicts']}")
                if meta.get("replaces"):
                    entry.append(f"Replaces: {meta['replaces']}")
                if prov_list:
                    entry.append(f"Provides: {', '.join(prov_list)}")

                entry.extend([
                    f"Filename: {stub_rel_path}",
                    f"Size: {size}",
                    f"SHA256: {sha256}",
                    f"Section: {section}",
                    f"Priority: {priority}",
                    f"Homepage: https://www.vega-strike.org",
                    f"Description: {p['display_name']} (downloader installer)",
                    f" Vega Strike is an Open Source 3D Action-Space-Sim that lets you trade,",
                    f" fight, and explore in a vast universe.",
                    f" .",
                    f" This lightweight installer package downloads the official verified",
                    f" binary archive directly from Vega Strike GitHub Releases during setup."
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
        generate_rpm_repodata(
            os.path.join(opensuse_dir, "leap", v, "x86_64"),
            stable_v_pkgs,
            meta_cache,
            allow_empty=True,
            use_meta_stubs=True,
        )
        if testing_v_pkgs:
            generate_rpm_repodata(
                os.path.join(opensuse_testing_dir, "leap", v, "x86_64"),
                testing_v_pkgs,
                meta_cache,
                use_meta_stubs=True,
            )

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

    debian_active_pool = set()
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
        generate_deb_repository(debian_dir, s, components_pkgs, "Debian", meta_cache, active_pool_paths=debian_active_pool)

    # Prune obsolete DEB stubs in debian/pool/
    deb_pool_root = os.path.join(debian_dir, "pool")
    if os.path.isdir(deb_pool_root):
        for root, _, files in os.walk(deb_pool_root):
            for fn in files:
                full = os.path.abspath(os.path.join(root, fn))
                if fn.endswith(".deb") and full not in debian_active_pool:
                    os.remove(full)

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

    ubuntu_active_pool = set()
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
        generate_deb_repository(ubuntu_dir, s, components_pkgs, "Ubuntu", meta_cache, active_pool_paths=ubuntu_active_pool)

    # Prune obsolete DEB stubs in ubuntu/pool/
    ubuntu_pool_root = os.path.join(ubuntu_dir, "pool")
    if os.path.isdir(ubuntu_pool_root):
        for root, _, files in os.walk(ubuntu_pool_root):
            for fn in files:
                full = os.path.abspath(os.path.join(root, fn))
                if fn.endswith(".deb") and full not in ubuntu_active_pool:
                    os.remove(full)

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
