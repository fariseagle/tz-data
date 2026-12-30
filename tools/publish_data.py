#!/usr/bin/env python3
"""
publish_data.py — assembles the folder that is published on every host (Cloudflare Pages, GitHub Pages, Firebase Hosting) and signs it.

  python tools/publish_data.py --rules tz.json --data-dir site_data --out public --publisher home-server \
         --data-key data_private.pem [--previous URL-or-file] [--hosts-file site_data/hosts.json]

Inputs : tz.json (rules, from build_tz_data.py), site_data/ (tz-map.bin, cities.bin, cities-*.bin, cities-manifest.json, hosts.json), the DATA private key.
Output : public/ with every file plus the signed tz-version.json (line 1 compact JSON, line 2 base64 signature) and a _headers file.
Rules  : the sequence number "s" rises only when a data file changed; a repeated run only renews the check-in time "c" (the heartbeat) and signs again;
         data with an OLDER tzdata release than the previous version of the same site is refused (exit code 3) so that a fallback build can never
         replace newer data.
tz-version.json : {"v":1,"s":seq,"t":"tzdata release","b":built,"c":checked,"p":publisher,"h":hosts sequence,"k":cities generation,
                   "f":[["tz",size,"sha256"],["map",size,"sha256"],["cm",size,"sha256"]]}   (times = Unix seconds, hashes = base64url)
"""
import argparse, base64, hashlib, json, os, shutil, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signlib

def b64u(b): return base64.urlsafe_b64encode(b).decode().rstrip('=')
def sha(path): return b64u(hashlib.sha256(open(path, 'rb').read()).digest())

def tzdata_key(v):
    try:                                        # "2026f" or, V1.28, "2026f+495000" (approved change after that release)
        name, _, extra = v.partition('+')
        return (int(name[:4]), len(name[4:]), name[4:], int(extra or 0))
    except Exception: return (0, 0, '', 0)

def load_previous(src):
    if not src: return None
    try:
        text = open(src, encoding='utf-8').read() if not src.startswith('http') else urllib.request.urlopen(src.rstrip('/') + '/tz-version.json', timeout=30).read().decode('utf-8')
        return json.loads(text.split('\n', 1)[0])
    except Exception as e:
        print('note: no previous version file (%s): starting at sequence 1' % e, file=sys.stderr)
        return None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--rules', required=True); ap.add_argument('--data-dir', required=True); ap.add_argument('--out', required=True)
    ap.add_argument('--publisher', default='publisher'); ap.add_argument('--data-key', required=True)
    ap.add_argument('--previous', default=''); ap.add_argument('--hosts-file', default='')
    ap.add_argument('--now', type=int, default=0, help='testing only'); ap.add_argument('--force', action='store_true')
    a = ap.parse_args()
    now = a.now or int(time.time())
    out = a.out
    if os.path.isdir(out): shutil.rmtree(out)
    os.makedirs(out)
    shutil.copy(a.rules, os.path.join(out, 'tz.json'))
    for n in sorted(os.listdir(a.data_dir)):
        src = os.path.join(a.data_dir, n)
        if n in ('hosts.json', 'approved_tz.json') or n.startswith('.') or not os.path.isfile(src): continue     # folders (build_all's `cache`: boundary data, GeoNames) are never published
        shutil.copy(src, os.path.join(out, n))
    hosts_src = a.hosts_file or os.path.join(a.data_dir, 'hosts.json')
    hosts_seq = 0
    if os.path.exists(hosts_src):
        shutil.copy(hosts_src, os.path.join(out, 'hosts.json'))
        hosts_seq = json.loads(open(hosts_src, encoding='utf-8').read().split('\n', 1)[0]).get('s', 0)
    else:
        print('WARNING: no hosts.json found; make one with tools/make_hosts.py', file=sys.stderr)
    rules = json.load(open(os.path.join(out, 'tz.json'), encoding='utf-8'))
    approved = os.path.join(a.data_dir, 'approved_tz.json')          # V1.28: an approved change stays until a newer release exists
    if os.path.exists(approved):
        other = json.load(open(approved, encoding='utf-8'))
        if tzdata_key(other.get('tzdata', '')) > tzdata_key(rules.get('tzdata', '')):
            shutil.copy(approved, os.path.join(out, 'tz.json')); rules = other
            print('using the approved change %s' % rules['tzdata'])
    tzdata = rules.get('tzdata', '')
    cm = os.path.join(out, 'cities-manifest.json'); gen = json.load(open(cm))['g'] if os.path.exists(cm) else 0
    files = [('tz', 'tz.json')]
    if os.path.exists(os.path.join(out, 'tz-map.bin')): files.append(('map', 'tz-map.bin'))
    if os.path.exists(cm): files.append(('cm', 'cities-manifest.json'))
    entries = [[i, os.path.getsize(os.path.join(out, n)), sha(os.path.join(out, n))] for i, n in files]
    prev = load_previous(a.previous)
    seq, built = 1, now
    if prev:
        if tzdata_key(tzdata) < tzdata_key(prev.get('t', '')) and not a.force:
            print('REFUSED: tzdata %s is older than the published %s' % (tzdata, prev.get('t')), file=sys.stderr); sys.exit(3)
        if prev.get('f') == entries and prev.get('t') == tzdata:
            seq, built = prev.get('s', 1), prev.get('b', now)
        else:
            seq = prev.get('s', 0) + 1
    payload = json.dumps({'v': 1, 's': seq, 't': tzdata, 'b': built, 'c': now, 'p': a.publisher, 'h': hosts_seq, 'k': gen, 'f': entries}, separators=(',', ':'))
    open(os.path.join(out, 'tz-version.json'), 'w', encoding='utf-8', newline='\n').write(signlib.signed_text(payload, a.data_key))
    open(os.path.join(out, '_headers'), 'w').write('/tz-version.json\n  Cache-Control: no-cache\n/hosts.json\n  Cache-Control: no-cache\n')
    print('published folder %s: sequence %d (%s), tzdata %s, %d files, hosts sequence %d, cities generation %d' % (out, seq, 'data changed' if not prev or seq != prev.get('s') else 'check-in only', tzdata, len(os.listdir(out)), hosts_seq, gen))

if __name__ == '__main__':
    main()
