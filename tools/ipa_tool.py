#!/usr/bin/env python3
"""Prepare and audit the custom IPA. Standard library only.

has-fix  DYLIB                      exit 0 if YTLite carries its own video-open crash fix
swap     BASE.ipa OFFICIAL.dylib OUT.ipa   put a YTLite binary in the base IPA in place
audit    BASE.ipa OUT.ipa OFFICIAL.dylib --hcm VERSION --guard yes|no
"""
import argparse, hashlib, os, plistlib, struct, sys, zipfile

APP = 'Payload/YouTube.app/'
FW = APP + 'Frameworks/'
YTLITE = FW + 'YTLite.dylib'
HCM = FW + 'HideChannelMembers.dylib'
# YTLite 6.0.2+ answers NO to this YouTube flag while it creates the redesigned
# quality controller, which skips the two-element array that crashed on nil keys.
FIX_MARKER = b'videoQualitySwitchUserDefaultsObservationFix\0'
GUARD_MARKER = b'initWithServiceRegistryScope:parentResponder:\0'
DYLIB_CMDS = {0xc, 0x80000018, 0x8000001f, 0x20, 0x80000023}


class MachO:
    def __init__(self, data, name):
        if data[:4] == b'\xca\xfe\xba\xbe':  # universal: read the arm64 slice
            for i in range(struct.unpack_from('>I', data, 4)[0]):
                cpu, _, pos, size, _ = struct.unpack_from('>IIIII', data, 8 + 20 * i)
                if cpu == 0x100000c:
                    data = data[pos:pos + size]
                    break
        if data[:4] != b'\xcf\xfa\xed\xfe':
            raise SystemExit(f'{name}: expected an arm64 Mach-O')
        self.data, self.name = data, name
        ncmds, size = struct.unpack_from('<II', data, 16)
        self.load_end = 32 + size
        self.first_section, self.text = None, None
        self.dylibs, self.rpaths, self.cryptid, self.sig = [], [], 0, None
        off = 32
        for _ in range(ncmds):
            cmd, length = struct.unpack_from('<II', data, off)
            assert length >= 8 and off + length <= self.load_end, f'{name}: corrupt load commands'
            if cmd in DYLIB_CMDS or cmd == 0x8000001c:
                start = off + struct.unpack_from('<I', data, off + 8)[0]
                text = data[start:off + length].split(b'\0', 1)[0].decode()
                (self.rpaths if cmd == 0x8000001c else self.dylibs).append(text)
            elif cmd == 0x2c:
                self.cryptid = struct.unpack_from('<I', data, off + 16)[0]
            elif cmd == 0x1d:
                self.sig = struct.unpack_from('<II', data, off + 8)
            elif cmd == 0x19:
                for j in range(struct.unpack_from('<I', data, off + 64)[0]):
                    s = off + 72 + j * 80
                    sect = data[s:s + 16].split(b'\0', 1)[0]
                    size_, pos = struct.unpack_from('<QI', data, s + 40)
                    if pos and size_:
                        self.first_section = min(self.first_section or pos, pos)
                    if sect == b'__text' and self.text is None:
                        self.text = data[pos:pos + size_]
            off += length
        assert off == self.load_end, f'{name}: load command size mismatch'

    def entitlements(self):
        if not self.sig:
            return None
        base = self.sig[0]
        magic, _, count = struct.unpack_from('>III', self.data, base)
        if magic != 0xfade0cc0:
            return None
        for i in range(count):
            _, pos = struct.unpack_from('>II', self.data, base + 12 + 8 * i)
            m, length = struct.unpack_from('>II', self.data, base + pos)
            if m == 0xfade7171:
                return plistlib.loads(self.data[base + pos + 8:base + pos + length])
        return None


def sha(data):
    return hashlib.sha256(data).hexdigest()


def swap(base, dylib, out):
    with open(dylib, 'rb') as f:
        new = f.read()
    MachO(new, dylib)
    replaced = 0
    with zipfile.ZipFile(base) as src, zipfile.ZipFile(out, 'w') as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == YTLITE:
                data, replaced = new, replaced + 1
            dst.writestr(info, data, compresslevel=1)
    assert replaced == 1, f'expected one {YTLITE}, found {replaced}'
    print('YTLite.dylib replaced in place with', sha(new))


def audit(a):
    lines, problems = [], []

    def check(ok, text):
        lines.append(('✅ ' if ok else '❌ ') + text)
        if not ok:
            problems.append(text)

    with zipfile.ZipFile(a.base) as before, zipfile.ZipFile(a.out) as after:
        check(after.testzip() is None, 'Archive CRC check')
        old, names = set(before.namelist()), after.namelist()
        new = set(names)
        check(len(names) == len(new), 'No duplicate archive entries')
        lost = sorted(n for n in old - new if not n.endswith('/'))
        check(not lost, f'No base file lost {lost[:10]}')
        added = sorted(n for n in new - old if not n.endswith('/'))
        check(added == [HCM], f'Only HideChannelMembers.dylib added {added[:10]}')
        crc = {i.filename: i.CRC for i in before.infolist()}
        changed = {i.filename for i in after.infolist()
                   if i.filename in crc and i.CRC != crc[i.filename]}
        allowed = {APP + 'YouTube', YTLITE, APP + 'cyan.entitlements'}  # cyan's own note
        unexpected = sorted(n for n in changed - allowed
                            if not n.startswith(FW + 'CydiaSubstrate.framework/'))
        check(not unexpected, f'No unexpected base file changed {unexpected[:10]}')

        pb = plistlib.loads(before.read(APP + 'Info.plist'))
        pa = plistlib.loads(after.read(APP + 'Info.plist'))
        check(pa == pb, 'Info.plist identical to base')
        check(pa['CFBundleIdentifier'] == 'com.google.ios.youtube',
              'Bundle ID ' + pa['CFBundleIdentifier'])
        lines.append(f"ℹ️ YouTube {pa['CFBundleShortVersionString']}, minimum iOS {pa['MinimumOSVersion']}")

        main_old = MachO(before.read(APP + 'YouTube'), 'base YouTube')
        main = MachO(after.read(APP + 'YouTube'), 'YouTube')
        check(main_old.text == main.text, 'YouTube code section identical to base')
        ent = main.entitlements()
        check(ent is not None and ent == main_old.entitlements(), 'Entitlements identical to base')
        room = main.first_section - main.load_end
        check(room >= 0, f'Mach-O header room left: {room} bytes')
        gone = [d for d in main_old.dylibs if d not in main.dylibs]
        check(not gone, f'Every base load command kept {gone}')
        twice = sorted({d for d in main.dylibs if main.dylibs.count(d) > 1})
        check(not twice, f'No library loaded twice {twice}')

        # A dylib may use the main executable's rpaths, including /usr/lib/swift.
        system_swift = '/usr/lib/swift' in main.rpaths
        libs = sorted(n for n in new if n.startswith(FW) and n.endswith('.dylib'))
        binaries = [APP + 'YouTube'] + libs + sorted(
            n for n in new if n.startswith(FW) and '.framework/' in n
            and n.count('/') == 4 and n.split('/')[3] == n.split('/')[4] + '.framework')
        missing = []
        for path in binaries:
            m = MachO(after.read(path), path)
            if m.cryptid:
                missing.append(path + ' is encrypted')
            for dep in m.dylibs:
                if dep.startswith(('/usr/lib/', '/System/')):
                    continue
                if system_swift and dep.startswith('@rpath/libswift') and FW + dep[7:] not in new:
                    continue
                target = dep.replace('@rpath/', FW).replace('@executable_path/', APP).replace('@loader_path/', FW)
                if target not in new:
                    missing.append(f'{os.path.basename(path)} -> {dep}')
        check(not missing, f'All dependencies resolve in {len(binaries)} binaries {missing}')
        orphans = [n for n in libs if '@rpath/' + os.path.basename(n) not in main.dylibs]
        check(not orphans, f'Every dylib is loaded by YouTube {orphans}')

        ytl = after.read(YTLITE)
        with open(a.official, 'rb') as f:
            official = MachO(f.read(), 'official YTLite')
        check(MachO(ytl, YTLITE).text == official.text,
              "YTLite code identical to the developer's official release")
        has_fix = FIX_MARKER in ytl
        lines.append(f"ℹ️ YTLite own video-open fix: {'present' if has_fix else 'absent'}")
        hcm = after.read(HCM)
        guard = GUARD_MARKER in hcm
        check(guard == (a.guard == 'yes') and guard != has_fix,
              f"PlaybackFix hook {'included' if guard else 'left out'} as this YTLite requires")
        required = [b'member_recognition_shelf', b'live_chat_entry_point',
                    b'setSuggestions:', b'activeCache', b'addSectionsFromArray:']
        if a.hcm == '0.12.0':
            required += [b'YTSearchViewControllerImpl', b'YTPersonalizedSuggestionsCacheProviderImpl']
        absent = [s.decode() for s in required if s not in hcm and s.decode().encode('utf-16-le') not in hcm]
        check(not absent, f'HideChannelMembers {a.hcm} filters present {absent}')

        hasher = hashlib.sha256()
        with open(a.out, 'rb') as f:
            for block in iter(lambda: f.read(1 << 20), b''):
                hasher.update(block)
        digest = hasher.hexdigest()
        lines.append(f'ℹ️ Output SHA-256 `{digest}` ({os.path.getsize(a.out)} bytes)')
        lines += ['', '| Tweak / library | State vs base | SHA-256 |', '|---|---|---|']
        for n in libs:
            state = 'added' if n not in old else 'official build' if n == YTLITE else \
                'changed' if n in changed else 'same'
            lines.append(f'| {os.path.basename(n)} | {state} | `{sha(after.read(n))[:16]}` |')
    print('\n'.join(lines))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as f:
            f.write('### IPA audit\n' + '\n\n'.join(lines[:lines.index('')]) + '\n\n'
                    + '\n'.join(lines[lines.index('') + 1:]) + '\n\n')
    if problems:
        sys.exit('Audit failed: ' + '; '.join(problems))


p = argparse.ArgumentParser()
sub = p.add_subparsers(dest='cmd', required=True)
c = sub.add_parser('has-fix'); c.add_argument('dylib')
c = sub.add_parser('swap'); [c.add_argument(x) for x in ('base', 'dylib', 'out')]
c = sub.add_parser('audit'); [c.add_argument(x) for x in ('base', 'out', 'official')]
c.add_argument('--hcm', required=True); c.add_argument('--guard', choices=['yes', 'no'], required=True)
a = p.parse_args()
if a.cmd == 'has-fix':
    with open(a.dylib, 'rb') as f:
        sys.exit(0 if FIX_MARKER in f.read() else 1)
elif a.cmd == 'swap':
    swap(a.base, a.dylib, a.out)
else:
    audit(a)
