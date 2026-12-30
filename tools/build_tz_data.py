#!/usr/bin/env python3
"""
build_tz_data.py — builds the time-zone update files that the app downloads from your website.

WHAT IT PRODUCES (in --out, default ./tz_out):
  tz-version.json   tiny file (about 150 bytes): which IANA release the data comes from, when it was built, and the
                    size + SHA-256 of tz.json. The app asks for THIS file often (with ETag, so a "not changed" answer costs
                    almost nothing) and downloads tz.json only when the version changed.
  tz.json           for every IANA zone name (e.g. "Asia/Tokyo"): its UTC offset at the start of the window and every offset
                    change (daylight saving start/end, a country changing its zone) until the end of the window, as exact
                    UTC instants. The window runs from 1 January of last year to 1 January six years from now (so it always
                    covers at least 5 years ahead), aligned to the start of the YEAR: the file only changes when the IANA
                    data changes, or once a year when the window moves. That keeps the phones' downloads rare.

WHERE THE DATA COMES FROM (the trusted source):
  The official IANA time zone database (https://www.iana.org/time-zones). In Python it is available as the "tzdata"
  package on PyPI, which is rebuilt from every IANA release, so the pipeline is:

      pip install --upgrade tzdata
      python build_tz_data.py --out ./tz_out --only-if-changed
      (then upload the two files in ./tz_out to your website, e.g. https://example.com/tz/)

  If the tzdata package is not installed the script falls back to the computer's own tz database (shown in the output;
  that one can be old, so install/upgrade tzdata on the machine that runs this).
  To be told about new IANA releases the day they happen, subscribe to the tz-announce mailing list
  (https://lists.iana.org/postorius/lists/tz-announce.lists.iana.org/).

SAME-DAY MODE (V1.17):  --iana-latest
  The tzdata package on PyPI can follow an IANA release by a few days. With --iana-latest the script instead downloads IANA's own
  release archive (tzdata-latest.tar.gz from www.iana.org, then data.iana.org as the second address), compiles it with the "zic"
  program (preinstalled on GitHub's Ubuntu machines, on most Linux servers: package "tzdata"/"libc-bin") into a temporary folder and builds
  from THAT, so a new release reaches tz.json within the hours your scheduler takes to run (the workflows run every 6 hours).
  Checks before the downloaded data is trusted (IANA publishes no checksum for the "latest" file, only a PGP signature, which is not
  verified here; the download goes over HTTPS):
    - valid gzip/tar, a "version" file like 2026b, all main source files present;
    - the version is not OLDER than the tzdata package's (a stale mirror or a bad download is refused);
    - zic compiles without error, >= 400 zones come out, well-known zones exist, no zone of the tzdata package has disappeared;
    - the resulting tz.json is compared with the one built from the tzdata package: more than --max-diff zones different = refused
      (a legitimate release changes a handful of zones; a corrupt one changes many).
  If ANY step fails the script prints a WARNING and falls back to the tzdata package (as without the option) and still exits 0, so the
  automation keeps working. The output says which source was used ("IANA release 2026b compiled with zic" or "tzdata 2026a").
  --iana-url URL      other address (also file:// for testing) --iana-tarball FILE  use a local tzdata*.tar.gz instead of downloading

OPTIONS:
  --out DIR           output folder (default ./tz_out)
  --past YEARS        years before this one that the window starts at (default 1: from 1 January of last year)
  --future YEARS      years ahead of this one that the window covers (default 5: until 1 January of the year after that)
  --only-if-changed   do nothing (exit code 0, files untouched) when the new data is identical to what is in --out
  --check             only print what would be built; write nothing

Needs Python 3.9+ (zoneinfo). Nothing else to install except the optional tzdata package.
"""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zoneinfo
from zoneinfo import ZoneInfo, available_timezones

STEP = 12 * 3600          # sample every 12 hours; a change is then located to the exact second by bisection
MIN_OFF, MAX_OFF = -12 * 3600, 14 * 3600
ID_RE = re.compile(r"^[A-Za-z0-9_+\-/]+$")


IANA_URLS = ["https://www.iana.org/time-zones/repository/tzdata-latest.tar.gz",
             "https://data.iana.org/time-zones/tzdata-latest.tar.gz"]
IANA_FILES = ["africa", "antarctica", "asia", "australasia", "europe", "northamerica", "southamerica", "etcetera", "backward"]
IANA_OPTIONAL = ["factory"]
IANA_VERSION_RE = re.compile(r"^\d{4}[a-z]{1,3}$")
MUST_EXIST = ["Europe/London", "America/New_York", "Asia/Riyadh", "Asia/Tokyo", "Africa/Casablanca", "Australia/Sydney",
              "Asia/Kolkata", "America/Sao_Paulo", "Europe/Istanbul", "Africa/Cairo", "UTC"]


def package_version():
    try:
        import tzdata  # type: ignore
        return tzdata.IANA_VERSION
    except Exception:
        return None


def find_zic():
    found = shutil.which("zic")
    if found:
        return found
    for cand in ("/usr/sbin/zic", "/sbin/zic", "/usr/bin/zic", "/usr/local/bin/zic"):   # /usr/sbin is often missing from a normal user's PATH
        if os.path.isfile(cand):
            return cand
    return None


def zone_files(root):
    """{zone name: path} for every TZif file below root (names like Europe/London)."""
    out = {}
    for base, _dirs, files in os.walk(root):
        for fn in files:
            path = os.path.join(base, fn)
            name = os.path.relpath(path, root).replace(os.sep, "/")
            if name.startswith(("posix/", "right/")) or name in ("posixrules", "leapseconds", "tzdata.zi", "zone.tab", "zone1970.tab", "iso3166.tab", "leap-seconds.list") or not ID_RE.match(name):
                continue
            try:
                with open(path, "rb") as f:
                    if f.read(4) != b"TZif":
                        continue
            except OSError:
                continue
            out[name] = path
    return out


def fetch_iana_tarball(url, local):
    """Bytes of the IANA archive, from a local file or by trying each address in turn."""
    if local:
        with open(local, "rb") as f:
            return f.read(), local
    errors = []
    for u in ([url] if url else IANA_URLS):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "PrayerTimes-tz-build/1.17"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read(20 * 1024 * 1024 + 1)
            if len(data) > 20 * 1024 * 1024:
                raise ValueError("larger than 20 MB")
            return data, u
        except Exception as e:                      # try the next address
            errors.append("%s: %s" % (u, e))
    raise RuntimeError("download failed (" + "; ".join(errors) + ")")


def compile_iana(url=None, local=None):
    """Download (or read) IANA's tzdata archive and compile it with zic.
    Returns (folder with the compiled zones, IANA version, description, temp folder to delete). Raises on any failed check."""
    data, origin = fetch_iana_tarball(url, local)
    if data[:2] != b"\x1f\x8b":
        raise RuntimeError("not a gzip file")
    tmp = tempfile.mkdtemp(prefix="iana_tz_")
    try:
        src, dst = os.path.join(tmp, "src"), os.path.join(tmp, "zones")
        os.makedirs(src)
        arc = os.path.join(tmp, "tzdata.tar.gz")
        with open(arc, "wb") as f:
            f.write(data)
        wanted = set(IANA_FILES + IANA_OPTIONAL + ["version"])
        with tarfile.open(arc, "r:gz") as tf:
            for m in tf.getmembers():
                nm = m.name[2:] if m.name.startswith("./") else m.name
                if m.isfile() and nm in wanted:    # only plain top-level files by name: nothing else is ever extracted
                    with tf.extractfile(m) as fi, open(os.path.join(src, nm), "wb") as fo:
                        fo.write(fi.read(50 * 1024 * 1024))
        if not os.path.isfile(os.path.join(src, "version")):
            raise RuntimeError("no 'version' file in the archive")
        with open(os.path.join(src, "version"), encoding="ascii", errors="replace") as f:
            version = f.readline().strip()
        if not IANA_VERSION_RE.match(version):
            raise RuntimeError("unexpected version text %r" % version[:30])
        missing = [n for n in IANA_FILES if not os.path.isfile(os.path.join(src, n))]
        if missing:
            raise RuntimeError("source files missing in the archive: " + ", ".join(missing))
        pkg = package_version()
        if pkg and IANA_VERSION_RE.match(pkg) and (len(version), version) < (len(pkg), pkg):
            raise RuntimeError("downloaded release %s is OLDER than the tzdata package's %s (stale mirror?)" % (version, pkg))
        zic = find_zic()
        if not zic:
            raise RuntimeError("the 'zic' program was not found (Linux package tzdata / libc-bin)")
        files = [os.path.join(src, n) for n in IANA_FILES + IANA_OPTIONAL if os.path.isfile(os.path.join(src, n))]
        r = subprocess.run([zic, "-b", "fat", "-d", dst] + files, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("zic failed: " + (r.stderr or r.stdout).strip()[:300])
        zones = zone_files(dst)
        if len(zones) < 400:
            raise RuntimeError("only %d zones compiled" % len(zones))
        gone = [n for n in MUST_EXIST if n not in zones]
        if gone:
            raise RuntimeError("well-known zones missing after compiling: " + ", ".join(gone))
        if pkg:
            try:
                lost = [n for n in available_timezones() if n not in zones and n != "localtime" and ID_RE.match(n) and not n.startswith(("posix/", "right/"))]
            except Exception:
                lost = []
            if len(lost) > 2:
                raise RuntimeError("%d zones of the tzdata package are missing in the new data (e.g. %s)" % (len(lost), ", ".join(sorted(lost)[:5])))
        return dst, version, "IANA release %s compiled with zic (from %s)" % (version, origin), tmp
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def tz_source():
    try:
        import tzdata  # type: ignore
        return "tzdata " + tzdata.IANA_VERSION, tzdata.IANA_VERSION
    except Exception:
        ver = "unknown"
        for base in ("/usr/share/zoneinfo", "/usr/share/lib/zoneinfo"):
            try:
                with open(os.path.join(base, "tzdata.zi"), encoding="utf-8") as f:
                    m = re.match(r"#\s*version\s+(\S+)", f.readline())
                    if m:
                        ver = m.group(1)
                        break
            except OSError:
                pass
        return "system tz database " + ver + " (install/upgrade the 'tzdata' package for the newest)", ver


def offset_at(zone, ts):
    return int(dt.datetime.fromtimestamp(ts, dt.timezone.utc).astimezone(zone).utcoffset().total_seconds())


def transitions(zone, start, end):
    """(offset at start, [[utc_instant, new_offset], ...]) for start <= t < end."""
    first = offset_at(zone, start)
    out, prev_ts, prev_off = [], start, first
    ts = start + STEP
    while ts <= end:
        off = offset_at(zone, ts)
        if off != prev_off:
            lo, hi = prev_ts, ts            # offset(lo) == prev_off, offset(hi) == off  ->  find the exact second
            while hi - lo > 1:
                mid = (lo + hi) // 2
                if offset_at(zone, mid) == prev_off:
                    lo = mid
                else:
                    hi = mid
            out.append([hi, offset_at(zone, hi)])
            prev_off = offset_at(zone, hi)
            prev_ts = hi
            if prev_off != off:             # two changes inside one step: keep looking from the instant found
                ts = hi
                continue
        prev_ts = ts
        ts += STEP
    return first, out


def year_start(year):
    return dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc)


def build(past, future, zone_dir=None, source=None, version=None):
    """zone_dir=None: the tzdata package / system database (as before). With zone_dir (compiled IANA data) every zone is read
    from that folder only, so nothing can silently come from an older package."""
    if zone_dir is None:
        source, version = tz_source()
        names = sorted(n for n in available_timezones() if not n.startswith(("posix/", "right/")) and ID_RE.match(n))
        loader = lambda n: ZoneInfo(n)
    else:
        files = zone_files(zone_dir)
        names = sorted(files)
        def loader(n):
            with open(files[n], "rb") as f:
                return ZoneInfo.from_file(f, key=n)
    now = dt.datetime.now(dt.timezone.utc)
    start = year_start(now.year - past)
    end = year_start(now.year + future + 1)
    s, e = int(start.timestamp()), int(end.timestamp())
    zones = {}
    for name in names:
        first, tr = transitions(loader(name), s, e)
        # sanity checks — a bad zone would put every prayer time of that region off
        offs = [first] + [o for _, o in tr]
        if any(o < MIN_OFF or o > MAX_OFF for o in offs):
            raise SystemExit("Offset outside -12h..+14h for %s: %r" % (name, offs))
        if [t for t, _ in tr] != sorted(t for t, _ in tr):
            raise SystemExit("Transitions not in order for " + name)
        zones[name] = {"o": first, "t": tr}
    body = {"schema": 1, "tzdata": version, "from": s, "until": e, "zones": zones}
    return source, version, body


def main():
    ap = argparse.ArgumentParser(description="Builds tz.json and tz-version.json for the Prayer Times app.")
    ap.add_argument("--out", default="tz_out")
    ap.add_argument("--past", type=int, default=1)
    ap.add_argument("--future", type=int, default=5)
    ap.add_argument("--only-if-changed", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--iana-latest", action="store_true", help="download and compile IANA's own newest release (falls back to the tzdata package)")
    ap.add_argument("--iana-url", default="")
    ap.add_argument("--iana-tarball", default="", help="use this local tzdata*.tar.gz instead of downloading")
    ap.add_argument("--max-diff", type=int, default=60, help="refuse the IANA data if more than this many zones differ from the tzdata package's")
    a = ap.parse_args()

    source = version = body = None
    if a.iana_latest or a.iana_url or a.iana_tarball:
        tmp = None
        try:
            zdir, iana_ver, desc, tmp = compile_iana(a.iana_url or None, a.iana_tarball or None)
            source, version, body = build(a.past, a.future, zone_dir=zdir, source=desc, version=iana_ver)
            if package_version():
                _s, _v, ref = build(a.past, a.future)          # the same window from the tzdata package, for the comparison
                diff = sorted(n for n in set(body["zones"]) | set(ref["zones"])
                              if body["zones"].get(n) != ref["zones"].get(n))
                print("IANA data vs tzdata package %s: %d zone(s) differ%s" % (package_version(), len(diff),
                      (" (" + ", ".join(diff[:12]) + (", ..." if len(diff) > 12 else "") + ")") if diff else ""))
                if len(diff) > a.max_diff:
                    raise RuntimeError("%d zones differ from the tzdata package (limit %d): data not trusted" % (len(diff), a.max_diff))
        except Exception as e:
            print("WARNING: same-day IANA mode failed (%s)\n         -> falling back to the tzdata package." % e)
            source = version = body = None
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
    if body is None:
        source, version, body = build(a.past, a.future)
    if len(body["zones"]) < 400:          # V1.19: an empty rules file must never be written (Windows without the tzdata package)
        raise SystemExit("ERROR: only %d time zones found, nothing written. Install the data:  python -m pip install --upgrade tzdata" % len(body["zones"]))
    data = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    n_changing = sum(1 for z in body["zones"].values() if z["t"])
    print("Source        :", source)
    print("Zones         : %d  (%d with at least one change in the window)" % (len(body["zones"]), n_changing))
    print("Window        : %s .. %s" % (dt.datetime.fromtimestamp(body["from"], dt.timezone.utc).date(),
                                         dt.datetime.fromtimestamp(body["until"], dt.timezone.utc).date()))
    print("tz.json       : %d bytes  (%d bytes gzipped)  sha256 %s..." % (len(data), len(gzip.compress(data)), sha[:16]))
    if a.check:
        return 0
    os.makedirs(a.out, exist_ok=True)
    tz_path, ver_path = os.path.join(a.out, "tz.json"), os.path.join(a.out, "tz-version.json")
    if a.only_if_changed and os.path.isfile(ver_path):
        try:
            with open(ver_path, encoding="utf-8") as f:
                old = json.load(f)
            if old.get("sha256") == sha:
                print("Unchanged — nothing written.")
                return 0
        except Exception:
            pass
    version_doc = {"schema": 1, "tzdata": version, "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "bytes": len(data), "sha256": sha}
    with open(tz_path, "wb") as f:
        f.write(data)
    with open(ver_path, "w", encoding="utf-8") as f:       # written last: the app only trusts a version file whose tz.json is already in place
        json.dump(version_doc, f, separators=(",", ":"), sort_keys=True)
    print("Wrote", tz_path, "and", ver_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
