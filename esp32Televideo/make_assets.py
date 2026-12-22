#!/usr/bin/env python3
"""Genera televideo_font.h e tv_prg.h per lo sketch esp32Televideo."""
import os, sys, re
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
FONT_PY = os.path.join(ROOT, 'esp32televideo', 'teletext_font.py')
PRG = os.path.join(ROOT, 'c64esp32cart', 'televideo.prg')

sys.path.insert(0, os.path.join(ROOT, 'esp32televideo'))
import teletext_font  # noqa

def load_font():
    out = []
    for ch, variants in teletext_font.FONT_HEX.items():
        cp = ord(ch) if len(ch) == 1 else ord('?')
        for h in variants:
            v = int(h, 16)
            rows = [(v >> (16 * y)) & 0xffff for y in range(16)]
            out.append((cp, rows))
    return out

def write_font(path):
    font = load_font()
    lines = ['#pragma once\n#include <stdint.h>\n\n']
    lines.append('struct TvGlyph { uint16_t cp; uint16_t rows[16]; };\n')
    lines.append(f'static const int TV_FONT_COUNT = {len(font)};\n')
    lines.append('static const TvGlyph TV_FONT[] = {\n')
    for cp, rows in font:
        r = ','.join(f'0x{x:04x}' for x in rows)
        lines.append(f'  {{ 0x{cp:04x}, {{ {r} }} }},\n')
    lines.append('};\n')
    open(path, 'w').write(''.join(lines))
    print('wrote', path, len(font), 'glyphs')

def write_prg(path, prg_path):
    data = open(prg_path, 'rb').read()
    load = data[0] | (data[1] << 8)
    # entry point: SYS in BASIC stub: find 0x9e then decimal digits
    entry = 0x080d
    m = re.search(rb'\x9e([0-9]+)', data[:64])
    if m:
        entry = int(m.group(1))
    lines = ['#pragma once\n#include <stdint.h>\n\n']
    lines.append(f'static const uint16_t TV_PRG_LOAD = 0x{load:04x};\n')
    lines.append(f'static const uint16_t TV_PRG_ENTRY = 0x{entry:04x};\n')
    lines.append(f'static const unsigned int TV_PRG_SIZE = {len(data)};\n')
    lines.append('static const uint8_t TV_PRG[] = {\n')
    for i in range(0, len(data), 20):
        chunk = ','.join(f'0x{b:02x}' for b in data[i:i+20])
        lines.append('  ' + chunk + ',\n')
    lines.append('};\n')
    open(path, 'w').write(''.join(lines))
    print('wrote', path, len(data), 'bytes, load', hex(load), 'entry', hex(entry))

if __name__ == '__main__':
    write_font(os.path.join(HERE, 'televideo_font.h'))
    write_prg(os.path.join(HERE, 'tv_prg.h'), PRG)
